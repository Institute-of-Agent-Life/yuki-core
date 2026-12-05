"""Upstream 0171 behavior oracle pinned at A1 for the v4.1 delta cards (CORE-062).

check() needs no network. It recomputes every fact from committed bytes and binds those bytes to values
pinned outside the data it checks: A1, which CORE-059's source lock must name, through the commit object
and each tree down to the file, and the taskbook's own SHA256SUMS for the taskbook inputs. Each entry is
judged on its own and is verified only when it and every entry it depends on verify: a pending entry keeps
its reason, a rejected one says why, and one bad entry never hides or crashes the rest.

fetch() reads the same inputs through the same reader and refuses, writing nothing, while any of them fails.
It then reads only what it needs from GitHub through `gh api`: the A1 commit object, the trees on each
pinned path, and the blobs the checkout does not already hold. It rewrites
baseline/v4/upstream-0171.lock.json and baseline/v4/delta-oracles/.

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
RECORDINGS = "provider-recordings"
# CORE-059's source lock names the oracle commit this card must pin.
CORE_059 = "baseline/v4/source-lock.json"
TASKBOOK = "docs/taskbook/v4.1"
MIGRATION_MAP = TASKBOOK + "/audit/migration-map.json"
COMPARE = TASKBOOK + "/audit/source/upstream-yuki-delta/compare-329ca7c-to-HEAD.json"
# The taskbook's own checksums pin every taskbook file check() reads.
TASKBOOK_SUMS = TASKBOOK + "/SHA256SUMS.txt"
INPUTS = {"input:compare": COMPARE, "input:migration-map": MIGRATION_MAP}
# Capability sources the taskbook bundle already holds byte for byte; every other one is under ORACLES/sources.
SOURCE_COPIES = {
    "docs/architecture/tool-kernel.md": TASKBOOK + "/audit/source/upstream-yuki-delta/tool-kernel.md",
    "packages/yuki-agent-connector/pyproject.toml": TASKBOOK + "/audit/source/upstream-yuki-delta/connector-pyproject.toml",
}
MIGRATIONS_DIR = "migrations/versions"
VERSIONS = [f"{n:04d}" for n in range(157, 172)]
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
    "0165": (("memory_facts.last_injected_at",), "old values are not restored"),
    "0171": (("model_context_selections",), "the discarded selections are not restored"),
}

TRUNCATED = {
    "compare": (f"GitHub's compare API lists at most {COMPARE_FILE_CAP} changed files, so this summary is not "
                "the changed tree; CORE-063 to CORE-073 read their own domain diffs"),
    "commits": "the compare lists fewer commits than it counts",
}


def text(value):
    return isinstance(value, str) and value != ""


def fits(value, fields):
    """A JSON object holding every field, each in its shape."""
    return isinstance(value, dict) and all(key in value and shape(value[key]) for key, shape in fields.items())


def holding(**fields):
    return lambda value: fits(value, fields)


def objects(**fields):
    """A non-empty list of JSON objects, each holding every field in its shape."""
    return lambda value: isinstance(value, list) and bool(value) and all(fits(item, fields) for item in value)


# One recorded exchange of each model protocol: (request path ending, request body fields, response body fields).
EXCHANGES = {
    "chat_completions": (r"/chat/completions$", {"model": text, "messages": objects(role=text)},
                         {"choices": objects(message=holding(role=text))}),
    "responses": (r"/responses$", {"model": text, "input": lambda value: text(value) or objects()(value)},
                  {"output": objects(type=text)}),
    "anthropic_messages": (r"/messages$", {"model": text, "max_tokens": lambda value: type(value) is int and value > 0,
                                           "messages": objects(role=text)},
                           {"content": objects(type=text)}),
    "gemini": (r":(?:streamG|g)enerateContent$", {"contents": objects(parts=objects())},
               {"candidates": objects(content=holding(parts=objects()))}),
}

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
    if match := re.match(r"(?:INSERT INTO|UPDATE|DELETE FROM) (\w+)", sql, re.I):
        return [("write", "table", match[1])]
    if re.match(r"SELECT\b", sql, re.I):
        return []
    raise ValueError("no reading for the statement " + sql[:60])


def events(calls):
    """(action, kind, name) of every schema change and row write in recorded calls."""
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
    """Tables the SQL literals of one function write, run or not: the rows a data migration rewrites."""
    body = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function)
    return {match[1] for node in ast.walk(body) if isinstance(node, ast.Constant) and isinstance(node.value, str)
            for match in [re.match(r"\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+(\w+)", node.value)] if match}


def schema_change(calls, writes):
    """What one direction leaves behind: objects it creates or drops for good, and tables whose rows it writes."""
    created, dropped, transient, writes = set(), set(), set(), set(writes)
    for action, kind, name in events(calls):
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
    gone = transient | {item.split(" ", 1)[1] for item in dropped}
    return {"creates": sorted(created), "drops": sorted(dropped), "writes": sorted(writes - gone)}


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
    return SOURCE_COPIES.get(path, ORACLES + "/sources/" + path)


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


def document(path, name, problems):
    """A committed JSON object, or {} with that document's problem when it is missing or not an object."""
    try:
        value = json.loads(path.read_bytes().decode("utf-8")) if path.is_file() else None
    except ValueError as error:
        value = error
    if not isinstance(value, dict):
        problems.append(problem(name, "malformed", f"{path.name} is not a committed JSON object"))
        return {}
    return value


def read_inputs(root):
    """What both entry points trust, each file read once: CORE-059's pin of A1, then each taskbook input parsed
    from the very bytes whose sha256 the taskbook's SHA256SUMS pins. Returns (index entries, {verified input id:
    its parsed value}, problems)."""
    entries, trusted, found = [], {}, []
    pin = {"id": "input:core-059", "kind": "input", "path": CORE_059, "status": "verified"}
    oracle = document(root / CORE_059, "input:core-059", []).get("oracle")
    named = (oracle.get("repository"), oracle.get("current_reference_commit")) if isinstance(oracle, dict) else None
    if named == (REPOSITORY, A1):
        trusted[pin["id"]] = A1
    else:
        found.append(problem(pin["id"], "pin", f"{CORE_059} does not name {A1} of {REPOSITORY}, the oracle's A1"))
    entries.append(pin)
    sums = {}
    if (root / TASKBOOK_SUMS).is_file():
        for line in (root / TASKBOOK_SUMS).read_text(encoding="utf-8").splitlines():
            digest, _, name = line.partition("  ")
            sums[TASKBOOK + "/" + name] = digest
    for entry_id, relative in INPUTS.items():
        data = (root / relative).read_bytes() if (root / relative).is_file() else None
        entry = {"id": entry_id, "kind": "input", "path": relative, "sha256": None if data is None else sha256(data),
                 "pinned_by": TASKBOOK_SUMS, "status": "verified"}
        entries.append(entry)
        if data is None or entry["sha256"] != sums.get(relative):
            found.append(problem(entry_id, "sha256", f"{relative} does not hash to the sha256 {TASKBOOK_SUMS} pins"))
        else:
            trusted[entry_id] = json.loads(data.decode("utf-8"))
    compare = trusted.get("input:compare")
    if compare is not None and (compare.get("base_commit"), compare.get("head_commit")) != (A0, A1):
        found.append(problem("input:compare", "pin", f"the taskbook compare does not span {A0}...{A1}"))
        del trusted["input:compare"]
    return entries, trusted, found


def a1_listings(lock):
    """Index entries for A1's commit and each tree on the pinned paths, problems, and {path: {name: (type, sha)}}
    for each tree proven from A1 down. A tree is proven only when its parent is, its listing is in the API's exact
    form, and the listing hashes to the tree its parent names."""
    raw, trees = lock.get("a1_commit"), lock.get("trees")
    trees = trees if isinstance(trees, dict) else {}
    entries = [{"id": "a1", "kind": "commit", "object": A1, "status": "verified", "depends": ["input:core-059"]}]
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


def verified_migration(entry, version, previous, migration, at_a1, directory):
    """Problems of a migration the lock signs and, when its bytes are A1's, what its upgrade and downgrade do."""
    path = migration["path"]
    name = path.rpartition("/")[2]
    found = []
    if path != MIGRATIONS_DIR + "/" + name or not name.startswith(version + "_"):
        found.append(problem(entry, "path", path + " is not a " + version + " file in " + MIGRATIONS_DIR))
    if at_a1.get(name) != ("blob", migration["blob_sha"]):
        found.append(problem(entry, "tree", "the blob is not the one A1 names at " + path))
    file = directory / "migrations" / name
    if not file.is_file():
        return found + [problem(entry, "file", "committed bytes are missing: migrations/" + name)], None
    data = file.read_bytes()
    actual = hashes(data)
    mismatched = [problem(entry, key, f"committed bytes give {actual[key]}, the lock says {migration[key]}")
                  for key in ("bytes", "sha256", "blob_sha") if actual[key] != migration[key]]
    if mismatched:
        return found + mismatched, None
    try:
        facts = ddl(data)
    except (SyntaxError, UnicodeDecodeError, ValueError) as error:
        return found + [problem(entry, "ddl", "committed bytes do not parse: " + str(error))], None
    found += [problem(entry, "ddl", key + " differs from the committed bytes")
              for key in ("revision", "down_revision", "summary", "definitions", "statements")
              if facts[key] != migration[key]]
    if (migration["down_revision"], migration["revision"]) != (previous, version):
        found.append(problem(entry, "chain", "revision does not follow " + previous))
    if found:
        return found, None
    try:
        derived = semantics(data)
    except Exception as error:
        return [problem(entry, "semantics", f"{type(error).__name__}: {error}")], None
    unrebuildable, words = UNREBUILDABLE.get(version, ((), ""))
    if words not in " ".join(data.decode("utf-8").split()):
        return [problem(entry, "unrebuildable", "A1's bytes do not say: " + words)], None
    return [], {**derived, "unrebuildable": unrebuildable}


def semantic_row(migration, taskbook_row, authored, derived):
    """One map row: the taskbook's text, the hand-written judgment and what the bytes do. It is signed only
    when the lock signs the bytes and a person has written every judgment field."""
    judgment = {key: authored.get(key) for key in AUTHORED}
    judged_by_hand = None not in judgment.values()
    row = {"version": migration["version"], "file": taskbook_row["filename"],
           "status": migration["status"] if judged_by_hand else "pending",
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
    else:
        row["reason"] = migration.get("reason")
    return row


def semantic_map(rows):
    return {"format": 3, "repository": REPOSITORY, "a1": A1, "numbering": NUMBERING,
            "rebuildable_means": REBUILDABLE_MEANS, "lost_means": LOST_MEANS, "migrations": rows}


def mentions(text, name):
    """Whether the text names a table, or a column by its own name."""
    return re.search(r"(?<!\w)" + re.escape(name.rpartition(".")[2]) + r"(?!\w)", text) is not None


def map_row_problems(entry, migration, mapped, taskbook_row, derived):
    """A map row matches its lock row, taskbook row and bytes; its hand-written judgment holds against the DDL,
    contradicts neither itself nor upstream's words, and its loss text names what is lost."""
    expected = semantic_row(migration, taskbook_row, mapped, derived)
    differ = sorted(key for key in expected.keys() | mapped.keys() if expected.get(key) != mapped.get(key))
    found = [problem(entry, "semantic_map", "the row differs from the lock, the taskbook and the bytes in "
                     + ", ".join(differ))] if differ else []
    judgment = {key: mapped.get(key) for key in AUTHORED}
    if None in judgment.values():
        return found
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
    silent += [f"upgrade neither creates, drops nor rewrites {name}" for name in lost if name not in changed]
    silent += [f"upstream says {name} cannot be rebuilt" for name in derived["unrebuildable"] if name not in lost]
    silent += [f"the loss text does not name {name}" for name in lost if not mentions(loses, name)]
    if silent or not loses:
        found.append(problem(entry, "loss", "the losses are not what the bytes discard: "
                             + ("; ".join(silent) or "downgrade_loses is empty")))
    return found


def judge_migration(version, previous, migration, mapped, taskbook, at_a1, directory):
    """The problems of one migration, judged only once A1's listing of its directory and the taskbook map verify."""
    entry = "migration:" + version
    if at_a1 is None or taskbook is None:
        return []
    if version not in taskbook:
        return [problem(entry, "taskbook", "the taskbook's migration map has no row for " + version)]
    derived = None
    if migration.get("status") == "verified":
        found, derived = verified_migration(entry, version, previous, migration, at_a1, directory)
        if derived is None:
            return found
    elif migration.get("status") == "pending":
        found = [] if migration.get("reason") else [problem(entry, "reason", "a pending migration names why")]
        if list((directory / "migrations").glob(version + "_*")):
            found.append(problem(entry, "file", "a pending migration has committed bytes"))
    else:
        return [problem(entry, "status", "status is verified or pending")]
    if not isinstance(mapped, dict):
        return found + [problem(entry, "semantic_map", "the map has no row for " + version)]
    return found + map_row_problems(entry, migration, mapped, taskbook[version], derived)


def migration_entry(version, migration, mapped):
    """The index entry of one migration: its bytes as the lock signs them, its status as the map row has it."""
    mapped = mapped if isinstance(mapped, dict) else {}
    entry = {"id": "migration:" + version, "kind": "migration", "status": mapped.get("status", migration.get("status")),
             "depends": [tree_id(MIGRATIONS_DIR), "input:migration-map"]}
    if isinstance(migration.get("path"), str):
        entry.update(path=migration["path"], file="migrations/" + migration["path"].rpartition("/")[2])
    if migration.get("status") == "verified":
        entry.update({key: migration[key] for key in ("blob_sha", "bytes", "sha256") if key in migration})
    if entry["status"] == "pending":
        entry["reason"] = mapped.get("reason", migration.get("reason"))
    return entry


def rows_by_version(rows):
    rows = rows if isinstance(rows, list) else []
    return {row["version"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("version"), str)}


def judge_migrations(lock, committed_map, taskbook, listings, directory):
    found = []
    for name, rows in (("lock", lock.get("migrations")), ("semantic-map", committed_map.get("migrations"))):
        if not isinstance(rows, list) or [row.get("version") if isinstance(row, dict) else None
                                          for row in rows] != VERSIONS:
            found.append(problem(name, "versions", "the " + name + " lists 0157 through 0171 once each, in order"))
    locked, mapped = rows_by_version(lock.get("migrations")), rows_by_version(committed_map.get("migrations"))
    header = {k: v for k, v in semantic_map(None).items() if k != "migrations"}
    if {k: v for k, v in committed_map.items() if k != "migrations"} != header:
        found.append(problem("semantic-map", "header", "the map header differs from the oracle's"))
    at_a1 = listings.get(MIGRATIONS_DIR)
    later = sorted(n for n in at_a1 or {} if n[:4].isdigit() and n[:4] > VERSIONS[-1])
    if later:
        found.append(problem("lock", "head", "migrations after 0171 at A1: " + ", ".join(later)))
    entries, previous = [], f"{int(VERSIONS[0]) - 1:04d}"
    for version in VERSIONS:
        if version in locked:
            entries.append(migration_entry(version, locked[version], mapped.get(version)))
            found += judged("migration:" + version, judge_migration, version, previous, locked[version],
                            mapped.get(version), taskbook, at_a1, directory)
        previous = version
    return entries, found


def judge_fact(item, listings, root, read):
    """A fact is what A1's bytes read; the source is read only once A1's listing of its directory verifies."""
    fact_id = item["id"]
    path = FACTS[fact_id][0]
    directory, _, name = path.rpartition("/")
    if directory not in listings:
        return []
    file = root / source_path(path)
    if not file.is_file():
        reason = item.get("reason")
        if text(reason) and item == pending_fact(fact_id, reason):
            return []
        return [problem(fact_id, "source", "without committed source bytes a fact stays pending with its reason")]
    data = file.read_bytes()
    sha = blob_sha(data)
    if listings[directory].get(name) != ("blob", sha):
        return [problem(fact_id, "source", source_path(path) + " is not the blob A1 names at " + path)]
    read[fact_id] = expected = read_fact(fact_id, path, sha, data.decode("utf-8"))
    differ = sorted(key for key in item.keys() | expected.keys() if item.get(key) != expected.get(key))
    if differ:
        return [problem(fact_id, "fact", "differs from what the pinned bytes read in " + ", ".join(differ))]
    return []


def judge_facts(baseline, listings, root):
    """Index entries and problems for each capability, which appears once, carries no retired value, and is what
    its pinned source bytes read; and {fact id: the fact as those bytes read it}."""
    facts, read = baseline.get("facts"), {}
    found = [] if isinstance(facts, list) and all(isinstance(item, dict) for item in facts) else [
        problem("feature-parity-baseline", "malformed", "facts is a list of objects")]
    facts = [item for item in facts if isinstance(item, dict)] if isinstance(facts, list) else []
    ids = [item.get("id") if isinstance(item.get("id"), str) else repr(item.get("id")) for item in facts]
    found += [problem(fact_id, "missing", "the baseline has no " + fact_id) for fact_id in FACTS if fact_id not in ids]
    found += [problem(fact_id, "duplicate", "one fact per id")
              for fact_id in sorted({i for i in ids if ids.count(i) > 1})]
    found += [problem(fact_id, "unknown", "no reader can verify this fact") for fact_id in ids if fact_id not in FACTS]
    entries = []
    for fact_id, item in zip(ids, facts):
        value = item.get("value")
        found += [problem(fact_id, "retired", RETIRED[(fact_id, v)])
                  for v in (value if isinstance(value, list) else [value])
                  if isinstance(v, (str, int)) and (fact_id, v) in RETIRED]
        entry = {"kind": "capability", **item}
        entry.update(id=fact_id, kind="capability",
                     depends=[tree_id(FACTS[fact_id][0].rpartition("/")[0])] if fact_id in FACTS else [])
        entries.append(entry)
        if fact_id in FACTS and ids.count(fact_id) == 1:
            found += judged(fact_id, judge_fact, item, listings, root, read)
    return entries, found, read


def recording_entries(protocols, directory):
    """One entry per model protocol: pending while no recording exists, verified only for a real exchange."""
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


def stamped(items, entry_id, verdicts):
    """Committed items, each carrying the status its index entry was judged to have."""
    unjudged = {"status": "rejected", "rejected": ["no index entry judges it"]}
    return [{**{k: v for k, v in item.items() if k not in ("status", "rejected")},
             **verdicts.get(entry_id(item), unjudged)} if isinstance(item, dict) else item for item in items]


def coverage_report(index):
    """What the oracle read in full from upstream: every commit, tree, migration and source it did not reject."""
    reads = []
    for entry in index["entries"]:
        if entry["status"] == "rejected":
            continue
        if entry["kind"] == "commit":
            reads.append({"path": None, "object": entry["object"], "scope": "commit object"})
        elif entry["kind"] == "tree":
            reads.append({"path": entry["path"], "object": entry["object"], "scope": "tree listing"})
        elif entry["kind"] == "migration" and "blob_sha" in entry:
            reads.append({"path": entry["path"], "object": entry["blob_sha"], "scope": "full file"})
        elif entry["kind"] == "capability" and "blob_sha" in entry.get("source", {}):
            reads.append({"path": entry["source"]["path"], "object": entry["source"]["blob_sha"], "scope": "full file"})
    return {"format": 3, "inputs": [e for e in index["entries"] if e["kind"] == "input"],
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
    lock = document(root / LOCK, "lock", problems)
    baseline = document(directory / "feature-parity-baseline.json", "feature-parity-baseline", problems)
    committed_map = document(directory / "migration-semantic-map.json", "semantic-map", problems)
    if (lock.get("repository"), lock.get("a0"), lock.get("a1")) != (REPOSITORY, A0, A1):
        problems.append(problem("lock", "pin", "the lock is not pinned to A0 and A1 of " + REPOSITORY))
    if (baseline.get("repository"), baseline.get("commit")) != (REPOSITORY, A1):
        problems.append(problem("feature-parity-baseline", "pin", "facts are not read at A1 of " + REPOSITORY))
    found_entries, found, listings = a1_listings(lock)
    entries += found_entries
    problems += found
    if "input:core-059" not in trusted:
        listings = {}
    taskbook = trusted.get("input:migration-map")
    found_entries, found = judge_migrations(lock, committed_map, rows_by_version(taskbook) if taskbook else None,
                                            listings, directory)
    entries += found_entries
    problems += found
    found_entries, found, read = judge_facts(baseline, listings, root)
    entries += found_entries
    problems += found
    protocols = []
    if (read.get("model_protocols", {}).get("status") == "verified"
            and not any(p["entry"] == "model_protocols" for p in problems)):
        protocols = read["model_protocols"]["value"]
    found_entries, found = recording_entries(protocols, directory)
    entries += found_entries + coverage_entries(trusted.get("input:compare"), listings)
    problems += found
    verdicts = settle(entries, problems)
    summary = {}
    for entry in entries:
        counts = summary.setdefault(entry["kind"], {"verified": 0, "pending": 0, "rejected": 0})
        counts[entry["status"]] += 1
    index = {"format": 3, "repository": REPOSITORY, "a0": A0, "a1": A1, "summary": summary, "entries": entries}
    rows = committed_map.get("migrations") if isinstance(committed_map.get("migrations"), list) else []
    facts = baseline.get("facts") if isinstance(baseline.get("facts"), list) else []
    return {"lock": lock, "index": index, "coverage": coverage_report(index), "problems": problems,
            "semantic_map": {**committed_map,
                             "migrations": stamped(rows, lambda r: "migration:" + str(r.get("version")), verdicts)},
            "baseline": {**baseline, "facts": stamped(facts, lambda f: str(f.get("id")), verdicts)}}


def gh(path):
    result = subprocess.run(["gh", "api", path], capture_output=True)
    if result.returncode:
        raise LookupError(result.stderr.decode("utf-8", errors="replace").strip() or "gh api failed")
    return json.loads(result.stdout)


def pinned_bytes(file, sha, download=True):
    """Blob sha's bytes: the committed file when it already holds them, else downloaded into it."""
    if file.is_file():
        data = file.read_bytes()
        if blob_sha(data) == sha:
            return data
    if not download:
        raise LookupError(f"{file.name} is not blob {sha}")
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
    names = [name for name in at_a1 if name.startswith(version + "_")]
    if len(names) != 1:
        return {"version": version, "status": "pending", "reason": f"{len(names)} files named {version}_* at A1"}, None
    path = MIGRATIONS_DIR + "/" + names[0]
    try:
        data = pinned_bytes(directory / "migrations" / names[0], at_a1[names[0]])
    except LookupError as error:
        return {"version": version, "path": path, "status": "pending", "reason": "fetch failed: " + str(error)}, None
    return {"version": version, "path": path, "status": "verified", **hashes(data), **ddl(data)}, semantics(data)


def fetch_fact(fact_id, at_a1, root):
    path = FACTS[fact_id][0]
    directory, _, name = path.rpartition("/")
    if name not in at_a1[directory]:
        return pending_fact(fact_id, "A1 has no " + path)
    try:
        data = pinned_bytes(root / source_path(path), at_a1[directory][name], download=path not in SOURCE_COPIES)
    except LookupError as error:
        return pending_fact(fact_id, "fetch failed: " + str(error))
    return read_fact(fact_id, path, at_a1[directory][name], data.decode("utf-8"))


def managed(root):
    """The files the committed lock and baseline name under ORACLES: the only files fetch may retire."""
    directory, files = root / ORACLES, set()
    for migration in rows_by_version(document(root / LOCK, "lock", []).get("migrations")).values():
        name = str(migration.get("path")).rpartition("/")[2]
        if migration.get("path") == MIGRATIONS_DIR + "/" + name and re.fullmatch(r"\d{4}_\w+\.py", name):
            files.add(directory / "migrations" / name)
    facts = document(directory / "feature-parity-baseline.json", "feature-parity-baseline", []).get("facts")
    for item in facts if isinstance(facts, list) else []:
        path = FACTS.get(item.get("id") if isinstance(item, dict) else None, (None,))[0]
        if path and path not in SOURCE_COPIES and "blob_sha" in (item.get("source") or {}):
            files.add(root / source_path(path))
    return files


def fetch(root=ROOT):
    """Rewrite the lock and the oracles from A1 and return [], or return the input problems and write nothing.
    Bytes already committed as A1's blobs are kept, not refetched; a managed file this run retires is removed."""
    root = Path(root)
    directory = root / ORACLES
    _, trusted, refused = read_inputs(root)
    if refused:
        return refused
    raw = a1_commit_object()
    same_compare(trusted["input:compare"])
    trees = a1_trees(commit_tree(raw.encode("utf-8")))
    at_a1 = {path: {line.split("\t", 1)[1]: line.split("\t", 1)[0].split()[2] for line in lines}
             for path, lines in trees.items()}
    previous = managed(root)
    fetched = [fetch_migration(version, at_a1[MIGRATIONS_DIR], directory) for version in VERSIONS]
    facts = [fetch_fact(fact_id, at_a1, root) for fact_id in FACTS]
    taskbook = rows_by_version(trusted["input:migration-map"])
    existing = directory / "migration-semantic-map.json"
    authored = rows_by_version(document(existing, "semantic-map", []).get("migrations"))
    rows = [semantic_row(migration, taskbook[migration["version"]], authored.get(migration["version"], {}), derived)
            for migration, derived in fetched]
    keep = {directory / "migrations" / m["path"].rpartition("/")[2] for m, _ in fetched if m["status"] == "verified"}
    keep |= {root / source_path(f["source"]["path"]) for f in facts if "blob_sha" in f["source"]}
    for retired in previous - keep:
        if retired.is_file():
            retired.unlink()
    write_json(root / LOCK, {"format": 2, "repository": REPOSITORY, "a0": A0, "a1": A1, "a1_commit": raw,
                             "trees": trees, "migrations": [migration for migration, _ in fetched]})
    write_json(directory / "feature-parity-baseline.json",
               {"format": 1, "repository": REPOSITORY, "commit": A1, "facts": facts})
    write_json(existing, semantic_map(rows))
    return []


def main():
    if sys.argv[1:] in (["fetch"], ["check"]):
        problems = fetch() if sys.argv[1] == "fetch" else check()["problems"]
        print(json.dumps(problems, indent=2, ensure_ascii=False))
        return 1 if problems else 0
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
