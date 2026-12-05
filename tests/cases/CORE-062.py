"""Upstream 0171 oracle: the 15 pinned migrations verify offline from committed bytes,
retired behavior cannot re-enter the current oracle, and incomplete sources stay pending."""

import copy
import importlib.util
import json
import shutil
from pathlib import Path


def load(root):
    spec = importlib.util.spec_from_file_location("upstream_oracle", root / "ci/v4/upstream_oracle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(root, relative):
    return json.loads((root / relative).read_text(encoding="utf-8"))


def entry(index, entry_id):
    return next(e for e in index["entries"] if e["id"] == entry_id)


def rules(problems, entry_id):
    return {p["rule"] for p in problems if p["entry"] == entry_id}


def committed(ctx, oracle, result):
    lock, index = result["lock"], result["index"]
    ctx.equal("committed oracle verifies offline", result["problems"], [])
    source_lock = read(ctx.root, "baseline/v4/source-lock.json")
    compare = read(ctx.root, oracle.COMPARE)
    ctx.equal("A1 is the CORE-059 oracle pin", lock["a1"], source_lock["oracle"]["current_reference_commit"])
    ctx.equal("A0 and A1 bound the taskbook compare", (lock["a0"], lock["a1"]),
              (compare["base_commit"], compare["head_commit"]))
    versions = [m["version"] for m in lock["migrations"]]
    ctx.equal("lock lists migrations 0157 to 0171", versions, [f"{n:04d}" for n in range(157, 172)])
    ctx.check("every migration was fetched and hashed", all(m["status"] == "verified" for m in lock["migrations"]))
    ctx.equal("revisions chain from 0156 to 0171",
              [(m["down_revision"], m["revision"]) for m in lock["migrations"]],
              list(zip(["0156", *versions[:-1]], versions)))
    ctx.check("every migration has located DDL statements", all(m["statements"] for m in lock["migrations"]))
    observed = read(ctx.root, "docs/taskbook/v4.1/audit/remote-observations.json")
    pinned = next(o["blob_sha"] for o in observed if o.get("path", "").endswith("0171_event_render_purity.py"))
    ctx.equal("0171 bytes are the blob the taskbook read", lock["migrations"][-1]["blob_sha"], pinned)
    ctx.check("no migration after 0171 exists at A1",
              max(line.split("\t")[1] for line in lock["migrations_tree"]["entries"]).startswith("0171_"))

    semantic = result["semantic_map"]
    taskbook = {m["version"]: m for m in read(ctx.root, oracle.MIGRATION_MAP)}
    ctx.check("semantic map keeps each migration's owning cards",
              all(m["cards"] == taskbook[m["version"]]["cards"] for m in semantic["migrations"]))
    ctx.check("each data owner is one of its migration's cards",
              all(m["data_owner"] in m["cards"] for m in semantic["migrations"]))

    tools = entry(index, "builtin_tools")
    ctx.equal("current tool surface lists 27 tools", (tools["status"], len(tools["value"])), ("verified", 27))
    ctx.check("execute_code is not a current tool", "execute_code" not in tools["value"])
    for fact_id, value in (("tool_contract_version", 41), ("client_api_revision", 15),
                           ("plugin_api_version", "9.0"), ("connector_version", "0.10.1"),
                           ("own_line_role", "assistant")):
        fact = entry(index, fact_id)
        ctx.equal(fact_id + " is read from upstream bytes", (fact["status"], fact["value"]), ("verified", value))
    capabilities = [e for e in index["entries"] if e["kind"] == "capability"]
    ctx.check("a capability is verified only when upstream bytes agree with its claim",
              all(oracle.agrees(e.get("claim"), e["value"]) for e in capabilities if e["status"] == "verified"))
    ctx.check("every pending capability names its reason",
              all(e.get("reason") for e in capabilities if e["status"] == "pending"))

    protocols = entry(index, "model_protocols")["value"]
    recordings = [e for e in index["entries"] if e["kind"] == "provider_recording"]
    ctx.equal("one provider recording entry per model protocol", sorted(e["id"] for e in recordings),
              sorted("provider_recording:" + p for p in protocols))
    ctx.check("missing provider recordings are listed as pending",
              all(e["status"] == "pending" and e["reason"] for e in recordings))

    commits = entry(index, "coverage:compare-commits")
    files = entry(index, "coverage:compare-files")
    ctx.equal("all 159 compare commits are listed", (commits["status"], commits["source"]["listed"]),
              ("verified", 159))
    ctx.equal("compare file summary at the 300 cap stays pending", (files["status"], files["source"]["listed"]),
              ("pending", 300))
    ctx.equal("migration directory listing is complete", entry(index, "coverage:migrations-tree")["status"],
              "verified")


def counterexamples(ctx, oracle, result):
    index, lock, baseline = result["index"], result["lock"], result["baseline"]
    directory = ctx.root / oracle.ORACLES
    compare = read(ctx.root, oracle.COMPARE)
    found = {}

    def planted(name, entry_id, expected, change):
        trial = copy.deepcopy(index)
        change(entry(trial, entry_id))
        problems = oracle.check_index(trial, directory)
        found[name] = problems
        ctx.equal(name, rules(problems, entry_id), expected)

    def user_projection(fact):
        fact.update(claim="user", value="user", source={
            **fact["source"], "excerpt": '            role="user" if row.direction == "outbound" else "user",\n'})

    def code_tool(fact):
        excerpt = fact["source"]["excerpt"].replace("内置 27 个", "内置 28 个").replace("。本机编码", "、`execute_code`。本机编码")
        fact.update(claim=28, value=fact["value"] + ["execute_code"], source={**fact["source"], "excerpt": excerpt})

    def rev9(fact):
        fact.update(claim=9, value=9, source={**fact["source"], "excerpt": "CLIENT_API_REVISION = 9\n"})

    def recording_complete(recording):
        recording.update(status="verified", file="provider-recordings/gemini.json", sha256="0" * 64)
        recording.pop("reason")

    def compare_complete(coverage):
        coverage["status"] = "verified"
        coverage.pop("reason")

    planted("#749 user projection in the current oracle is rejected", "own_line_role", {"retired"}, user_projection)
    planted("Code execute_code in the current oracle is rejected", "builtin_tools", {"retired"}, code_tool)
    planted("rev9 DTO revision in the current oracle is rejected", "client_api_revision", {"retired"}, rev9)
    planted("missing provider recording marked complete is rejected", "provider_recording:gemini",
            {"missing_evidence"}, recording_complete)
    planted("300-file compare summary treated as a complete tree is rejected", "coverage:compare-files",
            {"truncated"}, compare_complete)
    ctx.equal("compare listing at the API cap is truncated", oracle.classify({"kind": "compare", "listed": 300}),
              "truncated")
    ctx.equal("compare listing under the API cap is complete", oracle.classify({"kind": "compare", "listed": 299}),
              "complete")

    altered = ctx.working / "altered"
    shutil.copytree(directory, altered)
    target = altered / "migrations" / Path(lock["migrations"][-1]["path"]).name
    data = bytearray(target.read_bytes())
    data[100] ^= 1
    target.write_bytes(bytes(data))
    problems = oracle.check_index(index, altered)
    found["committed migration bytes no longer match the lock"] = problems
    ctx.equal("altered migration bytes are rejected", rules(problems, "migration:0171"), {"sha256", "blob_sha"})
    ctx.equal("only the altered migration is rejected", {p["entry"] for p in problems}, {"migration:0171"})

    missing = ctx.working / "missing"
    shutil.copytree(directory, missing)
    slot = next(i for i, m in enumerate(lock["migrations"]) if m["version"] == "0165")
    (missing / "migrations" / Path(lock["migrations"][slot]["path"]).name).unlink()
    problems = oracle.check_index(oracle.build_index(lock, baseline, compare, missing), missing)
    found["missing migration file marked verified"] = problems
    ctx.equal("missing migration file marked verified is rejected", rules(problems, "migration:0165"), {"file"})
    pending = copy.deepcopy(lock)
    pending["migrations"][slot] = {"version": "0165", "path": lock["migrations"][slot]["path"],
                                   "status": "pending", "reason": "planted: blob fetch failed"}
    problems = oracle.check_lock(pending, missing) + oracle.check_index(
        oracle.build_index(pending, baseline, compare, missing), missing)
    ctx.equal("a migration that could not be fetched stays pending without a problem", problems, [])
    mapped = oracle.semantic_map(pending, read(ctx.root, oracle.MIGRATION_MAP))
    ctx.equal("the semantic map does not sign a pending migration",
              next(m["status"] for m in mapped["migrations"] if m["version"] == "0165"), "pending")
    return found


def run(ctx):
    oracle = load(ctx.root)
    result = oracle.check(ctx.root)
    committed(ctx, oracle, result)
    found = counterexamples(ctx, oracle, result)
    ctx.write("migration-semantic-map.json", result["semantic_map"])
    ctx.write("feature-parity-baseline.json", result["baseline"])
    ctx.write("source-coverage.json", result["coverage"])
    ctx.write("counterexamples.json", found)
    return result["index"]
