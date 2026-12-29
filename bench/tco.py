"""Reconcile main-slice A1/B1/C1 receipts offline with python -m bench.tco INDEX.

INDEX pins upstream, candidate (CORE, EXT, DESK), currency and a groups map.
Each capability group maps arm names to {file, sha256} relative to INDEX.
Each file is a bench.main_slice arm plus candidate, group and arm. A sample
records status, resources by repository, and requests in physical attempt order.
Prices are integer millionths in the reported currency, never current tariffs.
"""

import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import re

from bench.main_slice import MAIN, SCENARIOS, qualify
from bench.native_arrivals import sha

REPOS = ("CORE", "EXT", "DESK")
ARMS = ("A1", "B1", "C1")
KEYS = tuple(f"{phase}/{case}" for phase in ("cold", "warm") for case in SCENARIOS)
CONTRACT = Path(__file__).resolve().parents[1] / "src/tools/contract-42.json"


def integer(n):
    return type(n) is int and n >= 0


def account(sample, currency):
    """Retain per-field coverage, even for a failed or partially priced turn."""
    calls = sample.get("requests")
    known = isinstance(calls, list) and all(isinstance(r, dict) for r in calls)
    calls = calls if known else []
    counters = {}
    for field in ("input", "output", "cache", "reasoning"):
        values = [r[field] for r in calls if integer(r.get(field))]
        counters[field] = {"reported": len(values), "known_sum": sum(values) if values else None}
    prices = {"actual": [], "estimate": []}
    for request in calls:
        kind = request.get("price_source")
        if (kind in prices and request.get("currency") == currency
                and integer(request.get("micros"))):
            prices[kind].append(request["micros"])
    delivery = sample.get("delivery")
    declared = sample.get("external_requests")
    declared = declared if integer(declared) else None
    ids = [r.get("attempt") for r in calls]
    complete = (known and bool(ids) and all(isinstance(i, str) and i for i in ids)
                and len(ids) == len(set(ids)) and len(ids) == declared)
    return {
        "status": sample.get("status", "missing"),
        "latency_seconds": sample.get("latency_seconds"),
        "resources": sample.get("resources"),
        "delivered_parts": len(delivery) if isinstance(delivery, list) else None,
        "external_requests": declared,
        "attempt_receipts": len(calls) if known else None,
        "attempts_complete": complete,
        "usage": counters,
        "actual_micros": sum(prices["actual"]) if prices["actual"] else None,
        "estimated_micros": sum(prices["estimate"]) if prices["estimate"] else None,
        "unknown_prices": (max(declared, len(calls)) - sum(map(len, prices.values()))
                           if declared is not None and known else None),
        "total_micros": sum(prices["actual"]) if complete and len(prices["actual"]) == len(calls) else None,
    }


def reconcile(candidate, currency, groups, contract):
    gaps, rows, outcomes = [], {}, Counter()
    if (set(candidate) != set(REPOS) or any(not re.fullmatch("[0-9a-f]{40}", value)
            or value == "0" * 40 for value in candidate.values())):
        gaps.append(["candidate_tuple"])
    if not re.fullmatch("[A-Z]{3}", currency):
        gaps.append(["currency"])
    if not groups:
        gaps.append(["missing_cross_repository_measurements"])
    for group, supplied in groups.items():
        arms = deepcopy(supplied)
        if not group or set(arms) != set(ARMS):
            gaps.append([group, "arm_set"])
        rows[group] = {}
        for label, arm in arms.items():
            if (arm.get("candidate") != candidate or arm.get("group") != group
                    or arm.get("arm") != label):
                gaps.append([group, label, "identity"])
            if not isinstance(arm.get("capabilities"), list) or group not in arm["capabilities"]:
                gaps.append([group, label, "capability"])
            if label == "B1" and not re.fullmatch("(?!0{64})[0-9a-f]{64}", arm.get("diff_sha256", "")):
                gaps.append([group, label, "diff_sha256"])
            samples = arm.get("samples", {})
            if set(samples) != set(KEYS):
                gaps.append([group, label, "sample_set"])
            rows[group][label] = {}
            for key, sample in samples.items():
                row = account(sample, currency)
                rows[group][label][key] = row
                outcomes[row["status"]] += 1
                if row["status"] != "delivered" or not row["delivered_parts"]:
                    gaps.append([group, label, key, row["status"]])
                resources = row["resources"]
                if (not isinstance(resources, dict) or set(resources) != set(REPOS)
                        or not all(isinstance(r, dict) and integer(r.get(field))
                                    for r in resources.values()
                                    for field in ("cpu_millis", "peak_rss_bytes", "storage_bytes"))):
                    gaps.append([group, label, key, "resource_coverage"])
                # Ignore caller-provided totals. A cache-only attempt cannot fill
                # the missing input/output of a distinct failed request.
                sample["cost"] = row["total_micros"]
                sample["usage"] = None
                if row["attempts_complete"] and all(
                    row["usage"][f]["reported"] == row["external_requests"]
                    for f in ("input", "output")
                ):
                    sample["usage"] = sum(row["usage"][f]["known_sum"] for f in ("input", "output"))
        gaps.extend([group, *gap] for gap in qualify(arms, contract)["gaps"])
    result = dict(upstream=MAIN, candidate=candidate, currency=currency, measurements=rows,
                  outcomes=dict(outcomes), gaps=gaps, comparison_allowed=not gaps,
                  cost_difference_micros=None, latency_difference_seconds=None)
    if not gaps:
        result["cost_difference_micros"] = {
            group: {key: arms["C1"][key]["total_micros"] - arms["A1"][key]["total_micros"]
                    for key in KEYS}
            for group, arms in rows.items()
        }
        result["latency_difference_seconds"] = {
            group: {key: arms["C1"][key]["latency_seconds"] - arms["A1"][key]["latency_seconds"]
                    for key in KEYS}
            for group, arms in rows.items()
        }
    return result


def unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate TCO field: " + key)
        obj[key] = value
    return obj


def report(path):
    raw = path.read_bytes()
    index = json.loads(raw, object_pairs_hook=unique)
    if index["upstream"] != MAIN:
        raise ValueError("wrong upstream for TCO")
    groups = {}
    root = path.resolve().parent
    for group, refs in index["groups"].items():
        groups[group] = {}
        for label, ref in refs.items():
            item = (root / ref["file"]).resolve()
            if Path(ref["file"]).is_absolute() or not item.is_relative_to(root):
                raise ValueError("receipt outside TCO bundle")
            data = item.read_bytes()
            if sha(data) != ref["sha256"]:
                raise ValueError("TCO receipt changed")
            groups[group][label] = json.loads(data, object_pairs_hook=unique)
    result = reconcile(index["candidate"], index["currency"], groups, json.loads(CONTRACT.read_bytes()))
    result.update(index_sha256=sha(raw), receipts=index["groups"])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    decision = report(parser.parse_args().index)
    print(json.dumps(decision, ensure_ascii=False, indent=2, allow_nan=False))
    raise SystemExit(0 if decision["comparison_allowed"] else 1)
