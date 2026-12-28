"""Reject missing, stale and unsupported evidence. This does not certify product behaviour."""
import argparse
import hashlib
import json
import re
from pathlib import Path

from inventory import read, required
from validate import TARGET, check_files, verify


def unique(pairs):
    obj = {}
    for k, v in pairs:
        verify(k not in obj, "duplicate field " + k)
        obj[k] = v
    return obj


def inspect(path, expected):
    path = path.resolve()
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    verify(data["upstream"] == TARGET, "wrong upstream SHA")
    candidate = data["candidate"]
    verify(set(candidate) == {"CORE", "EXT", "DESK"} and
           all(re.fullmatch("[0-9a-f]{40}", v) and v != "0"*40 for v in candidate.values()), "candidate tuple")
    results = data["results"]
    missing, extra = expected.keys() - results.keys(), results.keys() - expected.keys()
    verify(not missing and not extra, f"missing {len(missing)} {sorted(missing)[:8]}, extra {len(extra)} {sorted(extra)[:8]}")
    evidence = {}

    def file_digest(ref):
        name = ref["file"]
        item = (path.parent / name).resolve()
        verify(not Path(name).is_absolute() and item.is_relative_to(path.parent) and item != path and
               item.is_file() and item.stat().st_size > 0, "evidence location " + name)
        if item not in evidence:
            with item.open("rb") as stream:
                evidence[item] = hashlib.file_digest(stream, "sha256").hexdigest()
        verify(ref["sha256"] == evidence[item], "evidence hash " + name)

    budget = data["budget"]
    verify(type(budget["project_peak_bytes"]) is int and 0 < budget["project_peak_bytes"] <= 60_000_000_000 and
           type(budget["slot_peak_bytes"]) is int and
           0 < budget["slot_peak_bytes"] <= min(budget["project_peak_bytes"], 3 * 1024**3) and
           budget["continuous"] is True and budget["hard_enforced"] is True and
           type(budget["max_gap_seconds"]) in (int, float) and 0 < budget["max_gap_seconds"] <= 5, "budget")
    file_digest(budget)
    collection = data["collection"]
    file_digest(collection)
    collected = json.loads((path.parent / collection["file"]).read_text(encoding="utf-8"), object_pairs_hook=unique)
    test_ids = {key for key in expected if re.fullmatch(r"T\d{4}", key)}
    verify(collected["upstream"] == TARGET and collected["nodes"].keys() == test_ids, "collection")
    for k, req in expected.items():
        row = results[k]
        verify(row["candidate"] == candidate and row["upstream"] == TARGET, k + " wrong source")
        verify(row["status"] == req["expected"] and row["owner"] == req["owner"], k + " result/owner")
        file_digest(row)
        if k not in test_ids:
            continue
        nodes = collected["nodes"][k]
        verify(isinstance(nodes, list) and len(nodes) >= (req["minimum_variants"] or 1) and
               all(isinstance(n, str) and n.strip() for n in nodes) and len(nodes) == len(set(nodes))
               and set(row["variants"]) == set(nodes), k + " incomplete parameters")
        if "reference_nodes" in req:
            digests = {hashlib.sha256(node.encode("utf-8")).hexdigest() for node in nodes}
            verify(set(req["reference_nodes"]) <= digests, k + " missing upstream node or wrong parameter")
        if "native_agent" in req:
            verify(row.get("native_agent_verified") is True, k + " native evidence required")
        for node, proof in row["variants"].items():
            verify(proof["status"] == req["expected"], k + " " + node)
            file_digest(proof)
        if k == "T2970":
            verify(row["retirement_indices"] == [10, 12], k + " mixed branches")
    print("Evidence index complete. Review product behaviour and receipts separately.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path, nargs="?")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    check_files()
    expected = required()
    verify(read("source-map")["items"] == expected, "ledger drift")
    if args.list:
        print(json.dumps(expected, ensure_ascii=False, indent=2))
    elif args.file:
        inspect(args.file, expected)
    else:
        parser.error("specify --list or a results JSON file")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise SystemExit(f"REJECTED · {error}")
