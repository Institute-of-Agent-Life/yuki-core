"""Upstream 0171 oracle: every pinned fact recomputes offline from bytes bound to A1, retired
behavior cannot re-enter the current oracle, and each entry is judged on its own."""

import base64
import hashlib
import importlib.util
import json
import re
import shutil
from pathlib import Path

# Everything check() and fetch() may read: the lock, the oracles and the taskbook inputs.
INPUTS = ("baseline/v4", "docs/taskbook/v4.1")
MIGRATIONS = "baseline/v4/delta-oracles/migrations/"
BASELINE = "baseline/v4/delta-oracles/feature-parity-baseline.json"
SEMANTIC_MAP = "baseline/v4/delta-oracles/migration-semantic-map.json"
RECORDINGS = "baseline/v4/delta-oracles/provider-recordings/"
WIRE = ("connector_wire_revision", "bot_connector_protocol")


def load(root):
    spec = importlib.util.spec_from_file_location("upstream_oracle", root / "ci/v4/upstream_oracle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(root, relative):
    return json.loads((root / relative).read_text(encoding="utf-8"))


def write(root, relative, value):
    (root / relative).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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


class GitHub:
    """`gh api` answered from the committed A1 objects. Blobs in `fail` answer like a dropped connection."""

    def __init__(self, oracle, root, fail=()):
        self.oracle, self.fail = oracle, set(fail)
        lock = read(root, oracle.LOCK)
        self.raw = lock["a1_commit"]
        self.tree = re.match(r"tree ([0-9a-f]{40})\n", self.raw).group(1)
        self.trees = {oracle.tree_sha(lines): lines for lines in lock["trees"].values()}
        self.blobs = {blob_sha(p.read_bytes()): p.read_bytes()
                      for base in INPUTS for p in (root / base).rglob("*") if p.is_file()}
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
        if path in ("commits/" + o.A0, "commits/" + o.A1):
            sha = path.split("/")[1]
            return {"sha": sha, "commit": {"tree": {"sha": self.tree}, "verification": self.verification()}}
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


def per_entry(ctx, label, result):
    """What holds for any legitimate oracle state, whichever entries are pending."""
    lock, index, semantic = result["lock"], result["index"], result["semantic_map"]
    ctx.equal(label + ": the oracle verifies offline", result["problems"], [])
    migrations = {m["version"]: m for m in lock["migrations"]}
    entries = {e["id"][len("migration:"):]: e for e in index["entries"] if e["kind"] == "migration"}
    rows = {m["version"]: m for m in semantic["migrations"]}
    ctx.equal(label + ": one index entry and one map row per locked migration",
              (sorted(entries), sorted(rows)), (sorted(migrations), sorted(migrations)))
    pending = [v for v, m in migrations.items() if m["status"] == "pending"]
    ctx.check(label + ": every pending migration names its reason in the lock, the index and the map",
              all(m["reason"] and entries[v]["reason"] == rows[v]["reason"] == m["reason"]
                  for v, m in migrations.items() if v in pending))
    ctx.check(label + ": the map signs a migration only when the lock does",
              all(rows[v]["status"] == entries[v]["status"] == m["status"] for v, m in migrations.items()))
    ctx.check(label + ": every verified migration has its bytes hashed and its DDL located",
              all(m["blob_sha"] and m["sha256"] and m["statements"] and rows[v]["blob_sha"] == m["blob_sha"]
                  for v, m in migrations.items() if v not in pending))
    recordings = [e for e in index["entries"] if e["kind"] == "provider_recording"]
    ctx.check(label + ": a provider recording is pending with a reason or verified with its file",
              all((e["status"] == "pending" and e.get("reason")) or (e["status"] == "verified" and e.get("file"))
                  for e in recordings))


def committed(ctx, oracle, result):
    per_entry(ctx, "committed", result)
    lock, index, baseline, semantic = result["lock"], result["index"], result["baseline"], result["semantic_map"]
    compare = read(ctx.root, oracle.COMPARE)
    ctx.equal("A1 is the CORE-059 oracle pin", lock["a1"],
              read(ctx.root, "baseline/v4/source-lock.json")["oracle"]["current_reference_commit"])
    ctx.equal("A0 and A1 bound the taskbook compare", (lock["a0"], lock["a1"]),
              (compare["base_commit"], compare["head_commit"]))
    ctx.equal("lock lists migrations 0157 to 0171", [m["version"] for m in lock["migrations"]],
              [f"{n:04d}" for n in range(157, 172)])
    observed = read(ctx.root, "docs/taskbook/v4.1/audit/remote-observations.json")
    pinned = next(o["blob_sha"] for o in observed if o.get("path", "").endswith("0171_event_render_purity.py"))
    ctx.equal("0171 bytes are the blob the taskbook read", lock["migrations"][-1]["blob_sha"], pinned)
    ctx.check("no migration after 0171 exists at A1",
              max(line.split("\t")[1] for line in lock["trees"]["migrations/versions"]).startswith("0171_"))

    taskbook = {m["version"]: m for m in read(ctx.root, oracle.MIGRATION_MAP)}
    ctx.check("semantic map keeps each migration's owning cards",
              all(m["cards"] == taskbook[m["version"]]["cards"] for m in semantic["migrations"]))
    ctx.check("each data owner is one of its migration's cards",
              all(m["data_owner"] in m["cards"] for m in semantic["migrations"]))
    runs = row(semantic, "0168")
    ctx.check("0168 rebuildable lists both expanded triggers, not the template",
              {"trg_autonomy_initiative_runs_presence_id_kind_insert",
               "trg_autonomy_initiative_runs_presence_id_kind_update"} <= set(runs.get("rebuildable", []))
              and not any("{" in name for name in runs.get("rebuildable", [])))
    ctx.equal("0168 downgrade refuses timers, group-less runs and Person-held initiative receipts",
              (runs.get("downgrade") or {}).get("refuses_when"),
              ["SELECT 1 FROM autonomy_initiative_runs WHERE owner='timer' OR space_id IS NULL LIMIT 1",
               "SELECT 1 FROM memory_tool_receipts WHERE initiative_run_id IS NOT NULL"
               " AND canonical_person_id IS NOT NULL LIMIT 1"])
    ctx.equal("0168 downgrade refusal is upstream's RuntimeError", (runs.get("downgrade") or {}).get("refusal"),
              "RuntimeError: groupless SELF runs cannot return to the 0167 shape")
    watchdog = row(semantic, "0160")
    ctx.check("0160 downgrade drops both fact tables and the map says so",
              {"table proactive_turns", "table watchdog_issues"} <= set((watchdog.get("downgrade") or {}).get("drops", []))
              and all(name in watchdog.get("downgrade_loses", "") for name in ("proactive_turns", "watchdog_issues")))
    ctx.check("every migration records what its downgrade loses",
              all(m.get("downgrade_loses") for m in semantic["migrations"]))

    tools = entry(index, "builtin_tools")
    names = tools["value"]
    ctx.equal("current tool surface lists 27 distinct tools", (tools["status"], len(names), len(set(names))),
              ("verified", 27, 27))
    ctx.check("execute_code is not a current tool", "execute_code" not in names)
    for fact_id, value in (("tool_contract_version", 41), ("client_api_revision", 15),
                           ("plugin_api_version", "9.0"), ("connector_version", "0.10.1"),
                           ("own_line_role", "assistant")):
        found = entry(index, fact_id)
        ctx.equal(fact_id + " is read from upstream bytes", (found["status"], found["value"]), ("verified", value))
    for fact_id in WIRE:
        found = entry(index, fact_id)
        ctx.equal(fact_id + " stays pending: A1 reads 5, the taskbook claims 4",
                  (found["status"], found["claim"], found["value"]), ("pending", 4, 5))
    ctx.equal("each capability appears once", sorted(f["id"] for f in baseline["facts"]), sorted(oracle.FACTS))

    protocols = entry(index, "model_protocols")["value"]
    recordings = [e for e in index["entries"] if e["kind"] == "provider_recording"]
    ctx.equal("one provider recording entry per model protocol", sorted(e["id"] for e in recordings),
              sorted("provider_recording:" + p for p in protocols))

    commits = entry(index, "coverage:compare-commits")
    files = entry(index, "coverage:compare-files")
    ctx.equal("all 159 compare commits are listed", (commits["status"], commits["source"]["listed"]),
              ("verified", 159))
    ctx.equal("compare file summary at the 300 cap stays pending", (files["status"], files["source"]["listed"]),
              ("pending", 300))
    ctx.equal("migration directory listing is complete", entry(index, "coverage:migrations-tree")["status"],
              "verified")


def counterexamples(ctx, oracle):
    found = {}
    serial = iter(range(1000))

    def probe():
        root = ctx.working / f"probe-{next(serial)}"
        for relative in INPUTS:
            shutil.copytree(ctx.root / relative, root / relative)
        return root

    def planted(name, expected, change):
        root = probe()
        change(root)
        found[name] = sorted(outcome(oracle, root))
        ctx.equal(name, set(map(tuple, found[name])), expected)
        return root

    # B1: the listing is bound to A1 through every tree up to the commit; re-signing stops at A1.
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

    planted("B1 truncated listing re-signed up to the commit is rejected", {("a1", "commit")},
            lambda root: truncated_listing(root, True))
    planted("B1 truncated listing is rejected by its parent tree", {("tree:migrations/versions", "tree")},
            lambda root: truncated_listing(root, False))

    # B2: capability facts are read again from pinned bytes; each id appears exactly once.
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

    planted("B2 wire facts edited to 4 and marked verified are rejected",
            {(f, "fact") for f in WIRE}, lambda root: edit(root, BASELINE, wire_four))
    planted("B2 deleted capability facts are rejected", {(f, "missing") for f in WIRE},
            lambda root: edit(root, BASELINE, lambda b: b.update(facts=[f for f in b["facts"] if f["id"] not in WIRE])))
    planted("B2 a duplicate tool in place of send is rejected", {("builtin_tools", "fact")},
            lambda root: edit(root, BASELINE, duplicate_tool))
    planted("B2 a capability listed twice is rejected", {("client_api_revision", "duplicate")},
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
            {("own_line_role", "retired"), ("own_line_role", "fact")}, lambda root: edit(root, BASELINE, user_projection))
    planted("Code execute_code in the current oracle is rejected",
            {("builtin_tools", "retired"), ("builtin_tools", "fact")}, lambda root: edit(root, BASELINE, code_tool))
    planted("rev9 DTO revision in the current oracle is rejected",
            {("client_api_revision", "retired"), ("client_api_revision", "fact")}, lambda root: edit(root, BASELINE, rev9))

    # B3: the compare summary is the taskbook's pinned bytes; one row fewer is not a complete tree.
    planted("B3 compare summary with a row removed is rejected", {("input:compare", "sha256")},
            lambda root: edit(root, oracle.COMPARE, lambda c: c["files_changed_summary"].pop()))

    # B4: a recording counts only when it parses as an exchange of its protocol.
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
                        "body": {"messages": [{"role": "user", "content": "ping"}]}},
            "response": {"status": 200, "body": {"choices": [{"message": {"role": "assistant", "content": "pong"}}]}}}
    planted("B4 an empty provider recording is rejected", {("provider_recording:gemini", "recording")},
            lambda root: recording(root, "gemini.json", b""))
    planted("B4 another protocol's exchange as the gemini recording is rejected",
            {("provider_recording:gemini", "recording")},
            lambda root: recording(root, "gemini.json", json.dumps(chat).encode()))
    root = planted("B4 a valid gemini recording verifies", set(),
                   lambda root: recording(root, "gemini.json", json.dumps(gemini).encode()))
    ctx.equal("B4 the valid recording is listed as verified",
              entry(oracle.check(root)["index"], "provider_recording:gemini")["status"], "verified")

    # B5: the map's object names are compared with the DDL as it expands.
    def template_trigger(semantic):
        runs = row(semantic, "0168")
        runs["rebuildable"] = [n for n in runs.get("rebuildable", []) if "_kind_" not in n] + [
            "trg_autonomy_initiative_runs_presence_id_kind_{event}"]

    def silent_loss(semantic):
        watchdog = row(semantic, "0160")
        watchdog["downgrade_loses"] = watchdog.get("downgrade_loses", "").replace("watchdog_issues", "issue rows")

    planted("B5 the 0168 trigger template instead of its expanded names is rejected",
            {("migration:0168", "rebuildable")}, lambda root: edit(root, SEMANTIC_MAP, template_trigger))
    planted("B5 a downgrade loss that leaves out a dropped table is rejected", {("migration:0160", "loss")},
            lambda root: edit(root, SEMANTIC_MAP, silent_loss))

    # B6: a migration fetch could not get stays pending; the other fourteen still verify and print.
    lock = read(ctx.root, oracle.LOCK)
    held = next(m for m in lock["migrations"] if m["version"] == "0165")
    root = probe()
    (root / MIGRATIONS / Path(held["path"]).name).unlink()
    oracle.gh = GitHub(oracle, root, fail={held["blob_sha"]})
    oracle.fetch(root)
    result = oracle.check(root)
    found["B6 a migration missing at fetch stays pending"] = result["problems"]
    per_entry(ctx, "B6 pending 0165", result)
    ctx.equal("B6 only 0165 is pending",
              [e["id"] for e in result["index"]["entries"] if e["kind"] == "migration" and e["status"] == "pending"],
              ["migration:0165"])

    # B7: a rerun of fetch keeps bytes that already match A1, whatever the network does.
    committed_bytes = {relative: (ctx.root / relative).read_bytes()
                       for relative in (oracle.LOCK, BASELINE, SEMANTIC_MAP)}
    for name, fail in (("B7 fetch over the committed objects changes nothing", ()),
                       ("B7 fetch with every blob download failing changes nothing", set(GitHub(oracle, ctx.root).blobs))):
        root = probe()
        oracle.gh = GitHub(oracle, root, fail=fail)
        oracle.fetch(root)
        found[name] = sorted(outcome(oracle, root))
        ctx.equal(name, ({r: (root / r).read_bytes() for r in committed_bytes}, found[name]), (committed_bytes, []))

    # B8: bad bytes are reported at their entry, never crash check, and nothing depending on them is judged.
    def bad_byte(root):
        target = next((root / MIGRATIONS).glob("0171_*.py"))
        data = bytearray(target.read_bytes())
        data[100] = 0xFF
        target.write_bytes(bytes(data))

    planted("B8 a bad byte in 0171 is rejected at its hashes", {("migration:0171", "sha256"), ("migration:0171", "blob_sha")},
            bad_byte)
    planted("B8 a missing 0165 file still marked verified is rejected once", {("migration:0165", "file")},
            lambda root: next((root / MIGRATIONS).glob("0165_*.py")).unlink())
    return found


def run(ctx):
    oracle = load(ctx.root)
    result = oracle.check(ctx.root)
    ctx.write("migration-semantic-map.json", result["semantic_map"])
    ctx.write("feature-parity-baseline.json", result["baseline"])
    ctx.write("source-coverage.json", result["coverage"])
    ctx.write("delta-oracle-index.json", result["index"])
    committed(ctx, oracle, result)
    ctx.write("counterexamples.json", counterexamples(ctx, oracle))
    return result["index"]
