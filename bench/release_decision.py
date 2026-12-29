"""Offline CORE-047 evaluation. Run python -m bench.release_decision INDEX OUT CORE EXT DESK."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

AUDIT = Path(__file__).resolve().parents[1] / "docs/taskbook/main/audit"
UPSTREAM = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
OWNERS = {
    "binaries": "CORE-047", "configuration": "CORE-047", "contracts": "EXT-078",
    "parameters": "CORE-047", "data_cut": "CORE-043", "upgrade": "DESK-004",
    "rollback": "CORE-043", "cost": "CORE-046", "continuous_budget": "CORE-060",
    "product_review": "CORE-047",
}


def valid_tuple(candidate):
    return (isinstance(candidate, dict) and candidate.keys() == {"CORE", "EXT", "DESK"}
            and all(isinstance(v, str) and re.fullmatch("[a-f0-9]{40}", v) and v != "0"*40
                    for v in candidate.values()))


def gaps(items, data, candidate):
    rows = data["results"]
    for key, spec in items.items():
        row = rows.get(key, {})
        if (row.get("candidate") != candidate or row.get("upstream") != UPSTREAM
                or row.get("status") != spec["expected"] or row.get("owner") != spec["owner"]
                or ("native_agent" in spec and row.get("native_agent_verified") is not True)):
            yield {"id": key, "owner": spec["owner"], "native_agent": spec.get("native_agent")}


def review(path, data, candidate, unique):
    """Each review covers the exact evidence index inputs for this candidate."""
    if not valid_tuple(candidate) or data["candidate"] != candidate or data["upstream"] != UPSTREAM:
        raise ValueError("candidate mismatch")
    scope = {k: data[k] for k in ("upstream", "candidate", "budget", "collection", "results")}
    scope_hash = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    used = set()
    for kind, owner in OWNERS.items():
        ref = data.get("reviews", {}).get(kind)
        if not ref:
            yield {"id": kind, "owner": owner}
            continue
        name = Path(ref["file"])
        file = (path.parent / name).resolve()
        if name.is_absolute() or not file.is_relative_to(path.parent) or file == path or file in used:
            raise ValueError("invalid review path " + kind)
        used.add(file)
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
            raise ValueError("changed review " + kind)
        receipt = json.loads(raw, object_pairs_hook=unique)
        if (receipt["scope_sha256"] != scope_hash or receipt["candidate"] != candidate
                or receipt["kind"] != kind or receipt["owner"] != owner
                or receipt["upstream"] != UPSTREAM or receipt["status"] != "passed"
                or receipt["unresolved"] != [] or not receipt["observations"]):
            yield {"id": kind, "owner": owner}


def evaluate(index, candidate):
    sys.path.insert(0, str(AUDIT))
    from check_results import check_files, inspect, read, required, unique
    check_files()
    items = required()
    if len(items) != 7912 or read("source-map")["items"] != items:
        raise ValueError("ledger drift")
    raw = index.read_bytes()
    data = json.loads(raw, object_pairs_hook=unique)
    missing = list(gaps(items, data, candidate))
    missing.extend(review(index, data, candidate, unique))
    try:
        inspect(index, items)
    except (ValueError, KeyError, OSError, TypeError) as error:
        missing.append({"id": "evidence", "owner": "CORE-047", "error": str(error)})
    if raw != index.read_bytes():
        raise ValueError("index changed during audit")
    return {"candidate": candidate, "upstream": UPSTREAM, "index_sha256": hashlib.sha256(raw).hexdigest(),
            "missing": missing, "switch_recommended": not missing, "deployed": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("commits", nargs=3)
    args = parser.parse_args()
    candidate = dict(zip(("CORE", "EXT", "DESK"), args.commits))
    args.out.mkdir(parents=True, exist_ok=False)
    try:
        result = evaluate(args.index.resolve(), candidate)
    except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
        result = {"switch_recommended": False, "deployed": False, "candidate": candidate,
                  "missing": [{"id": "index", "owner": "CORE-047", "error": str(error)}]}
    verdict = {"candidate": candidate, "switch_recommended": result["switch_recommended"],
               "missing": result["missing"]}
    public = {k: v for k, v in verdict.items() if k != "missing"}
    public["pending"] = [{k: v for k, v in row.items() if k in ("id", "owner")} for row in result["missing"]]
    for name, body in [("public-feature-results", public), ("full-feature-verdict", verdict),
                       ("release-decision", result)]:
        with (args.out / (name + ".json")).open("x", encoding="utf-8") as stream:
            json.dump(body, stream, sort_keys=True, indent=2)
            stream.write("\n")
    return int(not result["switch_recommended"])


if __name__ == "__main__":
    sys.exit(main())
