"""Upstream 0171 behavior oracle pinned at A1 for the v4.1 delta cards (CORE-062).

check() needs no network. It recomputes every fact from committed bytes and binds those bytes to values
pinned outside the data it checks: A1, which CORE-059's source lock must name, through the commit object
and each tree down to the file, and the taskbook's own SHA256SUMS for the taskbook inputs. Each committed
document is held to its header, and each of its rows is known by the document and its position, so an
ambiguous row is a problem of that row alone. Each entry is judged on its own and is verified only when it
and every entry it depends on verify: a pending entry keeps its reason, a rejected one says why, and one bad
entry never hides or crashes the rest.

fetch() reads the same inputs through the same reader and refuses, writing nothing, while any of them, or the
hand-written semantic map, fails. It then reads only what it needs from GitHub through `gh api`: the A1
commit object, the trees on each pinned path, and the blobs the checkout does not already hold. It rewrites
baseline/v4/upstream-0171.lock.json and baseline/v4/delta-oracles/, and deletes only the files A1's tree or
the program names there that this run could not pin. A hand-written judgment check would reject is written
pending, and fetch returns its problems.

Upstream Alembic revisions and the Rust schema reader are separate sequences; the semantic map joins
them by meaning, never by number.

python ci/v4/upstream_oracle.py fetch    # rewrite the lock and oracles from A1; exit 1 on a refusal
python ci/v4/upstream_oracle.py check    # offline verification; exit 1 on any problem
"""

import ast
import base64
import builtins
import contextlib
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "YuanYeYouTao/Yuki"
A0 = "329ca7c487414d2f54ddd98ff4727446ed2446cd"
A1 = "b4d04bf937150fa0b4e724acd1dfb365338e1faf"
LOCK = "baseline/v4/upstream-0171.lock.json"
ORACLES = "baseline/v4/delta-oracles"
SEMANTIC_MAP = ORACLES + "/migration-semantic-map.json"
BASELINE = ORACLES + "/feature-parity-baseline.json"
RECORDINGS = "provider-recordings"
# CORE-059's source lock names the oracle commit this card must pin.
CORE_059 = "baseline/v4/source-lock.json"
TASKBOOK = "docs/taskbook/v4.1"
MIGRATION_MAP = TASKBOOK + "/audit/migration-map.json"
COMPARE = TASKBOOK + "/audit/source/upstream-yuki-delta/compare-329ca7c-to-HEAD.json"
# The taskbook's own checksums pin every taskbook file check() reads.
TASKBOOK_SUMS = TASKBOOK + "/SHA256SUMS.txt"
# Capability sources the taskbook bundle also holds byte for byte: fetch takes their bytes from there before it
# downloads them. check() reads every capability source from the oracle's own copy under ORACLES/sources.
SOURCE_COPIES = {
    "docs/architecture/tool-kernel.md": TASKBOOK + "/audit/source/upstream-yuki-delta/tool-kernel.md",
    "packages/yuki-agent-connector/pyproject.toml": TASKBOOK + "/audit/source/upstream-yuki-delta/connector-pyproject.toml",
}
MIGRATIONS_DIR = "migrations/versions"
VERSIONS = [f"{n:04d}" for n in range(157, 172)]
MIGRATION_IDS = {version: "migration:" + version for version in VERSIONS}
# GitHub's compare API lists at most 300 changed files for a whole comparison.
COMPARE_FILE_CAP = 300

# Behavior the current oracle must never carry again, keyed by (fact id, value).
RETIRED = {
    ("builtin_tools", "execute_code"): "Code Mode left the tool contract in revision 41 (#573); 0167 drops its indexes",
    ("builtin_tools", "lookup_tools"): "Code Mode left the tool contract in revision 41 (#573)",
    ("own_line_role", "user"): "the #749 user projection was reverted by #752 and migration 0170",
    ("client_api_revision", 9): "rev9 DTOs are a historical compatibility cell; the current Client API is rev 15",
}

# Semantic map fields a person writes after reading the migration; check() holds them to the bytes.
AUTHORED = ("data_owner", "rebuildable", "lost", "downgrade_loses")
NO_JUDGMENT = "no hand-written judgment yet: " + ", ".join(AUTHORED) + " wait for a person to read the migration"
REBUILDABLE_MEANS = ("objects the migration creates, drops or rewrites that upstream marks as derived (an index, "
                     "a trigger, a derived view, a projection or a backfilled column): dropping and rebuilding them "
                     "loses no original fact")
LOST_MEANS = ("tables, columns or rows the migration creates, drops or rewrites whose data no rebuild restores once "
              "a downgrade or the upgrade discards it")
NUMBERING = ("upstream Alembic revisions and the Rust schema reader (63) are separate sequences; rows join them by "
             "semantics, never by number")
# Data upstream's own migration text says nothing restores, with the words that say so. The words must be in the
# A1 bytes, and the map may never call this data rebuildable.
UNREBUILDABLE = {
    "0161": (("model_invocations.request_kind", "model_invocations.request_chain_id"),
             "neither value can be reconstructed from them"),
    "0164": (("memory_resident_sets",), "does not restore deleted person rows"),
    "0165": (("memory_facts.last_injected_at",), "old values are not restored"),
    "0171": (("model_context_selections",), "the discarded selections are not restored"),
}

TRUNCATED = {
    "compare": (f"GitHub's compare API lists at most {COMPARE_FILE_CAP} changed files, so this summary is not "
                "the changed tree; CORE-063 to CORE-073 read their own domain diffs"),
    "commits": "the compare lists fewer commits than it counts",
}

# The header each committed document carries, and the type of each field that holds its body.
LOCK_HEADER = {"format": 2, "repository": REPOSITORY, "a0": A0, "a1": A1}
MAP_HEADER = {"format": 4, "repository": REPOSITORY, "a1": A1, "numbering": NUMBERING,
              "rebuildable_means": REBUILDABLE_MEANS, "lost_means": LOST_MEANS}
BASELINE_HEADER = {"format": 1, "repository": REPOSITORY, "commit": A1}
DOCUMENTS = {"lock": (LOCK, LOCK_HEADER, {"a1_commit": str, "trees": dict, "migrations": list}),
             "semantic-map": (SEMANTIC_MAP, MAP_HEADER, {"migrations": list}),
             "feature-parity-baseline": (BASELINE, BASELINE_HEADER, {"facts": list})}
# The header of what check() returns for the card to write: the index and the coverage record.
OUTPUT_HEADER = {"format": 4, "repository": REPOSITORY, "a0": A0, "a1": A1}


def text(value):
    return isinstance(value, str) and value != ""


def fits(value, fields):
    """A JSON object holding every field, each in its shape."""
    return isinstance(value, dict) and all(key in value and shape(value[key]) for key, shape in fields.items())


def holding(**fields):
    return lambda value: fits(value, fields)


def every(shape):
    """A non-empty list whose every item has the shape."""
    return lambda value: isinstance(value, list) and bool(value) and all(shape(item) for item in value)


def objects(**fields):
    """A non-empty list of JSON objects, each holding every field in its shape."""
    return every(holding(**fields))


def either(*shapes):
    return lambda value: any(shape(value) for shape in shapes)


def among(*values):
    return lambda value: isinstance(value, str) and value in values


def count(value):
    return type(value) is int and value >= 0


def git_object(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def part(value):
    """A typed content part as OpenAI and Anthropic shape it: a text part holds text, any other part holds a
    non-empty string, object or list besides its type."""
    if not (isinstance(value, dict) and text(value.get("type"))):
        return False
    if value["type"] in ("text", "input_text", "output_text"):
        return text(value.get("text"))
    return any(isinstance(v, (str, dict, list)) and bool(v) for key, v in value.items() if key != "type")


def message(*roles):
    """A message from one of the roles that holds content, as text or parts, or tool calls."""
    return lambda value: isinstance(value, dict) and among(*roles)(value.get("role")) and (
        either(text, every(part))(value.get("content"))
        or every(holding(function=holding(name=text)))(value.get("tool_calls")))


def gemini_content(value):
    """Gemini content: parts that each hold text, inline data, a function call or a function response."""
    return (holding(parts=every(either(holding(text=text), holding(inlineData=holding(mimeType=text, data=text)),
                                       holding(functionCall=holding(name=text)),
                                       holding(functionResponse=holding(name=text)))))(value)
            and value.get("role", "user") in ("user", "model", "function"))


def responses_input(value):
    return message("system", "developer", "user", "assistant")(value) if isinstance(value, dict) and (
        "role" in value) else part(value)


def responses_output(value):
    return message("assistant")(value) if isinstance(value, dict) and value.get("type") == "message" else part(value)


# One recorded exchange of each model protocol: (request path ending, request body fields, response body fields).
EXCHANGES = {
    "chat_completions": (r"/chat/completions$",
                         {"model": text,
                          "messages": every(message("system", "developer", "user", "assistant", "tool"))},
                         {"choices": objects(message=message("assistant"))}),
    "responses": (r"/responses$", {"model": text, "input": either(text, every(responses_input))},
                  {"output": every(responses_output)}),
    "anthropic_messages": (r"/messages$", {"model": text, "max_tokens": lambda value: type(value) is int and value > 0,
                                           "messages": every(message("user", "assistant"))},
                           {"content": every(part)}),
    "gemini": (r":(?:streamG|g)enerateContent$", {"contents": every(gemini_content)},
               {"candidates": objects(content=gemini_content)}),
}

# What each taskbook input holds once its bytes match SHA256SUMS.
COMPARE_SHAPE = holding(base_commit=git_object, head_commit=git_object, ahead_by=count, total_commits=count,
                        files_changed_count=count, commits=objects(sha=git_object),
                        files_changed_summary=objects(filename=text, status=text, additions=count, deletions=count))
TASKBOOK_ROW = holding(version=text, filename=text, semantics=text, cards=every(text), failure_acceptance=text,
                       rollback=text)

# A tree line exactly as the API lists it: `<mode> <type> <40-hex sha>\t<name>`, the type the mode implies.
LISTING = re.compile(r"(100644|100755|120000|040000|160000) (blob|tree|commit) ([0-9a-f]{40})\t([^/\0]+)")
MODE_TYPE = {"040000": "tree", "160000": "commit"}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def git_sha(kind, data):
    return hashlib.sha1(kind + b" %d\0" % len(data) + data).hexdigest()


def blob_sha(data):
    return git_sha(b"blob", data)


def tree_sha(entries):
    """Git tree object hash from `<mode> <type> <sha>\\t<name>` lines in listing order."""
    body = b""
    for line in entries:
        meta, name = line.split("\t", 1)
        mode, _, sha = meta.split()
        body += mode.lstrip("0").encode() + b" " + name.encode() + b"\0" + bytes.fromhex(sha)
    return git_sha(b"tree", body)


def listing(lines):
    """{name: (type, sha)} of a tree listing in the API's exact form, or None when any line breaks it."""
    if not isinstance(lines, list):
        return None
    entries = {}
    for line in lines:
        match = LISTING.fullmatch(line) if isinstance(line, str) else None
        if not match or match[2] != MODE_TYPE.get(match[1], "blob") or match[4] in (".", "..", *entries):
            return None
        entries[match[4]] = (match[2], match[3])
    return entries


def commit_tree(raw):
    return re.match(rb"tree ([0-9a-f]{40})\n", raw).group(1).decode()


def join(path, name):
    return path + "/" + name if path else name


def tree_id(path):
    return "tree:" + (path or ".")


def hashes(data):
    return {"blob_sha": blob_sha(data), "bytes": len(data), "sha256": sha256(data)}


def ddl(data):
    """Revision chain, top-level definitions and every schema/data statement with its lines."""
    text = data.decode("utf-8")
    tree = ast.parse(text)
    chain, definitions, statements = {}, [], []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("revision", "down_revision"):
                chain[name] = ast.literal_eval(node.value)
                continue
            if name in ("branch_labels", "depends_on"):
                continue
        elif isinstance(node, ast.FunctionDef):
            name = node.name
            statements += function_statements(text, node)
        else:
            continue
        definitions.append({"name": name, "lines": [node.lineno, node.end_lineno]})
    docstring = ast.get_docstring(tree)
    return {"revision": chain.get("revision"), "down_revision": chain.get("down_revision"),
            "summary": docstring.splitlines()[0] if docstring else None,
            "definitions": definitions, "statements": statements}


def function_statements(text, function):
    """Calls on `op`, on a batch_alter_table alias, and execute calls on a connection."""
    batches = {item.optional_vars.id for node in ast.walk(function) if isinstance(node, ast.With)
               for item in node.items if isinstance(item.optional_vars, ast.Name)
               and isinstance(item.context_expr, ast.Call)
               and ast.unparse(item.context_expr.func) == "op.batch_alter_table"}
    found = []
    for node in ast.walk(function):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)):
            continue
        receiver, method = node.func.value.id, node.func.attr
        if ((receiver == "op" and method not in ("get_bind", "batch_alter_table")) or receiver in batches
                or (receiver != "op" and method in ("execute", "exec_driver_sql"))):
            found.append({"function": function.name, "call": receiver + "." + method,
                          "lines": [node.lineno, node.end_lineno],
                          "source": " ".join(ast.get_source_segment(text, node).split())[:100]})
    return sorted(found, key=lambda statement: statement["lines"])


class Construct:
    """A sqlalchemy construct as a migration builds it: it keeps its arguments, and any method returns it."""

    def __init__(self, *args, **_):
        self.args = args

    def __getattr__(self, name):
        return lambda *args, **kwargs: self


class SQLAlchemy:
    def __getattr__(self, name):
        return Construct


class Rows(list):
    def first(self):
        return self[0] if self else None

    def all(self):
        return list(self)

    def scalars(self):
        return list(self)


class Bind:
    """The connection a migration reads from: each probe answers `rows`, every data query answers nothing."""

    def __init__(self, calls, rows):
        self.calls, self.rows = calls, rows

    def exec_driver_sql(self, sql, *_):
        self.calls.append(("probe", sql))
        return Rows(self.rows)

    def execute(self, statement, *_):
        self.calls.append(("query", statement))
        return Rows()


class Batch:
    def __init__(self, calls, table):
        self.calls, self.table = calls, table

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, self.table, *args))


class Op:
    """alembic's op: records each operation instead of running it."""

    def __init__(self, calls, rows):
        self.calls, self.bind = calls, Bind(calls, rows)

    def get_bind(self):
        return self.bind

    @contextlib.contextmanager
    def batch_alter_table(self, table, **_):
        yield Batch(self.calls, table)

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, *args))


def recorded(data, function, rows=()):
    """The operations one function of a migration performs, its f-strings and loops expanded by running it."""
    calls = []
    modules = {"alembic": SimpleNamespace(op=Op(calls, rows)), "sqlalchemy": SQLAlchemy(), "json": json}

    def importer(name, globals=None, locals=None, fromlist=(), level=0):
        if level or name not in modules:
            raise ImportError("a pinned migration imports only alembic, sqlalchemy and json, not " + name)
        return modules[name]

    namespace = {"__builtins__": {**vars(builtins), "__import__": importer}, "__name__": "upstream_migration"}
    exec(compile(data, "upstream migration", "exec"), namespace)
    namespace[function]()
    return calls


def statement_events(sql):
    """(action, kind, name) of one SQL statement, read from its leading clause."""
    sql = " ".join(sql.split())
    if match := re.match(r"CREATE (?:UNIQUE )?(INDEX|TRIGGER|TABLE) (?:IF NOT EXISTS )?(\w+)", sql, re.I):
        return [("create", match[1].lower(), match[2])]
    if match := re.match(r"DROP (INDEX|TRIGGER|TABLE) (?:IF EXISTS )?(\w+)", sql, re.I):
        return [("drop", match[1].lower(), match[2])]
    if match := re.match(r"ALTER TABLE (\w+) (ADD|DROP) COLUMN (\w+)", sql, re.I):
        return [("create" if match[2].upper() == "ADD" else "drop", "column", match[1] + "." + match[3])]
    if match := re.match(r"ALTER TABLE (\w+) RENAME TO (\w+)", sql, re.I):
        return [("drop", "table", match[1]), ("create", "table", match[2])]
    if match := re.match(r"DELETE FROM (\w+)", sql, re.I):
        return [("delete", "table", match[1])]
    if match := re.match(r"(?:INSERT INTO|UPDATE) (\w+)", sql, re.I):
        return [("write", "table", match[1])]
    if re.match(r"SELECT\b", sql, re.I):
        return []
    raise ValueError("no reading for the statement " + sql[:60])


def events(calls):
    """(action, kind, name) of every schema change, row write and row deletion in recorded calls."""
    found = []
    for name, *args in calls:
        if name in ("execute", "query"):
            found += statement_events(args[0] if isinstance(args[0], str) else args[0].args[0])
        elif name in ("create_table", "drop_table", "create_index", "drop_index"):
            action, kind = name.split("_")
            found.append((action, kind, args[0]))
        elif name == "rename_table":
            found += [("drop", "table", args[0]), ("create", "table", args[1])]
        elif name == "add_column":
            found.append(("create", "column", args[0] + "." + args[1].args[0]))
        elif name == "drop_column":
            found.append(("drop", "column", args[0] + "." + args[1]))
        elif name != "probe":
            raise ValueError("no reading for op." + name)
    return found


def literal_writes(tree, function):
    """Row writes and deletions the SQL literals of one function make, run or not: the rows a data migration
    rewrites or removes."""
    body = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function)
    return [event for node in ast.walk(body) if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and re.match(r"\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+\w", node.value)
            for event in statement_events(node.value.strip())]


def schema_change(calls, literals):
    """What one direction leaves behind: objects it creates or drops for good, tables whose rows it writes, and
    tables whose rows it deletes."""
    created, dropped, transient, writes, deletes = set(), set(), set(), set(), set()
    for action, kind, name in events(calls) + literals:
        item = kind + " " + name
        if action == "create":
            dropped.discard(item)
            created.add(item)
        elif action == "drop" and item in created:
            created.discard(item)
            transient.add(name)
        elif action == "drop":
            dropped.add(item)
        else:
            writes.add(name)
            if action == "delete":
                deletes.add(name)
    gone = transient | {item.split(" ", 1)[1] for item in dropped}
    return {"creates": sorted(created), "drops": sorted(dropped), "writes": sorted(writes - gone),
            "deletes": sorted(deletes - gone)}


def derive(version, data):
    """What a migration's bytes do, with the data upstream's own words in them say nothing restores. Raises
    ValueError when those words are not in the bytes."""
    unrebuildable, words = UNREBUILDABLE.get(version, ((), ""))
    if words not in " ".join(data.decode("utf-8").split()):
        raise ValueError("A1's bytes do not say: " + words)
    return {**semantics(data), "unrebuildable": unrebuildable}


def semantics(data):
    """What upgrade() and downgrade() do, and what makes downgrade() refuse."""
    tree = ast.parse(data.decode("utf-8"))
    upgrade = schema_change(recorded(data, "upgrade"), literal_writes(tree, "upgrade"))
    calls = recorded(data, "downgrade")
    try:
        recorded(data, "downgrade", rows=[(1,)])
        refusal = None
    except Exception as error:
        refusal = f"{type(error).__name__}: {error}"
    probes = [args[0] for name, *args in calls if name == "probe"] if refusal else []
    return {"upgrade": upgrade, "downgrade": {**schema_change(calls, literal_writes(tree, "downgrade")),
                                              "refuses_when": probes, "refusal": refusal}}


def pattern(regex, cast=str):
    compiled = re.compile(regex, re.MULTILINE)

    def read(text):
        match = compiled.search(text)
        return (cast(match.group(1)), match) if match else (None, None)
    return read


def tool_names(text):
    match = re.search(r"内置 (\d+) 个模型工具（工具合同 \d+）：(.*?)。本机编码", text, re.DOTALL)
    if not match:
        return None, None
    names = re.findall(r"`(\w+)`", match.group(2))
    return (names if len(names) == len(set(names)) == int(match.group(1)) else None), match


def enum_values(name):
    compiled = re.compile(rf'^class {name}\(StrEnum\):\n    """[^\n]*"""\n\n((?:    \w+ = "\w+"\n)+)', re.MULTILINE)

    def read(text):
        match = compiled.search(text)
        return (re.findall(r'= "(\w+)"', match.group(1)), match) if match else (None, None)
    return read


# Fact id: (upstream path at A1, the taskbook's claim or None, how the value is read).
FACTS = {
    "builtin_tools": ("docs/architecture/tool-kernel.md", 27, tool_names),
    "tool_contract_version": ("src/yuki/services/main_agent_contract.py", 41, pattern(r'"version": (\d+),', int)),
    "client_api_revision": ("src/yuki/client_api/version.py", 15, pattern(r"^CLIENT_API_REVISION = (\d+)$", int)),
    "plugin_api_version": ("src/yuki_plugin_sdk/api.py", "9.0", pattern(r'^PLUGIN_API_VERSION = "([^"]+)"$')),
    "connector_version": ("packages/yuki-agent-connector/pyproject.toml", "0.10.1",
                          pattern(r'^version = "([^"]+)"$')),
    "connector_wire_revision": ("packages/yuki-agent-connector/src/yuki_agent_connector/__init__.py", 4,
                                pattern(r"^PROTOCOL_VERSION = (\d+)$", int)),
    "bot_connector_protocol": ("src/yuki/external_agents/service.py", 4,
                               pattern(r"^CONNECTOR_PROTOCOL = (\d+)$", int)),
    "own_line_role": ("src/yuki/event_prompt.py", "assistant",
                      pattern(r'role="(\w+)" if row\.direction == "outbound"')),
    "model_protocols": ("src/yuki/model_runtime/models.py", None, enum_values("ModelProtocol")),
}


def tree_paths():
    """Every directory from the A1 root down to the migrations and to each capability source."""
    paths = {""}
    for leaf in {MIGRATIONS_DIR} | {path.rpartition("/")[0] for path, _, _ in FACTS.values()}:
        parts = leaf.split("/")
        paths |= {"/".join(parts[:n]) for n in range(1, len(parts) + 1)}
    return sorted(paths)


TREE_PATHS = tree_paths()


def source_path(path):
    return ORACLES + "/sources/" + path


def agrees(claim, value):
    """A count claim is checked against the number of listed items."""
    if claim is None:
        return value is not None
    if isinstance(value, list) and isinstance(claim, int):
        return len(value) == claim
    return value == claim


def pending_fact(fact_id, reason):
    path, claim, _ = FACTS[fact_id]
    return {"id": fact_id, **({} if claim is None else {"claim": claim}), "status": "pending",
            "source": {"path": path}, "reason": reason}


def read_fact(fact_id, path, sha, text):
    _, claim, reader = FACTS[fact_id]
    value, match = reader(text)
    fact = {"id": fact_id, **({} if claim is None else {"claim": claim})}
    if match is None:
        return {**fact, "status": "pending", "reason": "the reader found no value in this blob",
                "source": {"path": path, "blob_sha": sha}}
    first = text.count("\n", 0, match.start()) + 1
    last = text.count("\n", 0, match.end() - 1) + 1
    excerpt = "".join(text.splitlines(keepends=True)[first - 1:last])
    fact.update(value=value, source={"path": path, "blob_sha": sha, "lines": [first, last], "excerpt": excerpt})
    if agrees(claim, value):
        return {**fact, "status": "verified"}
    return {**fact, "status": "pending", "reason": "A1 reads " + json.dumps(value, ensure_ascii=False)
            + "; the taskbook claims " + json.dumps(claim, ensure_ascii=False)}


def exchange_problem(protocol, data):
    """Why these bytes are not one recorded exchange of the protocol, or None when they are."""
    if protocol not in EXCHANGES:
        return "is for a protocol with no known exchange shape"
    path, request_fields, response_fields = EXCHANGES[protocol]
    try:
        exchange = json.loads(data.decode("utf-8"))
    except ValueError as error:
        return "does not parse as JSON: " + str(error)
    if not isinstance(exchange, dict) or exchange.get("protocol") != protocol:
        return "is not a " + protocol + " exchange"
    request = {"method": lambda value: value == "POST",
               "path": lambda value: text(value) and re.search(path, value.split("?")[0]) is not None,
               "body": holding(**request_fields)}
    if not fits(exchange.get("request"), request):
        return f"has no {protocol} request: a POST to a path matching {path} whose body holds " + ", ".join(
            request_fields) + " in their shapes"
    response = {"status": lambda value: type(value) is int and 200 <= value < 300,
                "body": holding(**response_fields)}
    if not fits(exchange.get("response"), response):
        return f"has no {protocol} response: an integer 2xx status and a body holding " + ", ".join(
            response_fields) + " in their shapes"
    return None


def problem(entry, rule, detail):
    return {"entry": entry, "rule": rule, "detail": detail}


def judged(entry, judge, *args):
    """One entry's problems; committed data too malformed to read becomes that entry's problem, not a crash."""
    try:
        return judge(*args)
    except Exception as error:
        return [problem(entry, "malformed", f"{type(error).__name__}: {error}")]


def decoded(data):
    """The JSON value of bytes, or the ValueError that says why they are not UTF-8 JSON."""
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError as error:
        return error


def committed(path):
    """The bytes of a committed file, or None when there is none."""
    return path.read_bytes() if path.is_file() else None


def taskbook_problem(entry_id, value):
    """(rule, detail) when a taskbook input whose bytes SHA256SUMS pins does not hold what the oracle reads."""
    if isinstance(value, ValueError):
        return "decode", "the pinned bytes are not UTF-8 JSON: " + str(value)
    if entry_id == "input:compare":
        if not COMPARE_SHAPE(value):
            return "shape", "the compare holds its commits, its files and their counts in their shapes"
        if (value["base_commit"], value["head_commit"]) != (A0, A1):
            return "pin", f"the taskbook compare does not span {A0}...{A1}"
        return None
    if not (isinstance(value, list) and all(TASKBOOK_ROW(row) for row in value)):
        return "shape", "the migration map is a list of rows, each with its version, file, semantics, cards and texts"
    if sorted(row["version"] for row in value) != VERSIONS:
        return "versions", "the migration map lists 0157 through 0171, each once"
    return None


def read_inputs(root):
    """What both entry points trust, each file read once: CORE-059's pin of A1, the taskbook's SHA256SUMS, and each
    taskbook input parsed from the very bytes whose sha256 SHA256SUMS pins, then held to its shape. Returns (index
    entries, {verified input id: its value}, problems). A problem stays on its input, and an input resting on a
    rejected one is never trusted."""
    entries, trusted, found = [], {}, []
    entries.append({"id": "input:core-059", "kind": "input", "path": CORE_059, "status": "verified"})
    data = committed(root / CORE_059)
    pin = decoded(data) if data is not None else None
    oracle = pin.get("oracle") if isinstance(pin, dict) else None
    named = (oracle.get("repository"), oracle.get("current_reference_commit")) if isinstance(oracle, dict) else None
    if named == (REPOSITORY, A1):
        trusted["input:core-059"] = A1
    else:
        found.append(problem("input:core-059", "pin",
                             f"{CORE_059} does not name {A1} of {REPOSITORY}, the oracle's A1"))
    entries.append({"id": "input:taskbook-sums", "kind": "input", "path": TASKBOOK_SUMS, "status": "verified"})
    data = committed(root / TASKBOOK_SUMS)
    try:
        lines = data.decode("utf-8").splitlines() if data is not None else None
    except UnicodeDecodeError:
        lines = None
    matches = [re.fullmatch(r"([0-9a-f]{64})  (.+)", line) for line in lines or []]
    if lines is None or not all(matches):
        found.append(problem("input:taskbook-sums", "decode",
                             f"{TASKBOOK_SUMS} is not UTF-8 lines of a sha256, two spaces and a file name"))
    else:
        sums = {}
        for match in matches:
            sums.setdefault(TASKBOOK + "/" + match[2], []).append(match[1])
        trusted["input:taskbook-sums"] = sums
    for entry_id, relative in (("input:compare", COMPARE), ("input:migration-map", MIGRATION_MAP)):
        entry = {"id": entry_id, "kind": "input", "path": relative, "sha256": None, "pinned_by": TASKBOOK_SUMS,
                 "status": "verified", "depends": ["input:taskbook-sums"]}
        entries.append(entry)
        if "input:taskbook-sums" not in trusted:
            continue
        data = committed(root / relative)
        entry["sha256"] = None if data is None else sha256(data)
        if data is None or trusted["input:taskbook-sums"].get(relative) != [entry["sha256"]]:
            found.append(problem(entry_id, "sha256",
                                 f"{relative} does not hash to the one sha256 {TASKBOOK_SUMS} pins"))
            continue
        value = decoded(data)
        why = taskbook_problem(entry_id, value)
        if why:
            found.append(problem(entry_id, *why))
        else:
            trusted[entry_id] = {row["version"]: row for row in value} if entry_id == "input:migration-map" else value
    return entries, trusted, found


def documents(root):
    """Each committed document as an index entry, its value ({} when it is not a JSON object), and the problems
    of its header and body. Every row of a document depends on it, so a rejected document signs none of them."""
    entries, values, found = [], {}, []
    for name, (relative, header, body) in DOCUMENTS.items():
        entries.append({"id": name, "kind": "document", "path": relative, "status": "verified"})
        data = committed(root / relative)
        value = decoded(data) if data is not None else None
        if not isinstance(value, dict):
            found.append(problem(name, "malformed", relative + " is not a committed JSON object"))
            value = {}
        else:
            if {key: v for key, v in value.items() if key not in body} != header:
                found.append(problem(name, "header", "the header is not the oracle's " + json.dumps(header)))
            if not all(isinstance(value.get(key), shape) for key, shape in body.items()):
                found.append(problem(name, "body", "the document holds " + ", ".join(
                    f"{key} as a {shape.__name__}" for key, shape in body.items())))
        values[name] = value
    return entries, values, found


def identify(name, rows, key, known):
    """Each row of a committed list, known by its document and position. Returns ({key: row} for each row whose key
    is known and appears once, the index id of each position, and a `row` entry and problem for every other row:
    an ambiguous or unknown row never takes another entry's verdict."""
    rows = rows if isinstance(rows, list) else []
    keys = [row.get(key) if isinstance(row, dict) else None for row in rows]
    unique, ids, entries, found = {}, [], [], []
    for position, (row, value) in enumerate(zip(rows, keys)):
        if isinstance(value, str) and value in known and keys.count(value) == 1:
            unique[value] = row
            ids.append(known[value])
            continue
        entry_id = f"{name}[{position}]"
        ids.append(entry_id)
        entries.append({"id": entry_id, "kind": "row", "document": name, "position": position, "status": "verified",
                        "depends": [name]})
        if not isinstance(value, str):
            found.append(problem(entry_id, "malformed", f"the row is not an object with a {key}"))
        elif value not in known:
            found.append(problem(entry_id, "unknown", f"no reader of the oracle judges the {key} {value!r}"))
        else:
            rows_of_value = ", ".join(str(i) for i, k in enumerate(keys) if k == value)
            found.append(problem(entry_id, "duplicate", f"rows {rows_of_value} all claim the {key} {value}"))
    return unique, ids, entries, found


def a1_listings(lock):
    """Index entries for A1's commit and each tree on the pinned paths, problems, and {path: {name: (type, sha)}}
    for each tree proven from A1 down. A tree is proven only when its parent is, its listing is in the API's exact
    form, and the listing hashes to the tree its parent names."""
    raw, trees = lock.get("a1_commit"), lock.get("trees")
    trees = trees if isinstance(trees, dict) else {}
    entries = [{"id": "a1", "kind": "commit", "object": A1, "status": "verified",
                "depends": ["input:core-059", "lock"]}]
    found = [] if sorted(trees) == TREE_PATHS else [
        problem("lock", "trees", "the lock holds the trees on the pinned paths, no more and no fewer")]
    named, listings = {}, {}
    if isinstance(raw, str) and git_sha(b"commit", raw.encode("utf-8")) == A1:
        named[""] = commit_tree(raw.encode("utf-8"))
    else:
        found.append(problem("a1", "commit", "the committed commit object does not hash to A1"))
    for path in TREE_PATHS:
        entry = {"id": tree_id(path), "kind": "tree", "path": path or ".", "status": "verified",
                 "depends": [tree_id(path.rpartition("/")[0]) if path else "a1"]}
        entries.append(entry)
        named_by_proof = path.rpartition("/")[0] in listings if path else "" in named
        if not named_by_proof:
            continue
        if path not in named:
            found.append(problem(entry["id"], "missing", "A1 has no directory " + path))
            continue
        entry["object"] = named[path]
        parsed = listing(trees.get(path))
        if parsed is None:
            found.append(problem(entry["id"], "listing", "the listing is not A1's exact tree form: one "
                                 "`<mode> <type> <40-hex oid>\\t<name>` line per entry, the type its mode implies"))
            continue
        if tree_sha(trees[path]) != named[path]:
            found.append(problem(entry["id"], "tree", f"the listing does not hash to {named[path]}, the tree A1 names"))
            continue
        listings[path] = parsed
        named.update({join(path, name): sha for name, (kind, sha) in parsed.items() if kind == "tree"})
    return entries, found, listings


def a1_name(at_a1, version):
    """The one file A1's migrations tree holds for a version, or None when it holds none or several. This name, never
    a path the lock states, is where the version's committed bytes live."""
    names = [name for name, (kind, _) in at_a1.items() if kind == "blob" and name.startswith(version + "_")]
    return names[0] if len(names) == 1 else None


def verified_migration(entry, version, previous, migration, at_a1, name, directory):
    """Problems of a migration the lock signs and, when its bytes are A1's, what its upgrade and downgrade do."""
    if at_a1[name] != ("blob", migration["blob_sha"]):
        return [problem(entry, "tree", "the blob is not the one A1 names at " + migration["path"])], None
    file = directory / "migrations" / name
    if not file.is_file():
        return [problem(entry, "file", "committed bytes are missing: migrations/" + name)], None
    data = file.read_bytes()
    actual = hashes(data)
    mismatched = [problem(entry, key, f"committed bytes give {actual[key]}, the lock says {migration[key]}")
                  for key in ("bytes", "sha256", "blob_sha") if actual[key] != migration[key]]
    if mismatched:
        return mismatched, None
    try:
        facts = ddl(data)
    except (SyntaxError, UnicodeDecodeError, ValueError) as error:
        return [problem(entry, "ddl", "committed bytes do not parse: " + str(error))], None
    found = [problem(entry, "ddl", key + " differs from the committed bytes")
             for key in ("revision", "down_revision", "summary", "definitions", "statements")
             if facts[key] != migration[key]]
    if (migration["down_revision"], migration["revision"]) != (previous, version):
        found.append(problem(entry, "chain", "revision does not follow " + previous))
    if found:
        return found, None
    try:
        return [], derive(version, data)
    except Exception as error:
        return [problem(entry, "semantics", f"{type(error).__name__}: {error}")], None


def mentions(text, name):
    """Whether the text names a table, or a column by its own name."""
    return re.search(r"(?<!\w)" + re.escape(name.rpartition(".")[2]) + r"(?!\w)", text) is not None


def judgment_problems(entry, judgment, taskbook_row, derived):
    """Problems of a complete hand-written judgment: its owner is one of the migration's cards, it contradicts
    neither itself nor upstream's words, and, once the bytes verify, it holds against what they do and its loss
    text names what is lost."""
    found = []
    if judgment["data_owner"] not in taskbook_row["cards"]:
        found.append(problem(entry, "owner", "the data owner is not one of the migration's cards"))
    rebuildable, lost, loses = judgment["rebuildable"], judgment["lost"], judgment["downgrade_loses"]
    if not (isinstance(rebuildable, list) and isinstance(lost, list) and isinstance(loses, str)
            and all(isinstance(name, str) for name in rebuildable + lost)):
        return found + [problem(entry, "judgment", "rebuildable and lost list names; downgrade_loses is text")]
    if derived is None:
        return found
    upgrade = derived["upgrade"]
    changed = {item.split(" ", 1)[1] for item in upgrade["creates"] + upgrade["drops"]} | set(upgrade["writes"])
    absent = [name for name in rebuildable if name not in changed]
    contradicted = [name for name in rebuildable if name in lost or name in derived["unrebuildable"]]
    if absent or contradicted:
        found.append(problem(entry, "rebuildable", "; ".join(
            ([f"upgrade neither creates, drops nor rewrites {', '.join(absent)}"] if absent else [])
            + ([f"{', '.join(contradicted)} cannot be rebuilt, by the map's losses or upstream's own words"]
               if contradicted else []))))
    silent = [f"{direction} drops {item}" for direction in ("upgrade", "downgrade")
              for item in derived[direction]["drops"]
              if item.split(" ", 1)[0] in ("table", "column") and item.split(" ", 1)[1] not in rebuildable + lost]
    silent += [f"{direction} deletes rows of {table}" for direction in ("upgrade", "downgrade")
               for table in derived[direction]["deletes"] if table not in lost]
    silent += [f"upgrade neither creates, drops nor rewrites {name}" for name in lost if name not in changed]
    silent += [f"upstream says {name} cannot be rebuilt" for name in derived["unrebuildable"] if name not in lost]
    silent += [f"the loss text does not name {name}" for name in lost if not mentions(loses, name)]
    if silent or not loses:
        found.append(problem(entry, "loss", "the losses are not what the bytes discard: "
                             + ("; ".join(silent) or "downgrade_loses is empty")))
    return found


def semantic_row(entry, migration, taskbook_row, authored, derived):
    """One map row, from the taskbook's text, the hand-written judgment and what the bytes do, and the problems of
    that judgment. The row is signed only when the lock signs the bytes and a person's judgment of them holds."""
    judgment = {key: authored.get(key) for key in AUTHORED}
    judged_by_hand = None not in judgment.values()
    found = judgment_problems(entry, judgment, taskbook_row, derived) if judged_by_hand else []
    row = {"version": migration["version"], "file": taskbook_row["filename"],
           "status": migration["status"] if judged_by_hand and not found else "pending",
           "semantics": taskbook_row["semantics"], "cards": taskbook_row["cards"],
           "failure_acceptance": taskbook_row["failure_acceptance"], "taskbook_rollback": taskbook_row["rollback"],
           **judgment}
    if migration["status"] == "verified":
        row.update(blob_sha=migration["blob_sha"], upstream_summary=migration["summary"],
                   ddl_lines={d["name"]: d["lines"] for d in migration["definitions"]
                              if d["name"] in ("upgrade", "downgrade")},
                   upgrade=derived["upgrade"], downgrade=derived["downgrade"])
        if not judged_by_hand:
            row["reason"] = NO_JUDGMENT
        elif found:
            row["reason"] = "the hand-written judgment does not hold: " + "; ".join(
                p["rule"] + ": " + p["detail"] for p in found)
    else:
        row["reason"] = migration.get("reason")
    return row, found


def semantic_map(rows):
    return {**MAP_HEADER, "migrations": rows}


def map_row_problems(entry, migration, mapped, taskbook_row, derived):
    """A map row is the row fetch writes from its lock row, taskbook row and bytes, and its hand-written judgment
    holds. A judgment that fails is reported for itself, whatever status the row claims."""
    expected, found = semantic_row(entry, migration, taskbook_row, mapped, derived)
    ignored = ("status", "reason") if found else ()
    differ = sorted(key for key in expected.keys() | mapped.keys()
                    if key not in ignored and expected.get(key) != mapped.get(key))
    return ([problem(entry, "semantic_map", "the row differs from the lock, the taskbook and the bytes in "
                     + ", ".join(differ))] if differ else []) + found


def judge_migration(version, previous, migration, mapped, taskbook, at_a1, directory):
    """The problems of one migration, judged only once A1's listing of its directory and the taskbook map verify.
    Its file is the one A1's tree names for the version, never a path the lock states."""
    entry = "migration:" + version
    if migration is None:
        return [problem(entry, "lock", "the lock has no single row for " + version)]
    if at_a1 is None or taskbook is None:
        return []
    name = a1_name(at_a1, version)
    path = MIGRATIONS_DIR + "/" + name if name else None
    found = [] if migration.get("path") == path else [problem(
        entry, "path", f"the lock names {migration.get('path')}, but A1's tree holds "
        + (path or f"no single {version}_* file"))]
    derived = None
    if migration.get("status") == "verified":
        if found or not path:
            return found or [problem(entry, "tree", f"A1's tree holds no single {version}_* file to verify")]
        found, derived = verified_migration(entry, version, previous, migration, at_a1, name, directory)
        if derived is None:
            return found
    elif migration.get("status") == "pending":
        found += [] if migration.get("reason") else [problem(entry, "reason", "a pending migration names why")]
        if name and (directory / "migrations" / name).is_file():
            found.append(problem(entry, "file", "a pending migration has committed bytes: migrations/" + name))
    else:
        return found + [problem(entry, "status", "status is verified or pending")]
    if mapped is None:
        return found + [problem(entry, "semantic_map", "the map has no single row for " + version)]
    return found + map_row_problems(entry, migration, mapped, taskbook[version], derived)


def migration_entry(version, migration, mapped):
    """The index entry of one migration: its bytes as the lock signs them, its status as the map row has it."""
    migration, mapped = migration or {}, mapped or {}
    entry = {"id": "migration:" + version, "kind": "migration", "status": mapped.get("status", migration.get("status")),
             "depends": [tree_id(MIGRATIONS_DIR), "input:migration-map", "lock", "semantic-map"]}
    if isinstance(migration.get("path"), str):
        entry.update(path=migration["path"], file="migrations/" + migration["path"].rpartition("/")[2])
    if migration.get("status") == "verified":
        entry.update({key: migration[key] for key in ("blob_sha", "bytes", "sha256") if key in migration})
    if entry["status"] == "pending":
        entry["reason"] = mapped.get("reason", migration.get("reason"))
    return entry


def judge_migrations(locked, mapped, taskbook, listings, directory):
    at_a1 = listings.get(MIGRATIONS_DIR)
    later = sorted(n for n in at_a1 or {} if n[:4].isdigit() and n[:4] > VERSIONS[-1])
    found = [problem("lock", "head", "migrations after 0171 at A1: " + ", ".join(later))] if later else []
    entries, previous = [], f"{int(VERSIONS[0]) - 1:04d}"
    for version in VERSIONS:
        entries.append(migration_entry(version, locked.get(version), mapped.get(version)))
        found += judged("migration:" + version, judge_migration, version, previous, locked.get(version),
                        mapped.get(version), taskbook, at_a1, directory)
        previous = version
    return entries, found


def judge_fact(fact_id, item, listings, root, read):
    """A fact is what A1's bytes read; the source is read only once A1's listing of its directory verifies, and what
    it reads is kept in `read` whatever the baseline's row says."""
    path = FACTS[fact_id][0]
    directory, _, name = path.rpartition("/")
    if directory not in listings:
        return []
    file = root / source_path(path)
    if not file.is_file():
        reason = item.get("reason") if item else None
        if item is None or (text(reason) and item == pending_fact(fact_id, reason)):
            return []
        return [problem(fact_id, "source", "without committed source bytes a fact stays pending with its reason")]
    data = file.read_bytes()
    sha = blob_sha(data)
    if listings[directory].get(name) != ("blob", sha):
        return [problem(fact_id, "source", source_path(path) + " is not the blob A1 names at " + path)]
    read[fact_id] = expected = read_fact(fact_id, path, sha, data.decode("utf-8"))
    differ = sorted(key for key in (item or {}).keys() | expected.keys() if (item or {}).get(key) != expected.get(key))
    if item is not None and differ:
        return [problem(fact_id, "fact", "differs from what the pinned bytes read in " + ", ".join(differ))]
    return []


def judge_facts(facts, ids, rows, listings, root):
    """Index entries and problems for each capability, which has one row, carries no retired value, and is what its
    pinned source bytes read; and {fact id: the fact as those bytes read it}."""
    found, read, entries = [], {}, []
    for entry_id, item in zip(ids, rows):
        if isinstance(item, dict) and item.get("id") in FACTS:
            value = item.get("value")
            found += [problem(entry_id, "retired", RETIRED[(item["id"], v)])
                      for v in (value if isinstance(value, list) else [value])
                      if isinstance(v, (str, int)) and (item["id"], v) in RETIRED]
    for fact_id, (path, _, _) in FACTS.items():
        item = facts.get(fact_id)
        entries.append({**(item or {}), "id": fact_id, "kind": "capability",
                        "depends": [tree_id(path.rpartition("/")[0]), "feature-parity-baseline"]})
        if item is None:
            found.append(problem(fact_id, "missing", "the baseline has no single row for " + fact_id))
        found += judged(fact_id, judge_fact, fact_id, item, listings, root, read)
    return entries, found, read


def recording_entries(protocols, directory):
    """One entry per model protocol A1 enumerates: pending while no recording exists, verified only for a real
    exchange, and rejected with the declaration it rests on."""
    entries, found = [], []
    for protocol in protocols:
        entry = {"id": "provider_recording:" + protocol, "kind": "provider_recording", "owner": "CORE-066",
                 "depends": ["model_protocols"]}
        relative = RECORDINGS + "/" + protocol + ".json"
        if not (directory / relative).is_file():
            entry.update(status="pending", reason="no recorded " + protocol + " provider exchange is committed; "
                         "CORE-066 records provider oracles in its domain")
        else:
            data = (directory / relative).read_bytes()
            why = exchange_problem(protocol, data)
            entry.update(file=relative, sha256=sha256(data), status="verified")
            if why is not None:
                found.append(problem(entry["id"], "recording", "the committed recording " + why))
        entries.append(entry)
    return entries, found


def coverage_entries(compare, listings):
    """Whether each upstream listing is the whole thing: compare commits, compare files, the migrations tree."""
    compare = compare or {}
    span = {"base": compare.get("base_commit"), "head": compare.get("head_commit")}
    commits = {"kind": "commits", **span, "listed": len(compare.get("commits", [])),
               "total": compare.get("total_commits")}
    files = {"kind": "compare", **span, "listed": len(compare.get("files_changed_summary", [])),
             "count": compare.get("files_changed_count"), "cap": COMPARE_FILE_CAP}
    tree = {"kind": "tree", "commit": A1, "path": MIGRATIONS_DIR}
    if MIGRATIONS_DIR in listings:
        tree["listed"] = len(listings[MIGRATIONS_DIR])
    complete = {"coverage:compare-commits": commits["listed"] == commits["total"],
                "coverage:compare-files": files["listed"] == files["count"] and files["listed"] < COMPARE_FILE_CAP,
                "coverage:migrations-tree": True}
    entries = []
    for entry_id, source, depends, reason in (
            ("coverage:compare-commits", commits, "input:compare", TRUNCATED["commits"]),
            ("coverage:compare-files", files, "input:compare", TRUNCATED["compare"]),
            ("coverage:migrations-tree", tree, tree_id(MIGRATIONS_DIR), None)):
        entry = {"id": entry_id, "kind": "coverage", "status": "verified" if complete[entry_id] else "pending",
                 "source": source, "depends": [depends]}
        entries.append(entry if complete[entry_id] else {**entry, "reason": reason})
    return entries


def settle(entries, problems):
    """Each entry's final status, in order: rejected, with why, when it or any entry it depends on is not verified.
    Every dependency precedes its dependents in `entries`."""
    reasons = {}
    for found in problems:
        reasons.setdefault(found["entry"], []).append(found["rule"] + ": " + found["detail"])
    verdicts = {}
    for entry in entries:
        why = reasons.get(entry["id"], []) + [
            f"depends on {d}, which is {verdicts[d]['status'] if d in verdicts else 'missing'}"
            for d in entry.pop("depends", ()) if verdicts.get(d, {}).get("status") != "verified"]
        if entry.get("status") not in ("verified", "pending") and not why:
            why = ["status is neither verified nor pending"]
        if why:
            entry.update(status="rejected", rejected=why)
        verdicts[entry["id"]] = {key: entry[key] for key in ("status", "rejected") if key in entry}
    return verdicts


def stamped(items, ids, verdicts):
    """Committed rows, each carrying the status its own index entry was judged to have."""
    return [{**{k: v for k, v in item.items() if k not in ("status", "rejected")}, **verdicts[entry_id]}
            if isinstance(item, dict) else item for entry_id, item in zip(ids, items)]


def coverage_report(index):
    """What the oracle read in full from upstream: every commit, tree, migration and source it did not reject, each
    with the entry it serves, that entry's status and, when pending, its reason."""
    reads = []
    for entry in index["entries"]:
        if entry["status"] == "rejected":
            continue
        judged_as = {"id": entry["id"], "status": entry["status"],
                     **({"reason": entry.get("reason")} if entry["status"] == "pending" else {})}
        if entry["kind"] == "commit":
            reads.append({**judged_as, "path": None, "object": entry["object"], "scope": "commit object"})
        elif entry["kind"] == "tree":
            reads.append({**judged_as, "path": entry["path"], "object": entry["object"], "scope": "tree listing"})
        elif entry["kind"] == "migration" and "blob_sha" in entry:
            reads.append({**judged_as, "path": entry["path"], "object": entry["blob_sha"], "scope": "full file"})
        elif entry["kind"] == "capability" and "blob_sha" in (entry.get("source") or {}):
            reads.append({**judged_as, "path": entry["source"]["path"], "object": entry["source"]["blob_sha"],
                          "scope": "full file"})
    return {**OUTPUT_HEADER, "inputs": [e for e in index["entries"] if e["kind"] == "input"],
            "entries": [e for e in index["entries"] if e["kind"] == "coverage"], "upstream_reads": reads}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def check(root=ROOT):
    """Every problem in the committed oracle, each at its own entry, judged offline from pinned bytes, with the
    index, the semantic map, the baseline and the coverage record carrying each entry's judged status."""
    root = Path(root)
    directory = root / ORACLES
    entries, trusted, problems = read_inputs(root)
    found_entries, values, found = documents(root)
    entries += found_entries
    problems += found
    lock, committed_map, baseline = values["lock"], values["semantic-map"], values["feature-parity-baseline"]
    rows = {"lock": (lock.get("migrations"), "version", MIGRATION_IDS),
            "semantic-map": (committed_map.get("migrations"), "version", MIGRATION_IDS),
            "feature-parity-baseline": (baseline.get("facts"), "id", {fact_id: fact_id for fact_id in FACTS})}
    unique, ids = {}, {}
    for name, (items, key, known) in rows.items():
        unique[name], ids[name], found_entries, found = identify(name, items, key, known)
        entries += found_entries
        problems += found
    found_entries, found, listings = a1_listings(lock)
    entries += found_entries
    problems += found
    if "input:core-059" not in trusted or any(p["entry"] == "lock" for p in problems):
        listings = {}
    found_entries, found = judge_migrations(unique["lock"], unique["semantic-map"],
                                            trusted.get("input:migration-map"), listings, directory)
    entries += found_entries
    problems += found
    facts = rows["feature-parity-baseline"][0]
    found_entries, found, read = judge_facts(unique["feature-parity-baseline"], ids["feature-parity-baseline"],
                                             facts if isinstance(facts, list) else [], listings, root)
    entries += found_entries
    problems += found
    found_entries, found = recording_entries(read.get("model_protocols", {}).get("value") or [], directory)
    entries += found_entries + coverage_entries(trusted.get("input:compare"), listings)
    problems += found
    verdicts = settle(entries, problems)
    summary = {}
    for entry in entries:
        counts = summary.setdefault(entry["kind"], {"verified": 0, "pending": 0, "rejected": 0})
        counts[entry["status"]] += 1
    index = {**OUTPUT_HEADER, "summary": summary, "entries": entries}

    def stamped_rows(name):
        items = rows[name][0]
        return stamped(items, ids[name], verdicts) if isinstance(items, list) else []
    return {"lock": lock, "index": index, "coverage": coverage_report(index), "problems": problems,
            "semantic_map": {**committed_map, "migrations": stamped_rows("semantic-map")},
            "baseline": {**baseline, "facts": stamped_rows("feature-parity-baseline")}}


def gh(path):
    result = subprocess.run(["gh", "api", path], capture_output=True)
    if result.returncode:
        raise LookupError(result.stderr.decode("utf-8", errors="replace").strip() or "gh api failed")
    return json.loads(result.stdout)


def pinned_bytes(file, sha, mirror=None):
    """Blob sha's bytes: the committed file when it already holds them, else the taskbook's copy when it holds
    the same blob, else downloaded; written into the committed file."""
    if file.is_file():
        data = file.read_bytes()
        if blob_sha(data) == sha:
            return data
    data = committed(mirror) if mirror is not None else None
    if data is None or blob_sha(data) != sha:
        data = base64.b64decode(gh(f"repos/{REPOSITORY}/git/blobs/{sha}")["content"])
        if blob_sha(data) != sha:
            raise LookupError("downloaded bytes do not hash to blob " + sha)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(data)
    return data


def a1_commit_object():
    """A1's raw commit object, rebuilt from the API's signed payload and checked against A1."""
    verification = gh(f"repos/{REPOSITORY}/git/commits/{A1}").get("verification") or {}
    if not (verification.get("payload") and verification.get("signature")):
        raise SystemExit("the API gives no signed payload for A1, so its commit object cannot be rebuilt")
    header, _, message = verification["payload"].partition("\n\n")
    raw = header + "\ngpgsig " + "\n ".join(verification["signature"].split("\n")) + "\n\n" + message
    if git_sha(b"commit", raw.encode("utf-8")) != A1:
        raise SystemExit("the rebuilt commit object does not hash to A1")
    return raw


def same_compare(taskbook):
    """Stop unless GitHub's compare A0...A1 lists exactly the taskbook's commits and files."""
    live = gh(f"repos/{REPOSITORY}/compare/{A0}...{A1}")

    def shape(base, ahead, commits, files):
        return (base, ahead, [c["sha"] for c in commits],
                [(f["filename"], f["status"], f["additions"], f["deletions"]) for f in files])
    if (shape(live["base_commit"]["sha"], live["ahead_by"], live["commits"], live["files"])
            != shape(taskbook["base_commit"], taskbook["ahead_by"], taskbook["commits"],
                     taskbook["files_changed_summary"])):
        raise SystemExit("GitHub's compare A0...A1 differs from the taskbook compare")


def a1_trees(root_tree):
    """Listings of every tree on the pinned paths, walked down from the A1 root tree."""
    trees, shas = {}, {"": root_tree}
    for path in TREE_PATHS:
        if path not in shas:
            raise SystemExit("A1 has no directory " + path)
        tree = gh(f"repos/{REPOSITORY}/git/trees/{shas[path]}")
        trees[path] = [f"{e['mode']} {e['type']} {e['sha']}\t{e['path']}" for e in tree["tree"]]
        if tree["truncated"] or listing(trees[path]) is None or tree_sha(trees[path]) != shas[path]:
            raise SystemExit("the listing of " + (path or ".") + " is not its whole tree")
        shas.update({join(path, e["path"]): e["sha"] for e in tree["tree"] if e["type"] == "tree"})
    return trees


def fetch_migration(version, at_a1, directory):
    """The lock row of one migration and what its bytes do, derived from the very bytes verified as A1's blob."""
    name = a1_name(at_a1, version)
    if name is None:
        return {"version": version, "status": "pending",
                "reason": f"A1's {MIGRATIONS_DIR} holds no single {version}_* file"}, None
    path = MIGRATIONS_DIR + "/" + name
    try:
        data = pinned_bytes(directory / "migrations" / name, at_a1[name][1])
    except LookupError as error:
        return {"version": version, "path": path, "status": "pending", "reason": "fetch failed: " + str(error)}, None
    return {"version": version, "path": path, "status": "verified", **hashes(data), **ddl(data)}, derive(version, data)


def fetch_fact(fact_id, at_a1, root):
    path = FACTS[fact_id][0]
    directory, _, name = path.rpartition("/")
    kind, sha = at_a1[directory].get(name, (None, None))
    if kind != "blob":
        return pending_fact(fact_id, "A1 has no " + path)
    mirror = root / SOURCE_COPIES[path] if path in SOURCE_COPIES else None
    try:
        data = pinned_bytes(root / source_path(path), sha, mirror)
    except LookupError as error:
        return pending_fact(fact_id, "fetch failed: " + str(error))
    return read_fact(fact_id, path, sha, data.decode("utf-8"))


def authored_rows(root):
    """The hand-written judgments fetch keeps, by version, and the problems that make it refuse: a map that is not
    a JSON object with a migrations list, or rows it cannot tell apart. Without a map there is no judgment yet."""
    data = committed(root / SEMANTIC_MAP)
    existing = decoded(data) if data is not None else {"migrations": []}
    if not (isinstance(existing, dict) and isinstance(existing.get("migrations"), list)):
        return {}, [problem("semantic-map", "malformed", "the hand-written map is not a JSON object with a list of "
                            "migrations, so fetch would lose its judgments")]
    authored, _, _, found = identify("semantic-map", existing["migrations"], "version", MIGRATION_IDS)
    return authored, found


def fetch(root=ROOT):
    """Rewrite the lock and the oracles from A1 and return the problems of hand-written judgments it wrote pending,
    or return the input problems and write nothing. Bytes already committed as A1's blobs are kept, not refetched;
    of the files A1's tree or the program names under ORACLES, those this run could not pin are removed."""
    root = Path(root)
    directory = root / ORACLES
    _, trusted, refused = read_inputs(root)
    authored, ambiguous = authored_rows(root)
    if refused or ambiguous:
        return refused + ambiguous
    raw = a1_commit_object()
    same_compare(trusted["input:compare"])
    trees = a1_trees(commit_tree(raw.encode("utf-8")))
    at_a1 = {path: listing(lines) for path, lines in trees.items()}
    fetched = {version: fetch_migration(version, at_a1[MIGRATIONS_DIR], directory) for version in VERSIONS}
    facts = [fetch_fact(fact_id, at_a1, root) for fact_id in FACTS]
    rows, wrong = [], []
    for version, (migration, derived) in fetched.items():
        row, found = semantic_row("migration:" + version, migration, trusted["input:migration-map"][version],
                                  authored.get(version, {}), derived)
        rows.append(row)
        wrong += found
    oracle_files = {directory / "migrations" / name for version in VERSIONS
                    if (name := a1_name(at_a1[MIGRATIONS_DIR], version))}
    oracle_files |= {root / source_path(path) for path, _, _ in FACTS.values()}
    keep = {directory / "migrations" / m["path"].rpartition("/")[2] for m, _ in fetched.values()
            if m["status"] == "verified"}
    keep |= {root / source_path(f["source"]["path"]) for f in facts if "blob_sha" in f["source"]}
    for retired in oracle_files - keep:
        if retired.is_file():
            retired.unlink()
    write_json(root / LOCK, {**LOCK_HEADER, "a1_commit": raw, "trees": trees,
                             "migrations": [migration for migration, _ in fetched.values()]})
    write_json(root / BASELINE, {**BASELINE_HEADER, "facts": facts})
    write_json(root / SEMANTIC_MAP, semantic_map(rows))
    return wrong


def main():
    if sys.argv[1:] in (["fetch"], ["check"]):
        problems = fetch() if sys.argv[1] == "fetch" else check()["problems"]
        print(json.dumps(problems, indent=2, ensure_ascii=False))
        return 1 if problems else 0
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
