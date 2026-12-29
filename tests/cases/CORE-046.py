"""Measure the isolated Rust QQ slice and exercise the cross-repository cost gate."""

from copy import deepcopy
import json
import os

from bench.compare import trial_schedule
from bench.main_slice import MAIN, OBSERVATIONS, tool_delta
from bench.native_arrivals import freeze, pack, sha
from bench.rust_slice import run as replay
from bench.tco import ARMS, CONTRACT, KEYS, REPOS, reconcile, report
from tests.harness.cargo_target import cargo_binary


def controls(ctx, contract):
    # Generated only in the temporary case directory. Never publish these
    # successful predicate controls as actual candidate measurements.
    candidate = {repo: str(i) * 40 for i, repo in enumerate(REPOS, 1)}
    sample = {field: ["part-1", "part-2"] for field in OBSERVATIONS}
    sample.update(status="delivered", authorized=True, settled=True, latency_seconds=1,
                  resources={repo: dict(cpu_millis=12, peak_rss_bytes=80, storage_bytes=40)
                             for repo in REPOS},
                  external_requests=2,
                  requests=[dict(attempt=str(i), input=5, output=i, price_source="actual",
                                 currency="CNY", micros=i) for i in (0, 3)])
    arms = {label: dict(group="chat", arm=label, candidate=candidate.copy(), mode="measured",
                        baseline=MAIN, inputs="fixed", clock=1, faults=["partial"], budget=30,
                        capabilities=["chat"], tools=tool_delta(contract, {})["expected"],
                        samples={key: deepcopy(sample) for key in KEYS}) for label in ARMS}
    arms["B1"].update(diff_count=1, diff_sha256="f" * 64)
    index = {"candidate": candidate, "upstream": MAIN, "currency": "CNY", "groups": {"chat": {}}}
    for label, arm in arms.items():
        path = ctx.working / (label + ".json")
        raw = pack(arm)
        path.write_bytes(raw)
        index["groups"]["chat"][label] = dict(file=path.name, sha256=sha(raw))
    path = ctx.working / "index.json"
    path.write_bytes(pack(index))
    complete = report(path)
    ctx.equal("matched controls reconcile all cold and warm charges",
              complete["cost_difference_micros"], {"chat": dict.fromkeys(KEYS, 0)})
    (ctx.working / "C1.json").write_bytes(b"{}")
    ctx.rejects("changed arm receipts invalidate the bundle", ValueError, lambda: report(path))

    def altered(change):
        supplied = deepcopy(arms)
        arm = supplied["C1"]
        row = arm["samples"][KEYS[0]]
        row["latency_seconds"] = 0.001
        change(arm, row)
        result = reconcile(candidate, "CNY", {"chat": supplied}, contract)
        ctx.check("one invalid sample blocks the entire comparison",
                  bool(result["gaps"]) and not result["comparison_allowed"]
                  and result["cost_difference_micros"] is None and result["latency_difference_seconds"] is None)
        return result["measurements"]["chat"]["C1"][KEYS[0]]

    for status in ("failed", "simulated", "legacy_fallback", "paid_skipped", "platform_skipped", "retired"):
        row = altered(lambda arm, r: r.update(status=status))
        ctx.equal("noncomparable samples retain their own outcome", row["status"], status)
    altered(lambda arm, r: arm["candidate"].update(DESK="a" * 40))
    altered(lambda arm, r: arm["samples"].pop(KEYS[-1]))
    altered(lambda arm, r: r["delivery"].pop())
    altered(lambda arm, r: r.update(settled=False))
    altered(lambda arm, r: r.update(authorized=False))
    altered(lambda arm, r: r["resources"].pop("EXT"))
    altered(lambda arm, r: r["requests"][1].update(attempt="0"))
    missing_call = altered(lambda arm, r: r.update(external_requests=3))
    ctx.equal("an unreported attempt is an unknown price",
              (missing_call["external_requests"], missing_call["attempt_receipts"], missing_call["unknown_prices"]),
              (3, 2, 1))
    altered(lambda arm, r: r["requests"][1].update(currency="USD"))
    partial = altered(lambda arm, r: r["requests"][1].pop("input"))
    ctx.equal("missing input leaves partial usage coverage visible",
              partial["usage"]["input"], {"reported": 1, "known_sum": 5})
    estimate = altered(lambda arm, r: r["requests"][1].update(price_source="estimate"))
    ctx.equal("estimates stay outside actual spend",
              (estimate["estimated_micros"], estimate["actual_micros"], estimate["total_micros"]),
              (3, 0, None))
    missing = altered(lambda arm, r: r["requests"][1].update(micros=""))
    ctx.equal("blank price cannot erase an unknown charge",
              (missing["unknown_prices"], missing["actual_micros"], missing["total_micros"]),
              (1, 0, None))


def run(ctx):
    contract = json.loads(CONTRACT.read_bytes())
    controls(ctx, contract)
    binary = cargo_binary(ctx.root)
    observations = []
    for n, warmup in enumerate((0, 1, 1, 0)):
        phase = "warm" if warmup else "cold"
        name = f"{n}-{phase}"
        frames = ctx.working / (name + ".jsonl")
        digest = freeze(frames, trial_schedule(1, warmup))
        proof = ctx.output / name
        before = os.times()
        run_data = replay(binary, ctx.working / name, proof, frames, digest, 1, warmup)
        after = os.times()
        if not n:
            ctx.write("sqlite-build.json", run_data["sqlite"])
        arrivals = [json.loads(line) for line in (proof / "arrivals.jsonl").read_bytes().splitlines()]
        measured = [row for row in arrivals if not row["warmup"]]
        ctx.equal("exactly one measured arrival after the requested warmup",
                  (len(arrivals), len(measured)), (1 + warmup, 1))
        arrival = measured[0]
        wire = run_data["wire_timings"][-1]
        ctx.equal("one committed delivery after two loopback requests",
                  (wire["input"], len(wire["wire"]), len(arrival["gateway"]),
                   run_data["decision"]["external_effects_equal"]),
                  (arrival["input"], 2, 1, True))
        observations.append({
            "phase": phase, "case": arrival["input"], "capability": "QQ chat send",
            "status": "simulated", "evidence": name, "frames_sha256": digest,
            "latency_seconds": arrival["seconds"], "startup_seconds": run_data["process_start_seconds"],
            "child_cpu_seconds_including_setup_and_warmup": (
                after.children_user - before.children_user + after.children_system - before.children_system
            ),
            "storage_bytes_including_warmup": json.loads((proof / "storage.json").read_bytes()),
            "delivered_parts": len(arrival["gateway"]), "loopback_model_requests": len(wire["wire"]),
            "external_requests": 0, "actual_micros": None, "usage": None,
        })
    result = reconcile({}, "", {}, contract)
    ctx.check("offline measurements cannot establish cross repository savings",
              not result["comparison_allowed"] and result["cost_difference_micros"] is None)
    result.update(binary_sha256=sha(binary.read_bytes()), paid_calls=0,
                  offline_rust_replay=observations, upstream_measurements=None)
    return result
