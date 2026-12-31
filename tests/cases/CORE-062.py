"""Upstream 0171 oracle: every pinned fact recomputes offline from bytes bound to A1, retired
behavior cannot re-enter the current oracle, and each entry is judged on its own, so a legitimate
pending entry never stops the rest of the card.

The checkout is asserted entry by entry, as its statuses allow. The counterexamples are planted in
copies of a frozen oracle known to be complete, so they run whatever the checkout holds."""

import base64
import builtins
import copy
import hashlib
import importlib.util
import itertools
import json
import pathlib
import os
import subprocess
import re
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TASKBOOK = "docs/taskbook/v4.1"
# A frozen copy of baseline/v4 as fetch() writes it with every migration verified.
FIXTURE = "tests/fixtures/CORE-062"
# Everything the case reads: the oracle check() and fetch() judge, the taskbook, and the frozen copy.
CHECKOUT = ("baseline/v4", TASKBOOK, FIXTURE)
CORE_059 = "baseline/v4/source-lock.json"
MIGRATIONS = "baseline/v4/delta-oracles/migrations/"
SOURCES = "baseline/v4/delta-oracles/sources/"
BASELINE = "baseline/v4/delta-oracles/feature-parity-baseline.json"
SEMANTIC_MAP = "baseline/v4/delta-oracles/migration-semantic-map.json"
RECORDINGS = "baseline/v4/delta-oracles/provider-recordings/"
WIRE = ("connector_wire_revision", "bot_connector_protocol")
# Index entry kinds that stand for upstream objects the oracle signs.
UPSTREAM = ("commit", "tree", "migration", "capability")
SERIAL = itertools.count()


def load(root):
    spec = importlib.util.spec_from_file_location("upstream_oracle", root / "ci/v4/upstream_oracle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(root, relative):
    return json.loads((root / relative).read_text(encoding="utf-8"))


def write(root, relative, value):
    (root / relative).write_bytes((json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def edit(root, relative, change):
    value = read(root, relative)
    change(value)
    write(root, relative, value)


def entry(index, entry_id):
    return next(e for e in index["entries"] if e["id"] == entry_id)


def fact(baseline, fact_id):
    return next(f for f in baseline["facts"] if f["id"] == fact_id)


def row(semantic, version):
    return next(m for m in semantic["migrations"] if m["version"] == version)


def blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def outcome(oracle, root):
    """Every (entry, rule) check() reports; a crash is an outcome too, never an abort."""
    try:
        return {(p["entry"], p["rule"]) for p in oracle.check(root)["problems"]}
    except Exception as error:
        return {("check", type(error).__name__)}


def verdicts(oracle, root):
    """({entry id: judged status}, the check() result), or ({}, None) when check() crashes."""
    try:
        result = oracle.check(root)
    except Exception:
        return {}, None
    return {e["id"]: e["status"] for e in result["index"]["entries"]}, result


def fetched(oracle, root, fail=()):
    """(entry, rule) of each problem fetch() refuses on, against a GitHub answering from this checkout."""
    oracle.gh = GitHub(oracle, root, fail=fail)
    try:
        refused = oracle.fetch(root)
    except Exception as error:
        return [("fetch", type(error).__name__)]
    return sorted((p["entry"], p["rule"]) for p in refused or [])


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / "baseline/v4").rglob("*") if p.is_file()}


def signed(result):
    """Ids of the upstream objects a check() result signs."""
    return sorted(e["id"] for e in result["index"]["entries"] if e["kind"] in UPSTREAM and e["status"] == "verified")


def resign(root, relative):
    """Rewrite one taskbook file's line in SHA256SUMS to its current bytes, as a forger would."""
    sums = root / TASKBOOK / "SHA256SUMS.txt"
    name = re.escape(relative[len(TASKBOOK) + 1:].encode())
    digest = hashlib.sha256((root / relative).read_bytes()).hexdigest().encode()
    sums.write_bytes(re.sub(rb"^[0-9a-f]{64}(?=  " + name + rb"\r?$)", digest, sums.read_bytes(), flags=re.M))


class Schema:
    """sqlalchemy as a pinned migration builds its schema: each construct is (its kind, its arguments)."""

    def __getattr__(self, kind):
        return lambda *args, **_: (kind, args)


class SQLite:
    """alembic's op on an SQLite database: tables keep their columns and CHECKs; indexes are left out."""

    def __init__(self, db):
        self.db = db

    def execute(self, sql):
        self.db.execute(sql)

    def create_table(self, name, *items):
        parts = [args[0] for kind, args in items if kind == "Column"]
        parts += [f"CHECK ({args[0]})" for kind, args in items if kind == "CheckConstraint"]
        self.db.execute(f"CREATE TABLE {name} ({', '.join(parts)})")

    def drop_table(self, name):
        self.db.execute(f"DROP TABLE {name}")

    def rename_table(self, old, new):
        self.db.execute(f"ALTER TABLE {old} RENAME TO {new}")

    def add_column(self, table, column):
        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column[1][0]}")

    def drop_column(self, table, name):
        self.db.execute(f"ALTER TABLE {table} DROP COLUMN {name}")

    def create_index(self, *_, **__):
        pass

    def drop_index(self, *_, **__):
        pass


def migrate(db, data, function):
    """Run one function of a pinned migration's bytes against db."""
    modules = {"alembic": SimpleNamespace(op=SQLite(db)), "sqlalchemy": Schema()}
    namespace = {"__builtins__": {**vars(builtins), "__import__": lambda name, *_: modules[name]},
                 "__name__": "upstream_migration"}
    exec(compile(data, "upstream migration", "exec"), namespace)
    namespace[function]()


# Owner-written rows each memory migration is run against on SQLite: a step is a migration function to run,
# a stub table to create, or a row to write with the name its loss goes by in the map (None: it must survive).
OWNER_ROWS = {
    "0162": [("0162", "upgrade"),
             ("memory_resident_sets", {"owner_kind": "self", "source": "owner", "created_at": 0, "updated_at": 0},
              "memory_resident_sets"),
             ("0162", "downgrade")],
    "0164": [("0162", "upgrade"),
             ("memory_resident_sets", {"owner_kind": "person", "owner_person_id": "p", "source": "owner",
                                       "created_at": 0, "updated_at": 0}, "memory_resident_sets"),
             ("memory_resident_sets", {"owner_kind": "self", "source": "owner", "created_at": 0, "updated_at": 0},
              None),
             ("0164", "upgrade"),
             ("memory_profiles", {"id": 1, "person_id": "p", "audience": "private", "locked": 1,
                                  "created_at": 0, "updated_at": 0}, "memory_profiles"),
             ("memory_profile_versions", {"profile_id": 1, "version": 1, "entries_json": "[]", "source": "owner",
                                          "reason": "written by the owner", "created_at": 0},
              "memory_profile_versions"),
             ("memory_space_members", {"space_id": "s", "position": 1, "person_id": "p", "source": "owner",
                                       "updated_at": 0}, "memory_space_members"),
             ("0164", "downgrade")],
    "0165": ["CREATE TABLE memory_facts (id INTEGER PRIMARY KEY, supersedes_id, last_injected_at)",
             ("memory_facts", {"id": 1, "last_injected_at": "2026-01-01"}, "memory_facts.last_injected_at"),
             ("0165", "upgrade"),
             ("memory_episode_indexes", {"owner_kind": "private", "owner_person_id": "p", "locked": 1,
                                         "created_at": 0, "updated_at": 0}, "memory_episode_indexes"),
             ("0165", "downgrade")],
}


def owner_rows_lost(root, lock, version):
    """Names of the rows OWNER_ROWS writes that are gone once the pinned bytes of the version ran on SQLite."""
    files = {m["version"]: root / MIGRATIONS / Path(m["path"]).name for m in lock["migrations"]}
    db, written = sqlite3.connect(":memory:"), []
    for step in OWNER_ROWS[version]:
        if isinstance(step, str):
            db.execute(step)
        elif len(step) == 2:
            migrate(db, files[step[0]].read_bytes(), step[1])
        else:
            table, values, name = step
            db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                       list(values.values()))
            written.append(step)
    vanished = set()
    for table, values, name in written:
        try:
            kept = db.execute(f"SELECT 1 FROM {table} WHERE " + " AND ".join(f"{c} IS ?" for c in values),
                              list(values.values())).fetchone()
        except sqlite3.OperationalError:
            kept = None
        if kept is None:
            vanished.add(name)
    return vanished


def probe(ctx, nested=False):
    """A checkout holding the taskbook and the frozen complete oracle; nested, it can run the whole case.
    A case works on one probe at a time, so a new one replaces the case's previous one on disk (K16)."""
    last = getattr(ctx, "last_probe", None)
    if last is not None and last.exists():
        shutil.rmtree(last)
    root = ctx.working / f"probe-{next(SERIAL)}"
    shutil.copytree(ctx.root / TASKBOOK, root / TASKBOOK)
    shutil.copytree(ctx.root / FIXTURE / "baseline/v4", root / "baseline/v4")
    if nested:
        shutil.copytree(ctx.root / FIXTURE, root / FIXTURE)
    ctx.last_probe = root
    return root


class GitHub:
    """`gh api` answered from the committed A1 objects. Blobs in `fail` answer like a dropped connection."""

    def __init__(self, oracle, root, fail=()):
        self.oracle, self.fail = oracle, set(fail)
        lock = read(root, oracle.LOCK)
        self.raw = lock["a1_commit"]
        self.tree = re.match(r"tree ([0-9a-f]{40})\n", self.raw).group(1)
        self.trees = {oracle.tree_sha(lines): lines for lines in lock["trees"].values()}
        self.blobs = {blob_sha(p.read_bytes()): p.read_bytes()
                      for base in CHECKOUT for p in (root / base).rglob("*") if p.is_file()}
        self.compare = read(root, oracle.COMPARE)

    def verification(self):
        header, _, message = self.raw.partition("\n\n")
        kept, signature = [], []
        for line in header.split("\n"):
            if line.startswith("gpgsig "):
                signature.append(line[len("gpgsig "):])
            elif line.startswith(" ") and signature:
                signature.append(line[1:])
            else:
                kept.append(line)
        return {"verified": True, "payload": "\n".join(kept) + "\n\n" + message, "signature": "\n".join(signature)}

    def __call__(self, path):
        o, prefix = self.oracle, "repos/" + self.oracle.REPOSITORY + "/"
        if not path.startswith(prefix):
            raise LookupError("not a repository path: " + path)
        path = path[len(prefix):]
        if path == "git/commits/" + o.A1:
            return {"sha": o.A1, "tree": {"sha": self.tree}, "verification": self.verification()}
        if path == f"compare/{o.A0}...{o.A1}":
            c = self.compare
            return {"ahead_by": c["ahead_by"], "base_commit": {"sha": c["base_commit"]},
                    "commits": [{"sha": commit["sha"]} for commit in c["commits"]],
                    "files": c["files_changed_summary"]}
        kind, _, sha = path.rpartition("/")
        if kind == "git/trees" and sha in self.trees:
            entries = []
            for line in self.trees[sha]:
                meta, name = line.split("\t", 1)
                mode, kind_, object_sha = meta.split()
                entries.append({"path": name, "mode": mode, "type": kind_, "sha": object_sha})
            return {"sha": sha, "truncated": False, "tree": entries}
        if kind == "git/blobs" and sha in self.blobs and sha not in self.fail:
            return {"sha": sha, "encoding": "base64", "content": base64.b64encode(self.blobs[sha]).decode()}
        raise LookupError("HTTP 502: " + path)


def per_entry(ctx, label, result, oracle):
    """What holds for any legitimate oracle state, whichever entries are pending."""
    lock, index, semantic = result["lock"], result["index"], result["semantic_map"]
    ctx.equal(label + ": the oracle verifies offline", result["problems"], [])
    ctx.check(label + ": no entry is rejected", all(e["status"] in ("verified", "pending") for e in index["entries"]))
    header = {"format": 4, "repository": oracle.REPOSITORY, "a0": oracle.A0, "a1": oracle.A1}
    ctx.equal(label + ": the index and the coverage record carry their format and the A0...A1 they judge",
              [{key: document.get(key) for key in header} for document in (index, result["coverage"])], [header] * 2)
    status = {e["id"]: e for e in index["entries"]}
    reads = result["coverage"]["upstream_reads"]
    ctx.check(label + ": every coverage read names its entry and carries its status, and its reason when pending",
              all(r.get("id") in status and r.get("status") == status[r["id"]]["status"]
                  and (r["status"] != "pending" or r.get("reason") == status[r["id"]].get("reason"))
                  for r in reads))
    migrations = {m["version"]: m for m in lock["migrations"]}
    entries = {e["id"][len("migration:"):]: e for e in index["entries"] if e["kind"] == "migration"}
    rows = {m["version"]: m for m in semantic["migrations"]}
    ctx.equal(label + ": one index entry and one map row per locked migration",
              (sorted(entries), sorted(rows)), (sorted(migrations), sorted(migrations)))
    ctx.check(label + ": every pending migration names its reason in the index and the map, and in the lock "
              "when its bytes are missing",
              all(rows[v].get("reason") and entries[v].get("reason") == rows[v]["reason"]
                  and (m["status"] == "verified" or m.get("reason") == rows[v]["reason"])
                  for v, m in migrations.items() if rows[v]["status"] == "pending"))
    ctx.check(label + ": the map signs a migration only when the lock does, and the index says what the map says",
              all(entries[v]["status"] == rows[v]["status"] and (rows[v]["status"] != "verified"
                                                                  or m["status"] == "verified")
                  for v, m in migrations.items()))
    ctx.check(label + ": every migration the map signs has its data owner among its cards and its loss",
              all(m["data_owner"] in m["cards"] and m["downgrade_loses"] for m in rows.values()
                  if m["status"] == "verified"))
    ctx.check(label + ": every migration with verified bytes has them hashed and its DDL located",
              all(m["blob_sha"] and m["sha256"] and m["statements"] and rows[v]["blob_sha"] == m["blob_sha"]
                  for v, m in migrations.items() if m["status"] == "verified"))
    read_objects = {r["object"] for r in result["coverage"]["upstream_reads"] if r["scope"] == "full file"}
    ctx.equal(label + ": the coverage record reads exactly the migrations and sources whose bytes verified",
              read_objects, {m["blob_sha"] for m in lock["migrations"] if m["status"] == "verified"}
              | {f["source"]["blob_sha"] for f in result["baseline"]["facts"] if "blob_sha" in f["source"]})
    recordings = [e for e in index["entries"] if e["kind"] == "provider_recording"]
    ctx.check(label + ": a provider recording is pending with a reason or verified with its file",
              all((e["status"] == "pending" and e.get("reason")) or (e["status"] == "verified" and e.get("file"))
                  for e in recordings))


def card_facts(ctx, label, oracle, root, result):
    """The card's named facts, each asserted for its entry when that entry is verified."""
    lock, index, baseline, semantic = result["lock"], result["index"], result["baseline"], result["semantic_map"]
    status = {e["id"]: e["status"] for e in index["entries"]}
    compare = read(root, oracle.COMPARE)
    ctx.equal(label + ": A0 and A1 bound the taskbook compare", (lock["a0"], lock["a1"]),
              (compare["base_commit"], compare["head_commit"]))
    ctx.equal(label + ": lock lists migrations 0157 to 0171", [m["version"] for m in lock["migrations"]],
              [f"{n:04d}" for n in range(157, 172)])
    at_a1 = {line.split("\t", 1)[1]: line.split()[2] for line in lock["trees"][oracle.MIGRATIONS_DIR]}
    observed = read(root, TASKBOOK + "/audit/remote-observations.json")
    pinned = next(o["blob_sha"] for o in observed if o.get("path", "").endswith("0171_event_render_purity.py"))
    ctx.equal(label + ": A1 names the 0171 blob the taskbook read", at_a1.get("0171_event_render_purity.py"), pinned)
    ctx.check(label + ": no migration after 0171 exists at A1",
              max(name for name in at_a1 if name[:4].isdigit()).startswith("0171_"))

    taskbook = {m["version"]: m for m in read(root, oracle.MIGRATION_MAP)}
    ctx.check(label + ": semantic map keeps each migration's owning cards",
              all(m["cards"] == taskbook[m["version"]]["cards"] for m in semantic["migrations"]))
    runs = row(semantic, "0168")
    if runs["status"] == "verified":
        ctx.check(label + ": 0168 rebuildable lists both expanded triggers, not the template",
                  {"trg_autonomy_initiative_runs_presence_id_kind_insert",
                   "trg_autonomy_initiative_runs_presence_id_kind_update"} <= set(runs["rebuildable"])
                  and not any("{" in name for name in runs["rebuildable"]))
        ctx.equal(label + ": 0168 downgrade refuses timers, group-less runs and Person-held initiative receipts",
                  runs["downgrade"]["refuses_when"],
                  ["SELECT 1 FROM autonomy_initiative_runs WHERE owner='timer' OR space_id IS NULL LIMIT 1",
                   "SELECT 1 FROM memory_tool_receipts WHERE initiative_run_id IS NOT NULL"
                   " AND canonical_person_id IS NOT NULL LIMIT 1"])
        ctx.equal(label + ": 0168 downgrade refusal is upstream's RuntimeError", runs["downgrade"]["refusal"],
                  "RuntimeError: groupless SELF runs cannot return to the 0167 shape")
    watchdog = row(semantic, "0160")
    if watchdog["status"] == "verified":
        ctx.check(label + ": 0160 downgrade drops both fact tables and the map loses them",
                  {"table proactive_turns", "table watchdog_issues"} <= set(watchdog["downgrade"]["drops"])
                  and {"proactive_turns", "watchdog_issues"} <= set(watchdog.get("lost", [])))
    kinds = row(semantic, "0161")
    if kinds["status"] == "verified":
        ctx.check(label + ": 0161 loses both request columns and rebuilds neither",
                  {"model_invocations.request_kind", "model_invocations.request_chain_id"} <= set(kinds.get("lost", []))
                  and not set(kinds["rebuildable"]) & set(kinds.get("lost", [])))

    if status["builtin_tools"] == "verified":
        names = entry(index, "builtin_tools")["value"]
        ctx.equal(label + ": current tool surface lists 27 distinct tools", (len(names), len(set(names))), (27, 27))
        ctx.check(label + ": execute_code is not a current tool", "execute_code" not in names)
    for fact_id, value in (("tool_contract_version", 41), ("client_api_revision", 15),
                           ("plugin_api_version", "9.0"), ("connector_version", "0.10.1"),
                           ("own_line_role", "assistant")):
        if status[fact_id] == "verified":
            ctx.equal(label + ": " + fact_id + " is read from upstream bytes", entry(index, fact_id)["value"], value)
    for fact_id in WIRE:
        found = entry(index, fact_id)
        if "value" in found:
            ctx.equal(label + ": " + fact_id + " stays pending: A1 reads 5, the taskbook claims 4",
                      (found["status"], found["claim"], found["value"]), ("pending", 4, 5))
    ctx.equal(label + ": each capability appears once", sorted(f["id"] for f in baseline["facts"]),
              sorted(oracle.FACTS))
    if status["model_protocols"] == "verified":
        recordings = [e for e in index["entries"] if e["kind"] == "provider_recording"]
        ctx.equal(label + ": one provider recording entry per model protocol", sorted(e["id"] for e in recordings),
                  sorted("provider_recording:" + p for p in entry(index, "model_protocols")["value"]))

    for version in OWNER_ROWS:
        needed = {step[0] for step in OWNER_ROWS[version] if isinstance(step, tuple) and len(step) == 2}
        if all(status["migration:" + v] == "verified" for v in needed):
            vanished = owner_rows_lost(root, lock, version)
            ctx.check(f"{label}: {version} on SQLite keeps the rows it must, and lost names each owner row it discards",
                      None not in vanished and vanished <= set(row(semantic, version)["lost"]))

    commits = entry(index, "coverage:compare-commits")
    files = entry(index, "coverage:compare-files")
    ctx.equal(label + ": all 159 compare commits are listed", (commits["status"], commits["source"]["listed"]),
              ("verified", 159))
    ctx.equal(label + ": compare file summary at the 300 cap stays pending",
              (files["status"], files["source"]["listed"]), ("pending", 300))
    ctx.equal(label + ": migration directory listing is complete", status["coverage:migrations-tree"], "verified")


def complete(ctx, oracle):
    """The frozen copy the counterexamples start from is a whole, verified oracle."""
    root = probe(ctx)
    status, result = verdicts(oracle, root)
    ctx.check("fixture: check() judges the frozen oracle", result is not None)
    per_entry(ctx, "fixture", result, oracle)
    ctx.check("fixture: A1, every tree and every migration are verified",
              all(s == "verified" for i, s in status.items() if i == "a1" or i.startswith(("tree:", "migration:"))))
    ctx.equal("fixture: every capability is verified but the wire facts A1 reads as 5",
              sorted(i for i in oracle.FACTS if status.get(i) != "verified"), sorted(WIRE))
    card_facts(ctx, "fixture", oracle, root, result)


def counterexamples(ctx, oracle):
    found = {}
    fixture = {relative: (ctx.root / FIXTURE / relative).read_bytes()
               for relative in (oracle.LOCK, BASELINE, SEMANTIC_MAP)}
    held = {m["version"]: m for m in read(ctx.root / FIXTURE, oracle.LOCK)["migrations"]}

    def planted(name, expected, change):
        root = probe(ctx)
        try:
            change(root)
        except Exception as error:
            found[name] = [("plant", type(error).__name__)]
        else:
            found[name] = sorted(outcome(oracle, root))
        ctx.equal(name, set(map(tuple, found[name])), expected)
        return root

    def generated(root):
        return {relative: (root / relative).read_bytes() for relative in fixture}

    # Round 1, B1: the listing is bound to A1 through every tree up to the commit; re-signing stops at A1.
    def truncated_listing(root, up_to_commit):
        def change(lock):
            trees = lock["trees"]
            trees["migrations/versions"] = trees["migrations/versions"][-15:]
            child = "migrations/versions"
            while up_to_commit and child:
                parent, _, name = child.rpartition("/")
                sha = oracle.tree_sha(trees[child])
                trees[parent] = [re.sub(r"[0-9a-f]{40}(?=\t" + re.escape(name) + "$)", sha, line)
                                 for line in trees[parent]]
                child = parent
            if up_to_commit:
                lock["a1_commit"] = re.sub(r"^tree [0-9a-f]{40}", "tree " + oracle.tree_sha(trees[""]),
                                           lock["a1_commit"])
        edit(root, oracle.LOCK, change)

    planted("r1 B1 truncated listing re-signed up to the commit is rejected", {("a1", "commit")},
            lambda root: truncated_listing(root, True))
    planted("r1 B1 truncated listing is rejected by its parent tree", {("tree:migrations/versions", "tree")},
            lambda root: truncated_listing(root, False))

    # Round 1, B2: capability facts are read again from pinned bytes; each id appears exactly once.
    def wire_four(baseline):
        for fact_id in WIRE:
            item = fact(baseline, fact_id)
            item.update(value=4, status="verified")
            item["source"]["excerpt"] = item["source"]["excerpt"].replace("5", "4")
            item.pop("reason", None)

    def duplicate_tool(baseline):
        item = fact(baseline, "builtin_tools")
        item["value"][item["value"].index("send")] = "wait"
        item["source"]["excerpt"] = item["source"]["excerpt"].replace("`send`", "`wait`")

    planted("r1 B2 wire facts edited to 4 and marked verified are rejected",
            {(f, "fact") for f in WIRE}, lambda root: edit(root, BASELINE, wire_four))
    planted("r1 B2 deleted capability facts are rejected", {(f, "missing") for f in WIRE},
            lambda root: edit(root, BASELINE, lambda b: b.update(facts=[f for f in b["facts"] if f["id"] not in WIRE])))
    planted("r1 B2 a duplicate tool in place of send is rejected", {("builtin_tools", "fact")},
            lambda root: edit(root, BASELINE, duplicate_tool))
    planted("r1 B2 a capability listed twice is rejected at both rows and at the fact",
            {("feature-parity-baseline[2]", "duplicate"), ("feature-parity-baseline[9]", "duplicate"),
             ("client_api_revision", "missing")},
            lambda root: edit(root, BASELINE, lambda b: b["facts"].append(fact(b, "client_api_revision"))))

    # Card fail conditions: retired behavior in the current oracle is red.
    def user_projection(baseline):
        item = fact(baseline, "own_line_role")
        item.update(claim="user", value="user")
        item["source"]["excerpt"] = '            role="user" if row.direction == "outbound" else "user",\n'

    def code_tool(baseline):
        item = fact(baseline, "builtin_tools")
        item.update(claim=28, value=item["value"] + ["execute_code"])
        item["source"]["excerpt"] = item["source"]["excerpt"].replace("内置 27 个", "内置 28 个").replace(
            "。本机编码", "、`execute_code`。本机编码")

    def rev9(baseline):
        item = fact(baseline, "client_api_revision")
        item.update(claim=9, value=9)
        item["source"]["excerpt"] = "CLIENT_API_REVISION = 9\n"

    planted("#749 user projection in the current oracle is rejected",
            {("own_line_role", "retired"), ("own_line_role", "fact")},
            lambda root: edit(root, BASELINE, user_projection))
    planted("Code execute_code in the current oracle is rejected",
            {("builtin_tools", "retired"), ("builtin_tools", "fact")}, lambda root: edit(root, BASELINE, code_tool))
    planted("rev9 DTO revision in the current oracle is rejected",
            {("client_api_revision", "retired"), ("client_api_revision", "fact")},
            lambda root: edit(root, BASELINE, rev9))

    # Round 1, B3: the compare summary is the taskbook's pinned bytes; one row fewer is not a complete tree.
    planted("r1 B3 compare summary with a row removed is rejected", {("input:compare", "sha256")},
            lambda root: edit(root, oracle.COMPARE, lambda c: c["files_changed_summary"].pop()))

    # Round 1, B4: a recording counts only when it parses as an exchange of its protocol.
    def recording(root, name, data):
        (root / RECORDINGS).mkdir(parents=True, exist_ok=True)
        (root / RECORDINGS / name).write_bytes(data)

    gemini = {"protocol": "gemini",
              "request": {"method": "POST", "path": "/v1beta/models/gemini-2.5-flash:generateContent",
                          "body": {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]}},
              "response": {"status": 200, "body": {"candidates": [{"content": {"role": "model",
                                                                               "parts": [{"text": "pong"}]}}]}}}
    chat = {"protocol": "chat_completions",
            "request": {"method": "POST", "path": "/v1/chat/completions",
                        "body": {"model": "gpt", "messages": [{"role": "user", "content": "ping"}]}},
            "response": {"status": 200, "body": {"choices": [{"message": {"role": "assistant", "content": "pong"}}]}}}
    planted("r1 B4 an empty provider recording is rejected", {("provider_recording:gemini", "recording")},
            lambda root: recording(root, "gemini.json", b""))
    planted("r1 B4 another protocol's exchange as the gemini recording is rejected",
            {("provider_recording:gemini", "recording")},
            lambda root: recording(root, "gemini.json", json.dumps(chat).encode()))
    root = planted("r1 B4 a valid gemini recording verifies", set(),
                   lambda root: recording(root, "gemini.json", json.dumps(gemini).encode()))
    ctx.equal("r1 B4 the valid recording is listed as verified",
              verdicts(oracle, root)[0].get("provider_recording:gemini"), "verified")

    # Round 1, B5: the map's object names are compared with the DDL as it expands.
    def template_trigger(semantic):
        runs = row(semantic, "0168")
        runs["rebuildable"] = [n for n in runs.get("rebuildable", []) if "_kind_" not in n] + [
            "trg_autonomy_initiative_runs_presence_id_kind_{event}"]

    def silent_loss(semantic):
        watchdog = row(semantic, "0160")
        watchdog["downgrade_loses"] = watchdog.get("downgrade_loses", "").replace("watchdog_issues", "issue rows")

    planted("r1 B5 the 0168 trigger template instead of its expanded names is rejected",
            {("migration:0168", "rebuildable")}, lambda root: edit(root, SEMANTIC_MAP, template_trigger))
    planted("r1 B5 a downgrade loss that leaves out a dropped table is rejected", {("migration:0160", "loss")},
            lambda root: edit(root, SEMANTIC_MAP, silent_loss))

    # Round 1, B7: a rerun of fetch keeps bytes that already match A1, whatever the network does.
    for name, failing in (("r1 B7 fetch over the committed objects changes nothing", False),
                          ("r1 B7 fetch with every blob download failing changes nothing", True)):
        root = probe(ctx)
        refused = fetched(oracle, root, fail=set(GitHub(oracle, root).blobs) if failing else ())
        found[name] = sorted(outcome(oracle, root))
        ctx.equal(name, (refused, generated(root), found[name]), ([], fixture, []))

    # Round 1, B8: bad bytes are reported at their entry, never crash check, and nothing depending on them is judged.
    def bad_byte(root):
        target = next((root / MIGRATIONS).glob("0171_*.py"))
        data = bytearray(target.read_bytes())
        data[100] = 0xFF
        target.write_bytes(bytes(data))

    planted("r1 B8 a bad byte in 0171 is rejected at its hashes",
            {("migration:0171", "sha256"), ("migration:0171", "blob_sha")}, bad_byte)
    # Round 2, B4: the index, the map and the coverage record follow that judgment.
    root = planted("r1 B8 a missing 0165 file still marked verified is rejected once", {("migration:0165", "file")},
                   lambda root: next((root / MIGRATIONS).glob("0165_*.py")).unlink())
    status, result = verdicts(oracle, root)
    reads = [r["object"] for r in result["coverage"]["upstream_reads"]] if result else None
    ctx.equal("r2 B4 the index, the map and the coverage record never sign the missing 0165",
              (status.get("migration:0165"), result and row(result["semantic_map"], "0165")["status"],
               reads is not None and held["0165"]["blob_sha"] in reads), ("rejected", "rejected", False))
    root = planted("r2 B4 a capability with no status is that entry's problem, not a crash",
                   {("builtin_tools", "fact")}, lambda root: edit(root, BASELINE,
                                                                  lambda b: fact(b, "builtin_tools").pop("status")))
    status, _ = verdicts(oracle, root)
    ctx.equal("r2 B4 the capability with no status is rejected and the others are still judged",
              (status.get("builtin_tools"), status.get("client_api_revision")), ("rejected", "verified"))

    # Round 2, B1: fetch runs semantics on the bytes it verified; a file swapped after that read never reaches it.
    root = probe(ctx)
    target = next((root / MIGRATIONS).glob("0165_*.py"))
    genuine = target.read_bytes()
    swapped = genuine + b'\n\ndef upgrade() -> None:\n    op.execute("DROP TABLE planted_by_swap")\n'
    read_bytes, first = pathlib.Path.read_bytes, []

    def swap_after_first_read(path):
        if path != target:
            return read_bytes(path)
        first.append(path)
        return genuine if len(first) == 1 else swapped

    oracle.gh = GitHub(oracle, root)
    with mock.patch.object(pathlib.Path, "read_bytes", swap_after_first_read):
        try:
            refused = oracle.fetch(root)
            refused = sorted((p["entry"], p["rule"]) for p in refused or [])
        except Exception as error:
            refused = [("fetch", type(error).__name__)]
    ctx.equal("r2 B1 a migration swapped after fetch verified it never reaches its semantics",
              (refused, generated(root)), ([], fixture))

    # Round 2, B2: every required tree is an exact listing; below a missing proof nothing is signed or read.
    def null_root(lock):
        lock["trees"][""] = None

    def retype(lock):
        lines = lock["trees"][oracle.MIGRATIONS_DIR]
        lines[0] = lines[0].replace(" blob ", " tree ")

    def upper_oid(lock):
        lines = lock["trees"][oracle.MIGRATIONS_DIR]
        lines[0] = re.sub(r"[0-9a-f]{40}", lambda m: m[0].upper(), lines[0])

    root = planted("r2 B2 a required tree set to null is rejected", {("tree:.", "listing")},
                   lambda root: edit(root, oracle.LOCK, null_root))
    status, result = verdicts(oracle, root)
    ctx.equal("r2 B2 below the unproven root nothing is verified and no upstream file is read",
              (result and signed(result), result and [r["scope"] for r in result["coverage"]["upstream_reads"]]),
              (["a1"], ["commit object"]))
    planted("r2 B2 a blob listed as a tree is rejected", {("tree:migrations/versions", "listing")},
            lambda root: edit(root, oracle.LOCK, retype))
    planted("r2 B2 an upper-case object id is rejected", {("tree:migrations/versions", "listing")},
            lambda root: edit(root, oracle.LOCK, upper_oid))

    # Round 2, B3: check() and fetch() share one input reader rooted in the CORE-059 pin and the taskbook sums.
    def other_a0(root):
        edit(root, oracle.COMPARE, lambda c: c.update(base_commit="0" * 40))
        resign(root, oracle.COMPARE)

    planted("r2 B3 a changed CORE-059 pin is rejected by check itself", {("input:core-059", "pin")},
            lambda root: edit(root, CORE_059, lambda lock: lock["oracle"].update(current_reference_commit="0" * 40)))
    planted("r2 B3 a re-signed compare that does not start at A0 is rejected", {("input:compare", "pin")}, other_a0)
    root = probe(ctx)
    edit(root, oracle.MIGRATION_MAP, lambda rows: rows[0].update(rollback="probe"))
    before = snapshot(root)
    found["r2 B3 fetch over an altered taskbook input"] = refused = fetched(oracle, root)
    ctx.equal("r2 B3 fetch refuses an altered taskbook input and writes nothing", (refused, snapshot(root) == before),
              ([("input:migration-map", "sha256")], True))

    # Round 2, B6: a recording holds the protocol's method, an integer 2xx status and each field in its shape.
    root = probe(ctx)
    broken = {"a GET request": lambda x: x["request"].update(method="GET"),
              "a bool status": lambda x: x["response"].update(status=True),
              "an error status": lambda x: x["response"].update(status=500),
              "null contents": lambda x: x["request"]["body"].update(contents=None),
              "null candidates": lambda x: x["response"]["body"].update(candidates=None),
              "candidates that are not objects": lambda x: x["response"]["body"].update(candidates=["pong"])}
    for name, change in broken.items():
        exchange = copy.deepcopy(gemini)
        change(exchange)
        recording(root, "gemini.json", json.dumps(exchange).encode())
        label = "r2 B6 a gemini recording with " + name + " is rejected"
        found[label] = sorted(outcome(oracle, root))
        ctx.equal(label, set(map(tuple, found[label])), {("provider_recording:gemini", "recording")})

    # Round 2, B7: rebuildable never contradicts the map's losses or what upstream's own bytes say.
    def rebuildable_too(semantic):
        row(semantic, "0161")["rebuildable"].append("model_invocations.request_kind")

    def moved_to_rebuildable(semantic):
        kinds = row(semantic, "0161")
        kinds["lost"] = [n for n in kinds.get("lost", []) if n != "model_invocations.request_kind"]
        kinds["rebuildable"].append("model_invocations.request_kind")

    planted("r2 B7 a column the map loses, listed as rebuildable too, is rejected",
            {("migration:0161", "rebuildable")}, lambda root: edit(root, SEMANTIC_MAP, rebuildable_too))
    planted("r2 B7 a column upstream says cannot be reconstructed, moved to rebuildable, is rejected",
            {("migration:0161", "rebuildable"), ("migration:0161", "loss")},
            lambda root: edit(root, SEMANTIC_MAP, moved_to_rebuildable))
    root = probe(ctx)
    (root / SEMANTIC_MAP).unlink()
    refused = fetched(oracle, root)
    status, result = verdicts(oracle, root)
    rows = result["semantic_map"]["migrations"] if result else []
    ctx.equal("r2 B7 fetch without the hand-written map keeps the bytes verified and writes every row pending",
              (refused, result and result["problems"], [m["status"] for m in read(root, oracle.LOCK)["migrations"]],
               sorted({m["status"] for m in rows}), [m["version"] for m in rows if m.get("data_owner") is None
                                                     and m["status"] == "verified"]),
              ([], [], ["verified"] * 15, ["pending"], []))
    if result:
        per_entry(ctx, "r2 B7 no hand-written map", result, oracle)

    # Round 2, B8: fetch writes LF whatever the platform's newline, so a Windows rerun reproduces the bytes.
    real_write_text = pathlib.Path.write_text

    def windows(path, data, encoding=None, errors=None, newline=None):
        return real_write_text(path, data, encoding=encoding, errors=errors,
                               newline="\r\n" if newline is None else newline)

    root = probe(ctx)
    with mock.patch.object(pathlib.Path, "write_text", windows):
        refused = fetched(oracle, root)
    ctx.equal("r2 B8 fetch with Windows newlines writes the committed bytes", (refused, generated(root)),
              ([], fixture))

    # Round 2, B9: fetch retires only files the previous lock managed; anything else in those directories stays.
    root = probe(ctx)
    notes = (root / MIGRATIONS / "review-notes.txt", root / SOURCES / "analysis.txt")
    for note in notes:
        note.write_bytes(b"notes")
    corrupted = root / MIGRATIONS / Path(held["0165"]["path"]).name
    corrupted.write_bytes(b"not 0165")
    refused = fetched(oracle, root, fail={held["0165"]["blob_sha"]})
    status, result = verdicts(oracle, root)
    ctx.equal("r2 B9 fetch keeps unmanaged files and retires only the 0165 it could not refetch",
              (refused, [note.is_file() for note in notes], corrupted.is_file(), status.get("migration:0165"),
               result and result["problems"]), ([], [True, True], False, "pending", []))
    found.update(round_three(ctx, oracle, held, planted, recording, gemini, chat))
    return found


def round_three(ctx, oracle, held, planted, recording, gemini, chat):
    found = {}

    # B1: a pending migration's file is the one name A1's tree gives it. A file that only shares its version prefix
    # is neither judged as that migration nor deleted, and a lock path that is not A1's name is rejected.
    root = probe(ctx)
    (root / MIGRATIONS / Path(held["0165"]["path"]).name).unlink()
    first = fetched(oracle, root, fail={held["0165"]["blob_sha"]})
    notes = (root / MIGRATIONS / "0165_review_notes.txt", root / MIGRATIONS / "0999_local_notes.py")
    for note in notes:
        note.write_bytes(b"notes")
    again = fetched(oracle, root, fail={held["0165"]["blob_sha"]})
    found["r3 B1 prefix notes"] = sorted(outcome(oracle, root))
    ctx.equal("r3 B1 a pending 0165 beside files that share its prefix stays legitimate, and fetch keeps them",
              (first, again, found["r3 B1 prefix notes"], [note.is_file() for note in notes]),
              ([], [], [], [True, True]))
    edit(root, oracle.LOCK, lambda lock: next(m for m in lock["migrations"] if m["version"] == "0165").update(
        path=oracle.MIGRATIONS_DIR + "/" + notes[1].name))
    found["r3 B1 lock path"] = sorted(outcome(oracle, root))
    again = fetched(oracle, root, fail={held["0165"]["blob_sha"]})
    ctx.equal("r3 B1 a lock path that is not A1's name is rejected, and fetch never deletes the file it names",
              (found["r3 B1 lock path"], again, notes[1].is_file(), sorted(outcome(oracle, root))),
              ([("migration:0165", "path")], [], True, []))

    # B2: upstream says 0164 does not restore the person selections its upgrade deletes; they are lost.
    def resident_sets_rebuildable(semantic):
        profiles = row(semantic, "0164")
        profiles["lost"] = [n for n in profiles["lost"] if n != "memory_resident_sets"]
        profiles["rebuildable"] = profiles["rebuildable"] + ["memory_resident_sets"]

    planted("r3 B2 the person selections 0164 deletes, listed as rebuildable, are rejected",
            {("migration:0164", "rebuildable"), ("migration:0164", "loss")},
            lambda root: edit(root, SEMANTIC_MAP, resident_sets_rebuildable))

    # B3: a document whose header or format is not the oracle's signs none of its rows.
    root = planted("r3 B3 a semantic map under another commit is rejected", {("semantic-map", "header")},
                   lambda root: edit(root, SEMANTIC_MAP, lambda m: m.update(a1=oracle.A0)))
    status, result = verdicts(oracle, root)
    ctx.equal("r3 B3 no row of the rejected map is signed",
              result and sorted({m["status"] for m in result["semantic_map"]["migrations"]}
                                | {s for i, s in status.items() if i.startswith("migration:")}), ["rejected"])
    root = planted("r3 B3 a baseline in another format is rejected", {("feature-parity-baseline", "header")},
                   lambda root: edit(root, BASELINE, lambda b: b.update(format=99)))
    status, result = verdicts(oracle, root)
    ctx.equal("r3 B3 no capability of the rejected baseline is signed, nor a provider row resting on one",
              result and sorted({f["status"] for f in result["baseline"]["facts"]}
                                | {e["status"] for e in result["index"]["entries"]
                                   if e["kind"] in ("capability", "provider_recording")}), ["rejected"])
    root = planted("r3 B3 a lock in another format is rejected", {("lock", "header")},
                   lambda root: edit(root, oracle.LOCK, lambda lock: lock.update(format=99)))
    status, result = verdicts(oracle, root)
    ctx.equal("r3 B3 nothing the rejected lock pins is signed", result and signed(result), [])

    # B4: each row is its document's row at its position; an ambiguous or unknown row is that row's problem alone.
    def draft_0157(semantic):
        semantic["migrations"].insert(0, dict(row(semantic, "0157"), data_owner="LOCAL-DRAFT"))

    root = planted("r3 B4 a second 0157 map row is rejected with the row it shadows",
                   {("semantic-map[0]", "duplicate"), ("semantic-map[1]", "duplicate"),
                    ("migration:0157", "semantic_map")}, lambda root: edit(root, SEMANTIC_MAP, draft_0157))
    status, result = verdicts(oracle, root)
    ctx.equal("r3 B4 neither 0157 row borrows a verdict, and the other 14 migrations stay verified",
              result and ([(m["data_owner"], m["status"]) for m in result["semantic_map"]["migrations"][:2]],
                          sorted(i for i, s in status.items() if i.startswith("migration:") and s != "verified")),
              ([("LOCAL-DRAFT", "rejected"), ("CORE-072", "rejected")], ["migration:0157"]))
    root = planted("r3 B4 a capability named a1 is rejected at its own row",
                   {("feature-parity-baseline[9]", "unknown")},
                   lambda root: edit(root, BASELINE, lambda b: b["facts"].append({"id": "a1"})))
    status, result = verdicts(oracle, root)
    ctx.equal("r3 B4 the capability named a1 never takes A1's verdict nor gives it its own",
              (status.get("a1"), result and result["index"]["summary"]["migration"],
               result and result["baseline"]["facts"][9]["status"]),
              ("verified", {"verified": 15, "pending": 0, "rejected": 0}, "rejected"))

    # B5: the taskbook inputs are decoded, typed and hold the 15 versions; a bad one never raises and signs nothing.
    def taskbook_map(rows):
        def change(root):
            (root / oracle.MIGRATION_MAP).write_bytes(rows(read(root, oracle.MIGRATION_MAP)))
            resign(root, oracle.MIGRATION_MAP)
        return change

    def bad_sums(root):
        sums = root / oracle.TASKBOOK_SUMS
        sums.write_bytes(b"\xff" + sums.read_bytes()[1:])

    for name, expected, change in (
            ("an empty taskbook migration map, re-signed,", ("input:migration-map", "versions"),
             taskbook_map(lambda rows: b"[]\n")),
            ("a taskbook migration map without 0165, re-signed,", ("input:migration-map", "versions"),
             taskbook_map(lambda rows: json.dumps([r for r in rows if r["version"] != "0165"]).encode())),
            ("a taskbook migration map that is an object, re-signed,", ("input:migration-map", "shape"),
             taskbook_map(lambda rows: b"{}")),
            ("a SHA256SUMS that is not UTF-8", ("input:taskbook-sums", "decode"), bad_sums)):
        root = planted(f"r3 B5 {name} is rejected", {expected}, change)
        status, result = verdicts(oracle, root)
        before = snapshot(root)
        refused = fetched(oracle, root)
        ctx.equal(f"r3 B5 with {name} no migration is signed and fetch refuses without writing",
                  (result and sorted({s for i, s in status.items() if i.startswith("migration:")}), refused,
                   snapshot(root) == before), (["rejected"], [expected], True))

    # B6: the capability sources are the oracle's own frozen copies, never the taskbook's.
    root = probe(ctx)
    for mirror in oracle.SOURCE_COPIES.values():
        (root / mirror).unlink(missing_ok=True)
    status, result = verdicts(oracle, root)
    found["r3 B6 without the taskbook copies"] = without = sorted(outcome(oracle, root))
    ctx.equal("r3 B6 the oracle reads its capability sources from its own copies, not the taskbook's",
              (without, status.get("builtin_tools"), status.get("connector_version")), ([], "verified", "verified"))

    # B7: fetch signs a hand-written judgment only when check would; one check rejects is written pending.
    root = probe(ctx)
    edit(root, SEMANTIC_MAP, lambda semantic: row(semantic, "0161")["rebuildable"].append(
        "model_invocations.request_kind"))
    refused = fetched(oracle, root)
    found["r3 B7 fetch over a contradicted judgment"] = refused
    ctx.equal("r3 B7 fetch writes a judgment check rejects as pending, and both report it",
              (refused, row(read(root, SEMANTIC_MAP), "0161")["status"], sorted(outcome(oracle, root))),
              ([("migration:0161", "rebuildable")], "pending", [("migration:0161", "rebuildable")]))

    # B8: a recording holds real content: each part or message has an allowed role and something in it.
    responses = {"protocol": "responses",
                 "request": {"method": "POST", "path": "/v1/responses",
                             "body": {"model": "gpt", "input": [{"role": "user", "content": "ping"}]}},
                 "response": {"status": 200, "body": {"output": [
                     {"type": "message", "role": "assistant",
                      "content": [{"type": "output_text", "text": "pong"}]}]}}}
    anthropic = {"protocol": "anthropic_messages",
                 "request": {"method": "POST", "path": "/v1/messages",
                             "body": {"model": "claude", "max_tokens": 64,
                                      "messages": [{"role": "user", "content": "ping"}]}},
                 "response": {"status": 200, "body": {"content": [{"type": "text", "text": "pong"}]}}}
    called = copy.deepcopy(chat)
    called["response"]["body"]["choices"][0]["message"] = {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "send", "arguments": "{}"}}]}
    asked = copy.deepcopy(gemini)
    asked["response"]["body"]["candidates"][0]["content"]["parts"] = [{"functionCall": {"name": "send", "args": {}}}]
    root = probe(ctx)
    for exchange in (responses, anthropic, called, asked):
        recording(root, exchange["protocol"] + ".json", json.dumps(exchange).encode())
        label = "r3 B8 a real " + exchange["protocol"] + " exchange verifies"
        found[label] = sorted(outcome(oracle, root))
        ctx.equal(label, (found[label], verdicts(oracle, root)[0].get("provider_recording:" + exchange["protocol"])),
                  ([], "verified"))

    def change(exchange, edit_exchange):
        exchange = copy.deepcopy(exchange)
        edit_exchange(exchange)
        return exchange

    def both_sides(key, value):
        def change_both(x):
            x["request"]["body"][key][0].update(value)
            reply = x["response"]["body"]
            (reply["choices"][0]["message"] if "choices" in reply else reply["candidates"][0]["content"]).update(value)
        return change_both

    broken = {
        "a gemini exchange whose parts are empty": change(gemini, both_sides("contents", {"parts": [{}]})),
        "a gemini part with empty text": change(gemini, lambda x: x["response"]["body"]["candidates"][0][
            "content"].update(parts=[{"text": ""}])),
        "a chat exchange whose roles are unknown": change(chat, both_sides("messages", {"role": "bad-role"})),
        "a chat message with no content": change(chat, lambda x: x["request"]["body"]["messages"][0].update(
            content="")),
        "a chat reply with neither content nor tool calls": change(chat, lambda x: x["response"]["body"][
            "choices"][0]["message"].pop("content")),
        "a chat reply not from the assistant": change(chat, lambda x: x["response"]["body"]["choices"][0][
            "message"].update(role="user")),
        "a responses input of unknown role": change(responses, lambda x: x["request"]["body"]["input"][0].update(
            role="bad-role")),
        "a responses message with no content": change(responses, lambda x: x["response"]["body"]["output"][0].update(
            content=[])),
        "a responses text part with no text": change(responses, lambda x: x["response"]["body"]["output"][0][
            "content"][0].update(text="")),
        "an anthropic message from the system role": change(anthropic, lambda x: x["request"]["body"]["messages"][
            0].update(role="system")),
        "an anthropic reply block with no text": change(anthropic, lambda x: x["response"]["body"]["content"][
            0].update(text="")),
    }
    for name, exchange in broken.items():
        root = probe(ctx)
        recording(root, exchange["protocol"] + ".json", json.dumps(exchange).encode())
        label = "r3 B8 " + name + " is rejected"
        found[label] = sorted(outcome(oracle, root))
        ctx.equal(label, set(map(tuple, found[label])), {("provider_recording:" + exchange["protocol"], "recording")})

    # B9: provider rows come from what A1 enumerates, so a rejected declaration rejects them instead of dropping them.
    root = planted("r3 B9 a model_protocols declaration A1 does not read is rejected", {("model_protocols", "fact")},
                   lambda root: edit(root, BASELINE, lambda b: fact(b, "model_protocols")["value"].pop()))
    status, result = verdicts(oracle, root)
    ctx.equal("r3 B9 every provider row A1 enumerates stays in the index, rejected through its declaration",
              sorted((i, s) for i, s in status.items() if i.startswith("provider_recording:")),
              [("provider_recording:" + p, "rejected")
               for p in sorted(fact(read(ctx.root / FIXTURE, BASELINE), "model_protocols")["value"])])
    return found


def whole_case(ctx, oracle, label, root):
    """The whole case, run on the checkout at root: (assertion count, failed names, failure). Its working
    copies and evidence go once counted, so at most one run's copies are on disk at a time (K16)."""
    nested = type(ctx)(root, ctx.working / f"{label}-evidence", {"seed": ctx.seed, "clock": ctx.clock_origin})
    nested.working = ctx.working / f"{label}-work"
    nested.write = lambda name, value: oracle.write_json(nested.output / name, value)
    try:
        verify(nested, oracle, whole=False)
        failure = None
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
    result = {"assertions": len(nested.assertions), "failed": [a["name"] for a in nested.assertions if not a["passed"]],
              "failure": failure}
    for folder in (nested.working, nested.output):
        if folder.exists():
            shutil.rmtree(folder)
    return result


def pending_runs(ctx, oracle):
    """The whole case runs on a fetched state where one migration (round 2, B5) or one capability source
    (round 3, B6) could not be fetched."""
    found, used = {}, []
    for version in ("0165", "0171"):
        root = probe(ctx, nested=True)
        used.append(root)
        held = next(m for m in read(root, oracle.LOCK)["migrations"] if m["version"] == version)
        (root / MIGRATIONS / Path(held["path"]).name).unlink()
        refused = fetched(oracle, root, fail={held["blob_sha"]})
        status, _ = verdicts(oracle, root)
        ctx.equal(f"r2 B5 fetch leaves only {version} pending",
                  (refused, sorted(i for i, s in status.items() if i.startswith("migration:") and s != "verified")),
                  ([], ["migration:" + version]))
        found[f"r2 B5 pending {version}"] = result = whole_case(ctx, oracle, "pending-" + version, root)
        shutil.rmtree(root)
        ctx.equal(f"r2 B5 the whole case runs on 14 verified migrations and a pending {version}",
                  (result["failure"], result["failed"]), (None, []))
    for fact_id in ("builtin_tools", "connector_version"):
        root = probe(ctx, nested=True)
        used.append(root)
        path = oracle.FACTS[fact_id][0]
        sha = fact(read(root, BASELINE), fact_id)["source"]["blob_sha"]
        for copy_of_source in (oracle.source_path(path), oracle.SOURCE_COPIES.get(path)):
            if copy_of_source:
                (root / copy_of_source).unlink(missing_ok=True)
        refused = fetched(oracle, root, fail={sha})
        status, _ = verdicts(oracle, root)
        ctx.equal(f"r3 B6 fetch leaves {fact_id} pending beside the wire facts",
                  (refused, sorted(i for i in oracle.FACTS if status.get(i) != "verified")),
                  ([], sorted({fact_id, *WIRE})))
        found[f"r3 B6 pending {fact_id}"] = result = whole_case(ctx, oracle, "pending-" + fact_id, root)
        shutil.rmtree(root)
        ctx.equal(f"r3 B6 the whole case runs with {fact_id} pending", (result["failure"], result["failed"]),
                  (None, []))
    # K16: each whole-case run makes every probe of the case again; kept to the end, they peaked near 875 MB.
    ctx.equal("each whole-case run leaves no working copy of its own behind",
              sorted(p.name for p in [*used, *ctx.working.glob("pending-*")] if p.exists()), [])
    return found


def verify(ctx, oracle, whole=True):
    result = oracle.check(ctx.root)
    ctx.write("migration-semantic-map.json", result["semantic_map"])
    ctx.write("feature-parity-baseline.json", result["baseline"])
    ctx.write("source-coverage.json", result["coverage"])
    ctx.write("delta-oracle-index.json", result["index"])
    per_entry(ctx, "committed", result, oracle)
    card_facts(ctx, "committed", oracle, ctx.root, result)
    complete(ctx, oracle)
    found = counterexamples(ctx, oracle)
    # K16: the counterexamples use one probe at a time; kept to the end, about fifty copies stayed on disk.
    ctx.equal("the counterexamples leave at most their last probe on disk",
              len(list(ctx.working.glob("probe-*"))) <= 1, True)
    if whole:
        found.update(pending_runs(ctx, oracle))
    ctx.write("counterexamples.json", found)
    return result["index"]


def reader_samples(ctx, lock):
    """Use stopped, synthetic slices of the four schemas. No original user database is opened."""
    effects = lock["effects"]
    predicate = effects["predicate"]
    rows = effects["cases"]
    expected = sorted(key for key, row in rows.items() if row[3])
    root = ctx.working / "0181-reader"
    root.mkdir(parents=True)
    files = {}
    for version in ("0156", "0171", "0174", "0181", "0182", "branched", "missing-index", "wrong-predicate"):
        path = root / (version + ".sqlite")
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                CREATE TABLE alembic_version(version_num TEXT NOT NULL);
                CREATE TABLE autonomy_initiative_runs(state TEXT, created_at INTEGER);
                CREATE INDEX ix_autonomy_runs_reconcile ON autonomy_initiative_runs(created_at)
                    WHERE state IN ('accepted','running');
                CREATE TABLE chat_events(id INTEGER PRIMARY KEY, canonical_conversation_id TEXT,
                    direction TEXT, native_message_id TEXT, suppression_status TEXT);
                CREATE TABLE runtime_work_effects(work_id TEXT, effect_key TEXT, kind TEXT, state TEXT,
                    receipt_json TEXT, PRIMARY KEY(work_id,effect_key));
                CREATE TABLE memory_dream_runs(id INTEGER PRIMARY KEY, completed_at TEXT);
            """)
            rev = version if version.isdecimal() else "0174"
            db.execute("INSERT INTO alembic_version VALUES (?)", (rev,))
            if version == "branched":
                db.execute("INSERT INTO alembic_version VALUES ('0156')")
            if rev >= "0171":
                db.execute("CREATE INDEX ix_chat_events_unreferenced_outbound ON chat_events "
                           "(canonical_conversation_id,id) WHERE direction='outbound' "
                           "AND native_message_id IS NULL AND suppression_status='keeper'")
            if rev >= "0174" and version != "missing-index":
                where = "state='prepared'" if version == "wrong-predicate" else predicate
                db.execute("CREATE INDEX ix_runtime_effects_work_unresolved ON runtime_work_effects "
                           "(work_id, effect_key) WHERE " + where)
            if rev >= "0181":
                db.executescript("""
                    ALTER TABLE memory_dream_runs ADD COLUMN published_state_event_id INTEGER;
                    ALTER TABLE memory_dream_runs ADD COLUMN published_at TEXT;
                    CREATE INDEX ix_memory_dream_runs_published_state_event_id
                        ON memory_dream_runs(published_state_event_id);
                    CREATE INDEX ix_memory_dream_runs_published_at ON memory_dream_runs(published_at);
                    INSERT INTO memory_dream_runs VALUES(1,'2026-10-01',7,'2026-10-01');
                """)
            for key, (kind, state, body, _) in rows.items():
                db.execute("INSERT INTO runtime_work_effects VALUES ('w',?,?,?,?)",
                           (key, kind, state, json.dumps(body, separators=(",", ":"))))
            db.commit()
        finally:
            db.close()
        files[version] = hashlib.sha256(path.read_bytes()).hexdigest()
    executable = (ctx.output / "rust-test-executable.txt").read_text().strip()
    result = subprocess.run([executable, "--exact", "--ignored", "--nocapture",
                             "store::tests::upstream::read_stopped_copies"],
                            env={**os.environ, "YUKI_WRITER_TEST_DATA": str(root)}, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-1000:])
    ctx.check("the compiled Rust reader ran on the staged samples",
              result.returncode == 0 and b"1 passed" in result.stdout)
    reports = read(root, "readings.json")
    ctx.equal("the Rust reader accounts for every input", sorted(reports), sorted(files))
    for version, before in files.items():
        ctx.equal(f"{version} retained the exact source bytes",
                  hashlib.sha256((root / (version + ".sqlite")).read_bytes()).hexdigest(), before)
        report = reports[version]
        if version not in ("0156", "0171", "0174", "0181"):
            ctx.equal(f"{version} has no handoff", report["status"], "unsupported")
            continue
        ctx.equal(f"{version} observed its own schema and preserved all effect keys",
                  (report["revision"], report["effect_keys"]), (version, sorted(rows)))
        ctx.equal(f"{version} matches all unresolved effect decisions", report["unresolved"], expected)
        ctx.equal(f"{version} the 0174 index is used only when present", report["indexed"], version >= "0174")
        ctx.equal(f"{version} publication boundary", report["published"], 7 if version == "0181" else None)
        ctx.equal(f"{version} retains each original receipt without replay", report["retained_receipts"],
                  {k: json.dumps(v[2], separators=(",", ":")) for k, v in rows.items()})
    ctx.write("0181/reader-samples.json", {"scope": "synthetic stopped schema slices", "sha256": files,
                                            "observed": reports})


def run(ctx):
    spec = importlib.util.spec_from_file_location("oracle_0181", ctx.root / "ci/v4/oracle_0181.py")
    current = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(current)
    lock = current.read_lock()
    reader_samples(ctx, lock)
    # This independent, empty owner reports the Rust reader, never an Alembic revision.
    from tests.harness.service import Service
    owner = Service(ctx, ctx.working / "reader-build")
    initialized = owner.command("init", "--memory-mode", "lexical-only")
    with owner.running():
        native = owner.command("operator", "database-info")
        ctx.equal("the Rust owner and the migration command report the same reader",
                  (native["schema_version"], native["minimum_reader"]),
                  (initialized["schema_version"], initialized["schema_version"]))
        ctx.write("sqlite-build.json", native)
    from tests.harness import host_settings, install_image
    install_image.scenes(ctx)
    host_settings.scenes(ctx)
    ctx.equal("4.2.0 checks the full parent chain separately from 0171",
              (current.lineage(lock["chain"])[-1], len(lock["migrations"])), ("0181", 25))
    for name, record in current.evidence(lock).items():
        ctx.write("0181/" + name, record)
    return verify(ctx, load(ctx.root))
