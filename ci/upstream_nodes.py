"""python3.12 -B ci/upstream_nodes.py SUITE --collection collection.json

Turn what the cases of one complete ssh win suite witnessed (Context.witness) into rows for the W17 evidence index.
SUITE is the output folder of ci/win_docker.py for this clean checkout. It passes the merge gate's own checks first
(local_matrix.verify_suite), so a focused run, a failed assertion or an altered file yields nothing. The collection is
the reviewed union of every platform's pytest nodes. A T number becomes a result only when all its nodes there were
witnessed; every other one is listed under "open" with its count. --chat adds what ci/w17_chat.py witnessed with this
commit's Host and the extension's own code: its output folder, from a run of this checkout's driver in which no scene
failed. Reads evidence only and prints an intermediate JSON.
"""
import argparse
import json
from pathlib import Path

from local_matrix import require, rules_of, verify_suite
from source import digest, source_identity

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "docs/taskbook/main/audit"
UPSTREAM = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
COLLECTION = "4d61e335bed5f75222b9ac37e230c9504622d9a9b4784024d914d91aab672b4a"
SOURCE_MAP = "4b7eb2887de5b4c129590cc0936ce7068e91b1e85ad58b8b3ef180fbc1ab113c"


def reference(collection, source_map):
    """{T: (ledger row, its nodes)} for the tests a witness can answer, from the two reviewed files."""
    require(digest(collection) == COLLECTION and digest(source_map) == SOURCE_MAP, "unreviewed node inventory")
    nodes, items = json.loads(collection)["nodes"], json.loads(source_map)["items"]
    require(nodes.keys() == {key for key, row in items.items() if "reference_nodes" in row}, "wrong inventory")
    return select(nodes, items)


def select(nodes, items):
    for key, names in nodes.items():
        row = items[key]
        require(len(names) == len(set(names)) >= (row["minimum_variants"] or 1)
                and set(row["reference_nodes"]) <= {digest(name.encode()) for name in names}, "wrong nodes of " + key)
    # Retired, historical and native definitions need their own kind of evidence.
    return {key: (items[key], names) for key, names in nodes.items()
            if items[key]["expected"] == "passed" and "native_agent" not in items[key]}


def distinct(candidates):
    """{node: proof}, no two on the same assertions: parameters are separate inputs, so one set of assertions cannot
    stand for two of them. Several cards may witness one node, so a taken proof moves its holder to another if it can."""
    held = {}

    def place(node, tried):
        for proof in candidates[node]:
            rest = proof["file"], *proof["assertions"]
            if rest not in tried:
                tried.add(rest)
                if rest not in held or place(held[rest][0], tried):
                    held[rest] = node, proof
                    return True
        return False

    for node in sorted(candidates):
        place(node, set())
    return dict(sorted(held.values(), key=lambda pair: pair[0]))


def collect(tests, proofs):
    """proofs: (manifest path, its digest, {node: assertion names}) of cards whose assertions all passed."""
    owner = {name: key for key, (_, names) in tests.items() for name in names}
    found = {}
    for file, sha, nodes in proofs:
        for node, names in nodes.items():
            require(node in owner, f"{file}: {node} is not a node a witness can answer")
            require(names and len(set(names)) == len(names), f"{file}: {node} names no assertion, or one twice")
            found.setdefault(owner[node], {}).setdefault(node, []).append(
                dict(status="passed", file=file, sha256=sha, assertions=sorted(names)))
    results, unfinished = {}, {}
    for key, (row, names) in sorted(tests.items()):
        seen = distinct(found.get(key, {}))
        if len(seen) == len(names):
            results[key] = dict(owner=row["owner"], status="passed", variants=seen)
        else:
            unfinished[key] = dict(owner=row["owner"], witnessed=len(seen), required=len(names))
    return results, unfinished


def proofs(suite, verified):
    """What each verified card witnessed, its assertions read from the manifest the suite's digest names."""
    for card, sha in sorted(verified["manifest_sha256"].items()):
        folder = suite / card / "ci"
        raw = (folder / "manifest.json").read_bytes()
        manifest = json.loads(raw)
        require(digest(raw) == sha, card + ": manifest changed")
        if "upstream-nodes.json" not in manifest["artifacts"]:
            continue
        body = (folder / "upstream-nodes.json").read_bytes()
        require(digest(body) == manifest["artifacts"]["upstream-nodes.json"], card + ": witness changed")
        nodes = json.loads(body)
        passed = {a["name"] for a in manifest["assertions"] if a["passed"] is True}
        require(all(passed.issuperset(names) for names in nodes.values()), card + ": names an unrecorded assertion")
        yield f"{card}/ci/manifest.json", sha, nodes


def chat(folder, source):
    """What the scenes with both repositories' code witnessed: (candidate, one proof as `collect` takes them). A node's
    only assertion is the scene that ended with it."""
    raw = (folder / "chat-summary.json").read_bytes()
    summary = json.loads(raw)
    require(summary["upstream"] == UPSTREAM and summary["candidate"]["CORE"] == source["commit"]
            and summary["driver_sha256"] == source["files"]["ci/w17_chat.py"], "chat: another candidate or driver")
    require(summary["failures"] == {}, "chat: a scene failed")
    nodes = {node: [seen["scene"]] for node, seen in summary["upstream_nodes"].items()}
    require(all(isinstance(scene, str) and scene for scene, in nodes.values()), "chat: a node without its scene")
    return summary["candidate"], (f"{folder.name}/chat-summary.json", digest(raw), nodes)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("suite", type=Path)
    parser.add_argument("--collection", type=Path, required=True)
    parser.add_argument("--chat", type=Path, help="output folder of ci/w17_chat.py for the same commit")
    args = parser.parse_args()
    # A snapshot file would answer for Git here, as in local_matrix.main.
    require(not (ROOT / ".yuki-source.json").exists(), "a source snapshot cannot stand for a checkout")
    source = source_identity(ROOT)
    require(source["dirty"] is False and source["commit"], "needs the clean checkout the suite ran")
    verified = verify_suite(args.suite, source, *rules_of(ROOT))
    tests = reference(args.collection.read_bytes(), (AUDIT / "source-map.json").read_bytes())
    found, both = list(proofs(args.suite, verified)), {}
    if args.chat:
        both["candidate"], proof = chat(args.chat.resolve(), source)
        found.append(proof)
    results, unfinished = collect(tests, found)
    print(json.dumps(dict(commit=source["commit"], suite_sha256=verified["suite_sha256"], **both, results=results,
                          open=unfinished), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
