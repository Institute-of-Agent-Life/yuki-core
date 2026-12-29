"""Gate timing comparisons on main receipts, independently of historical v4 replay."""
import math
from bench.native_arrivals import pack, sha

MAIN = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
SCENARIOS = ("automatic_continuation", "wake_first_request", "full_prefix")
OBSERVATIONS = ("visible", "permissions", "state", "delivery", "receipts", "memory", "routing")


def tool_delta(contract, observed):
    if contract["source"] != "YuanYeYouTao/Yuki@" + MAIN:
        raise ValueError("wrong functional baseline")
    expected = {row["name"]: sha(pack({"type": "function", "function": {
        k: row[k] for k in ("name", "description", "parameters")
    }})) for row in contract["tools"]}
    if len(expected) != len(contract["tools"]) or len(expected) != 29:
        raise ValueError("incomplete main declarations")
    return {
        "missing": sorted(expected.keys() - observed.keys()),
        "unexpected": sorted(observed.keys() - expected.keys()),
        "changed": sorted(k for k in expected.keys() & observed.keys() if expected[k] != observed[k]),
        "expected": expected,
    }


def qualify(arms, contract):
    gaps = []
    reference = arms.get("A1", {})
    for label in ("A1", "B1", "C1"):
        arm = arms.get(label)
        if arm is None:
            gaps.append([label, "missing_arm"])
            continue
        if arm.get("baseline") != MAIN or arm.get("mode") != "measured":
            gaps.append([label, "not_current_measurement"])
        if label == "B1" and (arm.get("diff_count") != 1 or not arm.get("diff_sha256")):
            gaps.append([label, "unproved_single_change"])
        for field in ("inputs", "clock", "faults", "budget", "capabilities"):
            if arm.get(field) is None or arm[field] != reference.get(field):
                gaps.append([label, field])
        diff = tool_delta(contract, arm.get("tools", {}))
        if any(diff[k] for k in ("missing", "unexpected", "changed")):
            gaps.append([label, "tool_contract"])
        for phase in ("cold", "warm"):
            for scenario in SCENARIOS:
                key = phase + "/" + scenario
                sample = arm.get("samples", {}).get(key, {})
                base = reference.get("samples", {}).get(key, {})
                if not sample:
                    gaps.append([label, key, "missing_sample"])
                    continue
                for field in OBSERVATIONS:
                    if sample.get(field) is None or sample[field] != base.get(field):
                        gaps.append([label, key, field])
                if not sample.get("receipts") or not sample.get("delivery"):
                    gaps.append([label, key, "missing_receipt"])
                for field in ("authorized", "settled"):
                    if sample.get(field) is not True:
                        gaps.append([label, key, field])
                for field in ("usage", "cost", "latency_seconds"):
                    value = sample.get(field)
                    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                        gaps.append([label, key, field])
    return {"baseline": MAIN, "gaps": gaps, "timing_comparison_allowed": not gaps}
