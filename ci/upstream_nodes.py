"""python3.12 -B ci/upstream_nodes.py RUN_DIR... [--audit DIR]

Turn what verified cases witnessed (Context.witness) into result rows for the W17 evidence index.
RUN_DIR holds check.py manifests, of one card or of a whole suite. A T number is reported only when every
parameter of it recorded in collected-nodes.json was witnessed by a verified run of one clean commit. The
rest is listed under "partial" with its count, never as a result. Reads evidence only and prints JSON.
"""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "docs/taskbook/main/audit"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reference(audit):
    """Every reference node digest, with its T number, and the ledger's row for each T number."""
    nodes = json.loads((audit / "collected-nodes.json").read_bytes())["nodes"]
    items = json.loads((audit / "source-map.json").read_bytes())["items"]
    return {digest: key for key, digests in nodes.items() for digest in digests}, nodes, items


def witnessed(manifest_path):
    """The (card, commit, {node: assertion names}) a verified run recorded, its files checked against the manifest."""
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    proof = manifest_path.with_name("upstream-nodes.json")
    if not proof.is_file():
        return None
    card = manifest["card"]
    if manifest["status"] != "verified" or manifest["exit_code"] or manifest["source"]["dirty"]:
        raise ValueError(card + ": only a verified run of a clean commit counts")
    body = proof.read_bytes()
    if manifest["artifacts"].get("upstream-nodes.json") != sha(body):
        raise ValueError(card + ": witness changed after the run")
    passed = {a["name"] for a in manifest["assertions"] if a["passed"]}
    nodes = json.loads(body)
    for node, names in nodes.items():
        if not names or not passed.issuperset(names):
            raise ValueError(f"{card}: {node} names an assertion that did not pass")
    return card, manifest["source"]["commit"], nodes


def collect(runs, audit=AUDIT):
    by_digest, expected, items = reference(audit)
    commits, found = set(), {}
    for path in sorted({p for run in runs for p in Path(run).rglob("manifest.json")}):
        result = witnessed(path)
        if not result:
            continue
        card, commit, nodes = result
        commits.add(commit)
        for node, names in nodes.items():
            key = by_digest.get(sha(node.encode()))
            if not key:
                raise ValueError(f"{card}: {node} is not a node of the locked upstream")
            if items[key]["expected"] != "passed" or "native_agent" in items[key]:
                raise ValueError(f"{card}: {key} needs retirement or native evidence, not a witness")
            found.setdefault(key, {}).setdefault(node, []).append(
                {"card": card, "manifest": str(path), "sha256": sha(path.read_bytes()), "assertions": names})
    if len(commits) > 1:
        raise ValueError("runs of different commits: " + ", ".join(sorted(commits)))
    results, partial = {}, {}
    for key, nodes in sorted(found.items()):
        if len(nodes) == len(expected[key]):
            results[key] = {"owner": items[key]["owner"], "status": "passed", "variants": nodes}
        else:
            partial[key] = {"owner": items[key]["owner"], "witnessed": len(nodes), "required": len(expected[key])}
    return {"commit": next(iter(commits), None), "results": results, "partial": partial}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--audit", type=Path, default=AUDIT)
    args = parser.parse_args()
    print(json.dumps(collect(args.runs, args.audit), ensure_ascii=False, indent=2))
