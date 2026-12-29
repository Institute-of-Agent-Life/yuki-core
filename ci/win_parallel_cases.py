"""Targeted win Docker regression checks, never a full-suite or merge receipt.

python3 -B ci/win_parallel_cases.py CORE-041 CORE-064 CORE-068 CORE-069 --jobs 3 --out artifacts/ci/fresh
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import os
from pathlib import Path
import shlex
import sys
import time
import traceback

import win_docker as win
from win_focus import selected

OUT = Path("/tmp/yuki/out")
# These cases consume the CI binary and use private data directories and loopback
# peers. Never schedule a builder, package consumer or target cleaner in this pool.
SAFE = frozenset("CORE-" + n for n in
                 "022 023 041 042 043 046 054 063 064 066 067 068 069 070 071 072 073 075 076".split())
FIELDS = {"case", "artifact", "timeout_seconds", "builds", "rust", "capabilities"}
STAGE = "win-docker:parallel-cases"
IMPORT = 'import sys; sys.path.insert(0, "ci"); import win_parallel_cases as parallel; '


def selection(cards, jobs):
    registry = json.loads((win.ROOT / "ci/checks.json").read_bytes())["cards"]
    if not 1 <= jobs <= 4:
        raise ValueError("choose between one and four workers")
    for card in selected(cards, registry):
        spec = registry[card]
        if (card not in SAFE or set(spec) != FIELDS or spec["builds"] is not True
                or spec["rust"] is not True or spec["case"] != f"tests/cases/{card}.py"):
            raise ValueError(f"{card} has not been reviewed for parallel reuse")
    return registry


def manifest(root, card):
    return root / card / "ci" / "manifest.json"


def load_anchor(card, digest):
    path = manifest(OUT, card)
    data = path.read_bytes()
    receipt = json.loads(data)
    if (win.digest(data) != digest or receipt["card"] != card or receipt["status"] != "verified"
            or receipt["exit_code"] != 0 or not receipt["source"].get("focused")
            or receipt.get("rust_checks_from") or not receipt["binaries"]):
        raise ValueError("invalid or changed build anchor")
    return path.parent, receipt


def invoke(card, prepared=None):
    import check

    args = argparse.Namespace(card=card, out=manifest(OUT, card).parent, fault=None)
    print("Starting", card, flush=True)
    started = time.monotonic_ns()
    try:
        return check.run_card(args, prepared)
    finally:
        interval = {"start_ns": started, "end_ns": time.monotonic_ns(), "pid": os.getpid()}
        (args.out.parent / "interval.json").write_text(json.dumps(interval) + "\n")


def worker(card, anchor, digest):
    # Launched only by the holder's budget.execute. Refuse to fall back to an
    # independent build or slot if the inherited generation is missing.
    win.container_runner()
    selection([anchor, card], 1)
    sys.path.insert(0, str(win.ROOT / "ci/v4"))
    import budget

    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots(), "win")
    budget.held_by(cfg["lock"], os.environ["YUKI_V4_LEASE"], policy)
    return invoke(card, load_anchor(anchor, digest))


def peak(rows):
    # These windows cover check.run_card inside each worker, not queue residence
    # or the number of requested threads. End events precede starts at a tie.
    events = []
    for row in rows:
        if "start_ns" in row:
            events.extend(((row["start_ns"], 1), (row["end_ns"], -1)))
    active = highest = 0
    for _, change in sorted(events):
        active += change
        highest = max(highest, active)
    return highest


def result(card, code, anchor=None):
    path = manifest(OUT, card)
    row = {"exit_code": code, "passed": False}
    if path.is_file():
        data = path.read_bytes()
        receipt = json.loads(data)
        row.update(manifest_sha256=win.digest(data), status=receipt["status"])
        row["passed"] = (code == receipt["exit_code"] == 0 and receipt["card"] == card
                         and receipt["status"] == "verified" and receipt["build_slot"]["slot"] == "inherited"
                         and receipt.get("rust_checks_from") == anchor)
    interval = path.parent.parent / "interval.json"
    if interval.is_file():
        row.update(json.loads(interval.read_bytes()))
    else:
        row["passed"] = False
    return row


def guest(jobs, *cards):
    import check

    jobs = int(jobs)
    registry = selection(cards, jobs)
    runner = win.container_runner()
    os.environ["YUKI_V4_HOST"] = "win"
    OUT.mkdir(exist_ok=False)
    anchor = next((c for c in ("CORE-041", "CORE-042", "CORE-054") if c in cards), cards[0])
    others = [card for card in cards if card != anchor]
    others.sort(key=lambda card: -registry[card]["timeout_seconds"])
    rows = {}
    summary = OUT / "parallel-cases.json"
    with check.build_slot("parallel-cases") as (_, guard):
        import budget

        if guard is None:
            raise RuntimeError("the parallel runner must hold its own win slot")
        lease, cfg, policy = guard

        def dispatch(card):
            # Each child owns an OS process group in the same live lease. Its
            # timeout kills the entire group, including any remaining services.
            # The case harness creates its own yc-* directory under the controlled
            # TMPDIR. Keep the same path depth as the full suite for receipt checks.
            env = dict(os.environ)
            child = budget.execute(
                [sys.executable, "-B", "-c", IMPORT + "sys.exit(parallel.worker(*sys.argv[1:]))",
                 card, anchor, rows[anchor]["manifest_sha256"]],
                env=env, cwd=win.ROOT, timeout=registry[card]["timeout_seconds"] + 120,
            )
            return result(card, child.returncode, anchor)

        def run():
            try:
                rows[anchor] = result(anchor, invoke(anchor))
                if not rows[anchor]["passed"]:
                    raise RuntimeError("unverified anchor, skipping dependent cases")
                digest = rows[anchor]["manifest_sha256"]
                load_anchor(anchor, digest)
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    active = {pool.submit(dispatch, card): card for card in others}
                    for future in as_completed(active):
                        card = active[future]
                        try:
                            rows[card] = future.result()
                        except Exception as error:
                            rows[card] = {"passed": False, "failure": type(error).__name__}
                            traceback.print_exc()
                _, receipt = load_anchor(anchor, digest)
                check.verify(check.target_dir(check.rust_environment()), receipt["binaries"], "parallel reuse")
                if not all(row["passed"] for row in rows.values()):
                    raise RuntimeError("one or more targeted cards failed")
            finally:
                report = dict(scope="targeted-only", anchor=anchor, requested_jobs=jobs,
                              peak_concurrent_card_checks=peak(rows.values()), cards=rows,
                              not_run=[c for c in cards if c not in rows])
                summary.write_text(json.dumps(report, indent=2) + "\n")

        def save(record):
            record["runner"] = runner
            record["parallel_sha256"] = win.digest(summary.read_bytes()) if summary.exists() else None
            record["validation"] = budget.validate(record, policy)
            (OUT / "k16-stage.json").write_text(json.dumps(record, indent=2) + "\n")

        stage = budget.stage(STAGE, run, lambda: budget.observe_host(cfg), policy,
                             lease=lease, reclaim=lease.reclaim, switch=lease.reclaim_inactive,
                             cleanup=lambda: budget.empty(Path(os.environ["TMPDIR"])), save=save)
        print(json.dumps({"status": stage["status"], "peak_bytes": stage["peak_observed"],
                          "peak_concurrent_card_checks": peak(rows.values()),
                          "problems": stage["problems"], "validation": stage["validation"]}), flush=True)
        return int(stage["status"] != "pass" or stage["over_h"] or bool(stage["validation"])
                   or not stage["parallel_sha256"] or set(rows) != set(cards))


def validate_return(out, cards, image, source):
    stage = json.loads((out / "k16-stage.json").read_bytes())
    data = (out / "parallel-cases.json").read_bytes()
    report = json.loads(data)
    if (stage["stage"] != STAGE or stage["runner"] != image or stage["status"] != "pass"
            or stage["over_h"] or stage["validation"] or stage["parallel_sha256"] != win.digest(data)
            or report["not_run"] or set(report["cards"]) != set(cards)
            or report["peak_concurrent_card_checks"] != peak(report["cards"].values())):
        raise ValueError("incomplete parallel regression evidence")
    for card, row in report["cards"].items():
        data = manifest(out, card).read_bytes()
        receipt = json.loads(data)
        if (not row["passed"] or row["manifest_sha256"] != win.digest(data)
                or receipt["source"] != source or receipt["status"] != "verified" or receipt["card"] != card):
            raise ValueError("invalid returned evidence for " + card)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("cards", nargs="+")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    selection(args.cards, args.jobs)
    out = args.out.resolve()
    with win.Journal(win.HISTORY) as history, io.BytesIO() as buf:
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        source = win.snapshot(win.ROOT, buf, focused=True)
        if (source["files"][win.RECIPE] != image["recipe_sha256"]
                or source["files"].get("ci/win_parallel_cases.py") != win.digest(Path(__file__).read_bytes())):
            raise ValueError("runner or recipe differs from snapshot")
        command = win.RUN.split("code=0", 1)[0] + (
            "python3 -B -m unittest discover -s ci -p test_check.py >&2\n"
            "python3 -B -m unittest discover -s ci -p test_win_docker.py >&2\n"
            "python3 -B -c " + shlex.quote(IMPORT + "sys.exit(parallel.guest(*sys.argv[1:]))")
            + " " + shlex.join([str(args.jobs), *args.cards]))
        code = win.run(image, out, buf, history, command=command,
                       stage_name=STAGE + ":" + ",".join(args.cards))
        if not code:
            validate_return(out, args.cards, image, source)
        return code


if __name__ == "__main__":
    sys.exit(main())
