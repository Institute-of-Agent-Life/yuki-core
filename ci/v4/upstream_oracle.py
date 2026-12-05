"""Upstream 0171 behavior oracle pinned at A1 for the v4.1 delta cards (CORE-062).

fetch() reads only what it needs from GitHub through `gh api`: the A1 commit object, the trees on each
pinned path, and the blobs the checkout does not already hold. It rewrites
baseline/v4/upstream-0171.lock.json and baseline/v4/delta-oracles/.

check() needs no network. It recomputes every fact from committed bytes and binds those bytes to values
pinned outside the data it checks: A1 itself, through the commit object and each tree down to the
file, and the taskbook's own SHA256SUMS for the taskbook inputs. Each entry is judged on its own: a
pending entry keeps its reason, and one bad entry never hides or crashes the rest.

Upstream Alembic revisions and the Rust schema reader are separate sequences; the semantic map joins
them by meaning, never by number.

python ci/v4/upstream_oracle.py fetch    # rewrite the lock and oracles from A1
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
AUTHORED = ("data_owner", "rebuildable", "downgrade_loses")
REBUILDABLE_MEANS = ("objects the migration creates, drops or rewrites that upstream marks as derived (an index, "
                     "a trigger, a derived view, a projection or a backfilled column): dropping and rebuilding them "
                     "loses no original fact")
NUMBERING = ("upstream Alembic revisions and the Rust schema reader (63) are separate sequences; rows join them by "
             "semantics, never by number")

TRUNCATED = {
    "compare": (f"GitHub's compare API lists at most {COMPARE_FILE_CAP} changed files, so this summary is not "
                "the changed tree; CORE-063 to CORE-073 read their own domain diffs"),
    "commits": "the compare lists fewer commits than it counts",
    "tree": "the listing does not hash to the tree A1 names, so it may be incomplete",
}

# What one recorded exchange of each model protocol holds: (request path ending, request body key, response body key).
EXCHANGES = {
    "chat_completions": (r"/chat/completions$", "messages", "choices"),
    "responses": (r"/responses$", "input", "output"),
    "anthropic_messages": (r"/messages$", "messages", "content"),
    "gemini": (r":(?:streamG|g)enerateContent$", "contents", "candidates"),
}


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


def commit_tree(raw):
    return re.match(rb"tree ([0-9a-f]{40})\n", raw).group(1).decode()


def join(path, name):
    return path + "/" + name if path else name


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
    path, request_key, response_key = EXCHANGES[protocol]
    try:
        exchange = json.loads(data.decode("utf-8"))
    except ValueError as error:
        return "does not parse as JSON: " + str(error)
    if not isinstance(exchange, dict) or exchange.get("protocol") != protocol:
        return "is not a " + protocol + " exchange"
    request, response = exchange.get("request"), exchange.get("response")
    if not (isinstance(request, dict) and isinstance(request.get("path"), str)
            and re.search(path, request["path"].split("?")[0])
            and isinstance(request.get("body"), dict) and request_key in request["body"]):
        return f"has no {protocol} request: a path matching {path} and a body with {request_key}"
    if not (isinstance(response, dict) and isinstance(response.get("status"), int)
            and isinstance(response.get("body"), dict) and response_key in response["body"]):
        return f"has no {protocol} response: a status and a body with {response_key}"
    return None


def problem(entry, rule, detail):
    return {"entry": entry, "rule": rule, "detail": detail}


def judged(entry, judge, *args):
    """One entry's problems; committed data too malformed to read becomes that entry's problem, not a crash."""
    try:
        return judge(*args)
    except Exception as error:
        return [problem(entry, "malformed", f"{type(error).__name__}: {error}")]


def taskbook_inputs(root):
    """Index entries for the taskbook files check() reads, each pinned by the taskbook's own SHA256SUMS."""
    pinned = {}
    for line in (root / TASKBOOK_SUMS).read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        pinned[TASKBOOK + "/" + name] = digest
    entries, found = [], []
    for entry_id, relative in INPUTS.items():
        path = root / relative
        actual = sha256(path.read_bytes()) if path.is_file() else None
        entry = {"id": entry_id, "kind": "input", "path": relative, "sha256": actual, "pinned_by": TASKBOOK_SUMS}
        if actual is not None and actual == pinned.get(relative):
            entry["status"] = "verified"
        else:
            reason = f"{relative} does not hash to the sha256 {TASKBOOK_SUMS} pins"
            entry.update(status="pending", reason=reason)
            found.append(problem(entry_id, "sha256", reason))
        entries.append(entry)
    return entries, found


def a1_listings(lock):
    """{directory: {name: sha}} for each tree on the pinned paths that A1 names, from the commit object down."""
    raw = lock["a1_commit"].encode("utf-8")
    if git_sha(b"commit", raw) != A1:
        return {}, [problem("a1", "commit", "the committed commit object does not hash to A1")]
    found = [] if sorted(lock["trees"]) == TREE_PATHS else [
        problem("lock", "trees", "the lock holds the trees on the pinned paths, no more and no fewer")]
    named, listings = {"": commit_tree(raw)}, {}
    for path in TREE_PATHS:
        entry = "tree:" + (path or ".")
        if path not in named:
            if path.rpartition("/")[0] in listings:
                found.append(problem(entry, "missing", "A1 has no directory " + path))
            continue
        lines = lock["trees"].get(path)
        if lines is None:
            continue
        if tree_sha(lines) != named[path]:
            found.append(problem(entry, "tree", f"the listing does not hash to {named[path]}, the tree A1 names"))
            continue
        listings[path] = {}
        for line in lines:
            meta, name = line.split("\t", 1)
            _, kind, sha = meta.split()
            if kind == "tree":
                named[join(path, name)] = sha
            listings[path][name] = sha
    return listings, found


def verified_migration(entry, version, previous, migration, listings, directory):
    """Problems of a migration the lock signs and, when its bytes are A1's, what its upgrade and downgrade do."""
    path = migration["path"]
    name = path.rpartition("/")[2]
    found = []
    if path != MIGRATIONS_DIR + "/" + name or not name.startswith(version + "_"):
        found.append(problem(entry, "path", path + " is not a " + version + " file in " + MIGRATIONS_DIR))
    bound = MIGRATIONS_DIR in listings
    if bound and listings[MIGRATIONS_DIR].get(name) != migration["blob_sha"]:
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
    if found or not bound:
        return found, None
    try:
        return [], semantics(data)
    except Exception as error:
        return [problem(entry, "semantics", f"{type(error).__name__}: {error}")], None


def semantic_row(migration, taskbook_row, authored, derived):
    """One map row: the lock's status, the taskbook's text, the authored judgment and what the bytes do."""
    row = {"version": migration["version"], "file": taskbook_row["filename"], "status": migration["status"],
           "semantics": taskbook_row["semantics"], "cards": taskbook_row["cards"],
           "failure_acceptance": taskbook_row["failure_acceptance"], "taskbook_rollback": taskbook_row["rollback"],
           **{key: authored.get(key) for key in AUTHORED}}
    if migration["status"] == "verified":
        row.update(blob_sha=migration["blob_sha"], upstream_summary=migration["summary"],
                   ddl_lines={d["name"]: d["lines"] for d in migration["definitions"]
                              if d["name"] in ("upgrade", "downgrade")},
                   upgrade=derived["upgrade"], downgrade=derived["downgrade"])
    else:
        row["reason"] = migration["reason"]
    return row


def semantic_map(rows):
    return {"format": 2, "repository": REPOSITORY, "a1": A1, "numbering": NUMBERING,
            "rebuildable_means": REBUILDABLE_MEANS, "migrations": rows}


def map_row_problems(entry, migration, mapped, taskbook_row, derived):
    """A map row matches its lock row, taskbook row and bytes; its authored judgment holds against the DDL."""
    expected = semantic_row(migration, taskbook_row, mapped, derived)
    differ = sorted(key for key in expected.keys() | mapped.keys() if expected.get(key) != mapped.get(key))
    found = [problem(entry, "semantic_map", "the row differs from the lock, the taskbook and the bytes in "
                     + ", ".join(differ))] if differ else []
    if mapped.get("data_owner") not in taskbook_row["cards"]:
        found.append(problem(entry, "owner", "the data owner is not one of the migration's cards"))
    if derived is None:
        return found
    if taskbook_row["filename"] != migration["path"].rpartition("/")[2]:
        found.append(problem(entry, "file_name", "the taskbook names a different file than A1"))
    rebuildable, loses = mapped.get("rebuildable") or [], mapped.get("downgrade_loses") or ""
    upgrade = derived["upgrade"]
    changed = {item.split(" ", 1)[1] for item in upgrade["creates"] + upgrade["drops"]} | set(upgrade["writes"])
    absent = [name for name in rebuildable if name not in changed]
    if absent:
        found.append(problem(entry, "rebuildable", "upgrade neither creates, drops nor rewrites " + ", ".join(absent)))
    silent = []
    for direction in ("upgrade", "downgrade"):
        for item in derived[direction]["drops"]:
            kind, name = item.split(" ", 1)
            if kind in ("table", "column") and name not in rebuildable and name.rpartition(".")[2] not in loses:
                silent.append(f"{direction} drops {item}")
    if silent or not loses:
        found.append(problem(entry, "loss", "downgrade_loses does not name what is lost: "
                             + ("; ".join(silent) or "it is empty")))
    return found


def judge_migration(version, previous, migration, mapped, taskbook_row, listings, directory):
    entry = "migration:" + version
    derived = None
    if migration["status"] == "verified":
        found, derived = verified_migration(entry, version, previous, migration, listings, directory)
        if derived is None:
            return found
    elif migration["status"] == "pending":
        found = [] if migration.get("reason") else [problem(entry, "reason", "a pending migration names why")]
        if list((directory / "migrations").glob(version + "_*")):
            found.append(problem(entry, "file", "a pending migration has committed bytes"))
    else:
        return [problem(entry, "status", "status is verified or pending")]
    if taskbook_row is None:
        return found
    if mapped is None:
        return found + [problem(entry, "semantic_map", "the map has no row for " + version)]
    return found + map_row_problems(entry, migration, mapped, taskbook_row, derived)


def judge_migrations(lock, committed_map, taskbook, listings, directory):
    found = []
    if [m.get("version") for m in lock["migrations"]] != VERSIONS:
        found.append(problem("lock", "versions", "the lock lists 0157 through 0171 once each, in order"))
    if [m.get("version") for m in committed_map["migrations"]] != VERSIONS:
        found.append(problem("semantic-map", "versions", "the map lists 0157 through 0171 once each, in order"))
    header = {k: v for k, v in semantic_map(None).items() if k != "migrations"}
    if {k: v for k, v in committed_map.items() if k != "migrations"} != header:
        found.append(problem("semantic-map", "header", "the map header differs from the oracle's"))
    later = sorted(n for n in listings.get(MIGRATIONS_DIR, {}) if n[:4].isdigit() and n[:4] > VERSIONS[-1])
    if later:
        found.append(problem("lock", "head", "migrations after 0171 at A1: " + ", ".join(later)))
    locked = {m.get("version"): m for m in lock["migrations"]}
    mapped = {m.get("version"): m for m in committed_map["migrations"]}
    previous = f"{int(VERSIONS[0]) - 1:04d}"
    for version in VERSIONS:
        if version in locked:
            found += judged("migration:" + version, judge_migration, version, previous, locked[version],
                            mapped.get(version), taskbook and taskbook.get(version), listings, directory)
        previous = version
    return found


def source_fact(fact_id, listings, root):
    """(the fact as its committed source bytes read it, or None without bytes; problems binding them to A1)."""
    path = FACTS[fact_id][0]
    file = root / source_path(path)
    if not file.is_file():
        return None, []
    data = file.read_bytes()
    sha = blob_sha(data)
    directory, _, name = path.rpartition("/")
    if directory in listings and listings[directory].get(name) != sha:
        return None, [problem(fact_id, "source", source_path(path) + " is not the blob A1 names at " + path)]
    return read_fact(fact_id, path, sha, data.decode("utf-8")), []


def judge_fact(item, listings, root):
    fact_id = item["id"]
    expected, found = source_fact(fact_id, listings, root)
    if found:
        return found
    if expected is None:
        if item.get("status") == "pending" and item.get("reason") and "value" not in item:
            return []
        return [problem(fact_id, "source", "without committed source bytes a fact stays pending with its reason")]
    differ = sorted(key for key in item.keys() | expected.keys() if item.get(key) != expected.get(key))
    return [problem(fact_id, "fact", "differs from what the pinned bytes read in " + ", ".join(differ))] if differ else []


def judge_facts(baseline, listings, root):
    """Each capability appears once, carries no retired value, and is what its pinned source bytes read."""
    facts = baseline["facts"]
    ids = [item.get("id") for item in facts]
    found = [problem(fact_id, "missing", "the baseline has no " + fact_id) for fact_id in FACTS if fact_id not in ids]
    found += [problem(str(fact_id), "duplicate", "one fact per id")
              for fact_id in sorted({i for i in ids if ids.count(i) > 1}, key=str)]
    found += [problem(str(fact_id), "unknown", "no reader can verify this fact") for fact_id in ids if fact_id not in FACTS]
    for item in facts:
        fact_id, value = item.get("id"), item.get("value")
        found += [problem(fact_id, "retired", RETIRED[(fact_id, v)])
                  for v in (value if isinstance(value, list) else [value])
                  if isinstance(v, (str, int)) and (fact_id, v) in RETIRED]
        if fact_id in FACTS and ids.count(fact_id) == 1:
            found += judged(fact_id, judge_fact, item, listings, root)
    return found


def recording_entries(protocols, directory):
    """One entry per model protocol: pending while no recording exists, verified only for a real exchange."""
    entries, found = [], []
    for protocol in protocols:
        entry = {"id": "provider_recording:" + protocol, "kind": "provider_recording", "owner": "CORE-066"}
        relative = RECORDINGS + "/" + protocol + ".json"
        if not (directory / relative).is_file():
            entry.update(status="pending", reason="no recorded " + protocol + " provider exchange is committed; "
                         "CORE-066 records provider oracles in its domain")
        else:
            data = (directory / relative).read_bytes()
            why = exchange_problem(protocol, data)
            entry.update(file=relative, sha256=sha256(data))
            if why is None:
                entry["status"] = "verified"
            else:
                entry.update(status="pending", reason="the committed recording " + why)
                found.append(problem(entry["id"], "recording", "the committed recording " + why))
        entries.append(entry)
    return entries, found


def coverage_entry(entry_id, source, complete, reason):
    entry = {"id": entry_id, "kind": "coverage", "status": "verified" if complete else "pending", "source": source}
    return entry if complete else {**entry, "reason": reason}


def coverage_entries(compare, listings, lock):
    """Whether each upstream listing is the whole thing: compare commits, compare files, the migrations tree."""
    if compare is None:
        entries = [coverage_entry(entry_id, {"kind": kind}, False, "input:compare is not the taskbook's pinned compare")
                   for entry_id, kind in (("coverage:compare-commits", "commits"), ("coverage:compare-files", "compare"))]
    else:
        span = {"base": compare["base_commit"], "head": compare["head_commit"]}
        commits = {"kind": "commits", **span, "listed": len(compare["commits"]), "total": compare["total_commits"]}
        files = {"kind": "compare", **span, "listed": len(compare["files_changed_summary"]),
                 "count": compare["files_changed_count"], "cap": COMPARE_FILE_CAP}
        entries = [coverage_entry("coverage:compare-commits", commits, commits["listed"] == commits["total"],
                                  TRUNCATED["commits"]),
                   coverage_entry("coverage:compare-files", files,
                                  files["listed"] == files["count"] and files["listed"] < COMPARE_FILE_CAP,
                                  TRUNCATED["compare"])]
    tree = {"kind": "tree", "commit": A1, "path": MIGRATIONS_DIR}
    if MIGRATIONS_DIR in listings:
        tree.update(sha=tree_sha(lock["trees"][MIGRATIONS_DIR]), listed=len(listings[MIGRATIONS_DIR]))
    return entries + [coverage_entry("coverage:migrations-tree", tree, MIGRATIONS_DIR in listings, TRUNCATED["tree"])]


def build_index(inputs, lock, baseline, recordings, coverage):
    entries = list(inputs)
    for migration in lock["migrations"]:
        entry = {"id": "migration:" + str(migration.get("version")), "kind": "migration",
                 "status": migration.get("status")}
        if "path" in migration:
            entry.update(path=migration["path"], file="migrations/" + migration["path"].rpartition("/")[2])
        entry.update({key: migration[key] for key in ("blob_sha", "bytes", "sha256", "reason") if key in migration})
        entries.append(entry)
    entries += [{"kind": "capability", **item} for item in baseline["facts"]]
    entries += recordings + coverage
    summary = {}
    for entry in entries:
        counts = summary.setdefault(entry["kind"], {"verified": 0, "pending": 0})
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    return {"format": 2, "repository": REPOSITORY, "a0": A0, "a1": A1, "summary": summary, "entries": entries}


def coverage_report(lock, baseline, index, listings):
    reads = [{"path": None, "object": A1, "scope": "commit object"}]
    reads += [{"path": path or ".", "object": tree_sha(lock["trees"][path]), "scope": "tree listing"}
              for path in listings]
    reads += [{"path": m.get("path"), "object": m.get("blob_sha"), "scope": "full file"}
              for m in lock["migrations"] if m.get("status") == "verified"]
    reads += [{"path": f["source"].get("path"), "object": f["source"]["blob_sha"], "scope": "full file"}
              for f in baseline["facts"] if "blob_sha" in f.get("source", {})]
    return {"format": 2, "inputs": [e for e in index["entries"] if e["kind"] == "input"],
            "entries": [e for e in index["entries"] if e["kind"] == "coverage"], "upstream_reads": reads}


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def check(root=ROOT):
    """Every problem in the committed oracle, each at its own entry, judged offline from pinned bytes."""
    root = Path(root)
    directory = root / ORACLES
    lock = read_json(root / LOCK)
    baseline = read_json(directory / "feature-parity-baseline.json")
    committed_map = read_json(directory / "migration-semantic-map.json")
    inputs, problems = taskbook_inputs(root)
    verified = {e["id"]: root / e["path"] for e in inputs if e["status"] == "verified"}
    if (lock["repository"], lock["a0"], lock["a1"]) != (REPOSITORY, A0, A1):
        problems.append(problem("lock", "pin", "the lock is not pinned to A0 and A1 of " + REPOSITORY))
    if (baseline["repository"], baseline["commit"]) != (REPOSITORY, A1):
        problems.append(problem("feature-parity-baseline", "pin", "facts are not read at A1 of " + REPOSITORY))
    try:
        listings, found = a1_listings(lock)
    except Exception as error:
        listings, found = {}, [problem("lock", "malformed", f"{type(error).__name__}: {error}")]
    problems += found
    taskbook = ({row["version"]: row for row in read_json(verified["input:migration-map"])}
                if "input:migration-map" in verified else None)
    problems += judge_migrations(lock, committed_map, taskbook, listings, directory)
    problems += judge_facts(baseline, listings, root)
    try:
        protocols = (source_fact("model_protocols", listings, root)[0] or {}).get("value") or []
    except UnicodeDecodeError:
        protocols = []
    recordings, found = recording_entries(protocols, directory)
    problems += found
    compare = read_json(verified["input:compare"]) if "input:compare" in verified else None
    index = build_index(inputs, lock, baseline, recordings, coverage_entries(compare, listings, lock))
    return {"lock": lock, "baseline": baseline, "semantic_map": committed_map, "index": index,
            "coverage": coverage_report(lock, baseline, index, listings), "problems": problems}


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


def same_compare(root):
    """Stop unless GitHub's compare A0...A1 lists exactly the taskbook's commits and files."""
    live = gh(f"repos/{REPOSITORY}/compare/{A0}...{A1}")
    taskbook = read_json(root / COMPARE)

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
        if tree["truncated"] or tree_sha(trees[path]) != shas[path]:
            raise SystemExit("the listing of " + (path or ".") + " is not its whole tree")
        shas.update({join(path, e["path"]): e["sha"] for e in tree["tree"] if e["type"] == "tree"})
    return trees


def fetch_migration(version, listing, directory):
    names = [name for name in listing if name.startswith(version + "_")]
    if len(names) != 1:
        return {"version": version, "status": "pending", "reason": f"{len(names)} files named {version}_* at A1"}
    path = MIGRATIONS_DIR + "/" + names[0]
    try:
        data = pinned_bytes(directory / "migrations" / names[0], listing[names[0]])
    except LookupError as error:
        return {"version": version, "path": path, "status": "pending", "reason": "fetch failed: " + str(error)}
    return {"version": version, "path": path, "status": "verified", **hashes(data), **ddl(data)}


def fetch_fact(fact_id, at_a1, root):
    path, claim, _ = FACTS[fact_id]
    directory, _, name = path.rpartition("/")
    pending = {"id": fact_id, **({} if claim is None else {"claim": claim}), "status": "pending", "source": {"path": path}}
    if name not in at_a1[directory]:
        return {**pending, "reason": "A1 has no " + path}
    try:
        data = pinned_bytes(root / source_path(path), at_a1[directory][name], download=path not in SOURCE_COPIES)
    except LookupError as error:
        return {**pending, "reason": "fetch failed: " + str(error)}
    return read_fact(fact_id, path, at_a1[directory][name], data.decode("utf-8"))


def fetch(root=ROOT):
    """Rewrite the lock and the oracles from A1. Bytes already committed as A1's blobs are kept, not refetched."""
    root = Path(root)
    directory = root / ORACLES
    raw = a1_commit_object()
    same_compare(root)
    trees = a1_trees(commit_tree(raw.encode("utf-8")))
    at_a1 = {path: {line.split("\t", 1)[1]: line.split("\t", 1)[0].split()[2] for line in lines}
             for path, lines in trees.items()}
    migrations = [fetch_migration(version, at_a1[MIGRATIONS_DIR], directory) for version in VERSIONS]
    facts = [fetch_fact(fact_id, at_a1, root) for fact_id in FACTS]
    taskbook = {row["version"]: row for row in read_json(root / MIGRATION_MAP)}
    existing = directory / "migration-semantic-map.json"
    authored = {row["version"]: row for row in read_json(existing)["migrations"]} if existing.is_file() else {}
    rows = []
    for migration in migrations:
        file = directory / "migrations" / migration.get("path", "").rpartition("/")[2]
        derived = semantics(file.read_bytes()) if migration["status"] == "verified" else None
        rows.append(semantic_row(migration, taskbook[migration["version"]], authored.get(migration["version"], {}),
                                 derived))
    keep = {directory / "migrations" / m["path"].rpartition("/")[2] for m in migrations if m["status"] == "verified"}
    keep |= {root / source_path(f["source"]["path"]) for f in facts if "blob_sha" in f["source"]}
    for stale in [*(directory / "migrations").glob("*"), *(directory / "sources").rglob("*")]:
        if stale.is_file() and stale not in keep:
            stale.unlink()
    write_json(root / LOCK, {"format": 2, "repository": REPOSITORY, "a0": A0, "a1": A1, "a1_commit": raw,
                             "trees": trees, "migrations": migrations})
    write_json(directory / "feature-parity-baseline.json",
               {"format": 1, "repository": REPOSITORY, "commit": A1, "facts": facts})
    write_json(existing, semantic_map(rows))


def main():
    if sys.argv[1:] == ["fetch"]:
        fetch()
        return 0
    if sys.argv[1:] == ["check"]:
        problems = check()["problems"]
        print(json.dumps(problems, indent=2, ensure_ascii=False))
        return 1 if problems else 0
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
