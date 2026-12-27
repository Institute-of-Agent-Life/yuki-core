"""Phase 0 capacity guard: one build slot per host, four exact measurements per stage,
H + 1 byte is red for good, the environment stays inside the controlled root, and a
cleanup touches only what an approved plan still describes."""

import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest import mock


def load(root, relative, name):
    spec = importlib.util.spec_from_file_location(name, root / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


def dir_link(path, target):
    try:
        os.symlink(target, path, target_is_directory=True)
    except OSError:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)], check=True, capture_output=True)


def counter(values):
    """A synthetic measurement: each call returns the next value, the last one repeating."""
    state = list(values)

    def measure():
        return state.pop(0) if len(state) > 1 else state[0]
    return measure


def guard_tests(ctx, budget, policy, base):
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    results = {}

    record = budget.stage("h-plus-one", lambda: None, counter([h - 10, h + 1, h - 10, 0]), policy,
                          cleanup=lambda: None, interval=0)
    ctx.equal("an observation of H + 1 byte fails the stage", record["status"], "fail")
    ctx.check("H + 1 stays red after cleanup brings it down", record["over_h"] and record["post_cleanup"] < h)
    ctx.equal("peak is the largest single observation", record["peak_observed"], h + 1)
    results["h_plus_one"] = record

    work, measure = lasting(counter([h, h, h, 0]))
    record = budget.stage("at-h", work, measure, policy, cleanup=lambda: None, interval=0)
    ctx.equal("exactly H passes", record["status"], "pass")

    order = []
    work, measure = lasting(counter([warn + 1, warn - 1000, warn - 1000, 0]))
    record = budget.stage("warning", lambda: (order.append("run"), work()), measure,
                          policy, reclaim=lambda: order.append("reclaim"), cleanup=lambda: None, interval=0)
    ctx.equal("over the warning line, reclaim runs before the stage", order, ["reclaim", "run"])
    ctx.check("the reclaim is recorded", record["reclaimed"] and record["status"] == "pass")
    results["warning"] = record

    record = budget.stage("still-over", lambda: order.append("ran-over"), counter([h + 5, h + 5, h + 5, 0]),
                          policy, reclaim=lambda: None, cleanup=lambda: None, interval=0)
    ctx.check("a stage that starts over H after reclaim does not run",
              record["status"] == "fail" and "ran-over" not in order)
    results["over_cap_start"] = record

    def broken():
        raise OSError("measurement failed")
    calls = iter([h - 100, None])

    def half():
        value = next(calls)
        if value is None:
            raise OSError("post-stage measurement failed")
        return value
    for name, measure in (("no-pre", broken), ("no-post", half)):
        record = budget.stage(name, lambda: None, measure, policy, cleanup=lambda: None, interval=0)
        ctx.check(f"a stage missing a measurement fails ({name})",
                  record["status"] == "fail" and any("missing" in p for p in record["problems"]))
    ctx.check("a complete record validates", budget.validate(results["warning"], policy) == [])
    ctx.check("a record without post_cleanup does not validate",
              budget.validate({k: v for k, v in results["warning"].items() if k != "post_cleanup"}, policy) != [])

    root = base / "controlled"
    root.mkdir()
    env = budget.controlled_env(policy, root)
    ctx.equal("the controlled environment is clean", budget.check_env(env, policy, root), [])
    for name in policy["required_env"]:
        ctx.check("controlled environment sets " + name, name in env)
    escaped = dict(env, UV_CACHE_DIR=str(base / "elsewhere"))
    ctx.check("a cache outside the controlled root is refused",
              any("UV_CACHE_DIR" in p for p in budget.check_env(escaped, policy, root)))
    missing = {k: v for k, v in env.items() if k != "npm_config_cache"}
    ctx.check("a missing npm cache setting is refused",
              any("npm_config_cache" in p for p in budget.check_env(missing, policy, root)))
    temp = dict(env, TMPDIR=str(base / "tmp-outside"), TEMP=str(base / "tmp-outside"), TMP=str(base / "tmp-outside"))
    ctx.check("a temporary directory outside the controlled root is refused",
              budget.check_env(temp, policy, root) != [])
    outside = base / "outside-cache"
    outside.mkdir()
    link = Path(env["PIP_CACHE_DIR"])
    os.rmdir(link)
    dir_link(link, outside)
    ctx.check("a cache that links out of the controlled root is refused",
              any("PIP_CACHE_DIR" in p for p in budget.check_env(env, policy, root)))
    results["environment"] = {"variables": sorted(env), "required": policy["required_env"]}
    return results


HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
import budget
policy = budget.load_policy()
lease = budget.Lease(sys.argv[2], sys.argv[3], policy, {"controlled_root": sys.argv[5], "env_root": sys.argv[5]})
lease.acquire(timeout=0)
lease.open_stage("held-stage")
print("held", flush=True)
time.sleep(float(sys.argv[4]))
lease.release()
"""


def lease_tests(ctx, root, budget, policy, base):
    host_a, host_b = base / "host-a", base / "host-b"
    roots_a = base / "host-a-roots"
    roots_a.mkdir()
    place = {"controlled_root": roots_a, "env_root": roots_a}
    transitions = []
    script = base / "holder.py"
    script.write_text(HOLDER, encoding="utf-8")
    holder = subprocess.Popen([sys.executable, str(script), str(root / "ci/v4"), str(host_a), "core", "60",
                               str(roots_a)], stdout=subprocess.PIPE, text=True)
    try:
        ctx.equal("first build process takes the host slot", holder.stdout.readline().strip(), "held")
        second = budget.Lease(host_a, "extensions", policy)
        ctx.rejects("a second repository waits while the slot is held", budget.Busy, lambda: second.acquire(timeout=1))
        transitions.append({"host": "a", "owner": "extensions", "result": "busy"})
        other = budget.Lease(host_b, "desktop", policy)
        other.acquire(timeout=0)
        ctx.check("another host's slot is independent", True)
        transitions.append({"host": "b", "owner": "desktop", "result": "acquired"})
        other.release()
        (roots_a / "tmp" / "leftover.bin").parent.mkdir(parents=True, exist_ok=True)
        (roots_a / "tmp" / "leftover.bin").write_bytes(b"x" * 4096)
        if os.name == "nt":
            holder.kill()
        else:
            os.kill(holder.pid, signal.SIGKILL)
        holder.wait()
        transitions.append({"host": "a", "owner": "core", "result": "killed"})
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
    third = budget.Lease(host_a, "desktop", policy, place)
    recovery = (third.acquire(timeout=5) or [{}])[0]
    ctx.check("the next owner recovers a killed holder's slot", recovery.get("stale_owner") == "core")
    ctx.check("recovery closes the killed stage as aborted", "held-stage" in recovery.get("aborted_stages", []))
    ctx.check("recovery clears the killed holder's temporary files", not (roots_a / "tmp" / "leftover.bin").exists())
    transitions.append({"host": "a", "owner": "desktop", "result": "recovered", "recovery": recovery})
    third.release()
    fourth = budget.Lease(host_a, "core", policy, place)
    ctx.equal("a released slot is taken without recovery", fourth.acquire(timeout=0), None)
    fourth.release()
    log = [json.loads(line) for line in (host_a / "lease-log.jsonl").read_text(encoding="utf-8").splitlines()]
    ctx.check("every slot transition is logged",
              {"acquired", "released", "busy", "recovered"} <= {entry["event"] for entry in log})
    return transitions


def cleanup_tests(ctx, root, inventory, clean, base):
    work = base / "cleanup"
    repo = work / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text(".cache/\ntarget/\nartifacts/\n.ci-transfer/\n", encoding="utf-8")
    (repo / "src.txt").write_text("source\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    quiet = lambda paths: {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}  # noqa: E731
    (repo / "target/debug").mkdir(parents=True)
    (repo / "target/debug/app.o").write_bytes(b"\1" * 8192)
    receipt = repo / "artifacts/CORE-950/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"kept": true}\n', encoding="utf-8")
    (repo / "artifacts/CORE-950/run/bulk.bin").write_bytes(b"\2" * 8192)
    (repo / ".cache/scratch").mkdir(parents=True)
    (repo / ".cache/scratch/tool.py").write_text("print('only copy')\n", encoding="utf-8")
    (repo / ".cache/scratch/big.log").write_bytes(b"\3" * 8192)
    (repo / ".cache/stale-build/.rustc_info.json").parent.mkdir(parents=True)
    (repo / ".cache/stale-build/.rustc_info.json").write_text("{}", encoding="utf-8")
    (repo / ".cache/stale-build/later.o").write_bytes(b"\4" * 1024)
    worktrees = repo / ".cache/worktrees"
    worktrees.mkdir()
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "clean"), "main")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "turns-dirty"), "main")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "locks-later"), "main")
    git(repo, "worktree", "add", "-q", "-b", "side", str(worktrees / "unmerged"), "main")
    (worktrees / "unmerged/src.txt").write_text("side work\n", encoding="utf-8")
    git(worktrees / "unmerged", "commit", "-q", "-am", "side work")
    (worktrees / "unmerged/notes.md").write_text("untracked note\n", encoding="utf-8")
    (worktrees / "unmerged/.cache").mkdir()
    (worktrees / "unmerged/.cache/ignored-plan.txt").write_text("ignored only copy\n", encoding="utf-8")
    # A clean merged worktree whose only ignored file is a receipt the progress document names.
    git(repo, "worktree", "add", "-q", "--detach", str(repo / ".ci-transfer/with-receipt"), "main")
    (repo / ".ci-transfer/with-receipt/artifacts").mkdir()
    worktree_receipt = repo / ".ci-transfer/with-receipt/artifacts/out.json"
    worktree_receipt.write_bytes(b'{"run": 1}\n')  # bytes: the check below compares this exact digest
    # Two names for one idle log: the group's plan and its recheck must count the file once.
    (repo / ".cache/a.log").write_bytes(b"\7" * 8)
    os.link(repo / ".cache/a.log", repo / ".cache/b.log")
    outside = work / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("not ours\n", encoding="utf-8")
    dir_link(repo / ".cache/escape", outside)
    protected = work / "protected"
    protected.mkdir()
    (protected / "login.db").write_bytes(b"\5" * 1024)
    sha = hashlib.sha256(receipt.read_bytes()).hexdigest()
    roots = [{"path": str(repo), "kind": "git-repo", "receipts": inventory.receipt_refs(
        f"回條 `artifacts/CORE-950/run/receipt.json` SHA-256 `{sha}`。\n"
        f"回條 `.ci-transfer/with-receipt/artifacts/out.json` SHA-256 "
        f"`{hashlib.sha256(worktree_receipt.read_bytes()).hexdigest()}`。")},
             {"path": str(protected), "kind": "protected"}]
    units = inventory.scan(roots, probe=quiet)
    plan = inventory.plan(units)
    host = {"name": "fixture", "repos": {"core": repo}, "controlled_root": work / "controlled",
            "env_root": work / "environment", "protected": [protected], "toolchains": [], "archive": work / "archive"}
    plan_path = work / "plan.json"
    plan_path.write_bytes(json.dumps(plan, indent=2).encode())
    approved = hashlib.sha256(plan_path.read_bytes()).hexdigest()

    ctx.rejects("an unapproved plan is refused", clean.Refused,
                lambda: clean.apply(plan_path, "0" * 64, host, apply=True))
    dry = clean.apply(plan_path, approved, host, apply=False, probe=quiet)
    dry_results = {Path(a["path"]).name: a["result"] for a in dry["actions"]}
    ctx.equal("a worktree held only for a receipt it extracts first passes the recheck",
              dry_results.get("with-receipt"), "would apply")
    busy = clean.apply(plan_path, approved, host, apply=False,
                       probe=lambda paths: {"held": {p: ["pid 1"] for p in paths}, "complete": True})
    ctx.check("a target another process holds is skipped",
              all(a["result"] in ("untouched", "refused") or a.get("reason") == "in use" for a in busy["actions"]))
    blind = clean.apply(plan_path, approved, host, apply=False, probe=lambda paths: {
        "held": {}, "complete": False, "gaps": [{"pid": 7, "uid": 200, "executable": "/usr/bin/tee"}]})
    ctx.check("a process the plan never accepted as uninspectable skips every action",
              all(a["result"] in ("untouched", "refused") or a.get("reason") == "open-file probe incomplete"
                  for a in blind["actions"]))
    ctx.check("a dry run deletes nothing", (repo / "target/debug/app.o").exists() and dry["freed_bytes"] == 0)

    reviews = work / "reviews.json"
    reviews.write_text(json.dumps([
        {"path": str(repo / ".cache/scratch"), "decision": "extract-unrecognized-then-delete",
         "reason": "agent scratch; hand-written files kept in the archive"},
        {"path": str(worktrees / "unmerged"), "decision": "archive-worktree-then-remove",
         "reason": "unmerged side work kept under refs/archive"},
    ], indent=2), encoding="utf-8")
    exact = work / "exact"
    exact.mkdir()
    # A name that is not valid UTF-8 (a raw 0xFF byte on POSIX, a lone surrogate on Windows), and a
    # valid name spelled exactly like its escaped form.
    odd = inventory.portable({"path": str(exact / "x\udcff"), "kind": "cache", "action": "review", "bytes": 0,
                              "reasons": [], "preserve": [], "fingerprint": {"identity": None}})
    literal = odd["path"]
    twins = {"format": 2, "dry_run": True, "actions": [
        odd, {"path": literal, "kind": "cache", "action": "review", "bytes": 0, "reasons": [], "preserve": [],
              "fingerprint": {"identity": None}}]}
    (work / "twins.json").write_text(json.dumps(twins), encoding="utf-8")
    (work / "twins-review.json").write_text(json.dumps([{"path": literal, "decision": "delete",
                                                         "reason": "only the literal name"}]), encoding="utf-8")
    clean.decide(work / "twins.json", work / "twins-review.json", work / "twins-decided.json")
    ctx.equal("one review releases exactly one path, even when two names look alike",
              [a["action"] for a in json.loads((work / "twins-decided.json").read_text(encoding="utf-8"))["actions"]],
              ["review", "delete"])
    ctx.check("a checkout git cannot read is skipped, not a crash",
              isinstance(clean.checkout_changed({"kind": "clone", "action": "delete", "preserve": [],
                                                 "git": {"repo": str(work / "no-repo"), "head": "0" * 40,
                                                         "integration_refs": []}}, work / "no-checkout"), str))
    for kept, why in ((protected, "a protected root"), (repo / ".git", "git metadata")):
        release = work / ("release-" + kept.name + ".json")
        release.write_text(json.dumps([{"path": str(kept), "decision": "delete", "reason": "try to release it"}]),
                           encoding="utf-8")
        ctx.rejects("a review cannot release " + why, clean.Refused,
                    lambda: clean.decide(plan_path, release, work / "never.json"))
    decided_path = work / "plan-decided.json"
    clean.decide(plan_path, reviews, decided_path)
    decided_sha = hashlib.sha256(decided_path.read_bytes()).hexdigest()
    ctx.rejects("the reviewed plan needs its own approval", clean.Refused,
                lambda: clean.apply(decided_path, approved, host, apply=True))

    # Changes after planning: a file lands in an idle build cache and a clean worktree is edited.
    time.sleep(0.01)
    (repo / ".cache/stale-build/new-after-plan.o").write_bytes(b"\6" * 512)
    (worktrees / "turns-dirty/src.txt").write_text("edited after the plan\n", encoding="utf-8")
    git(repo, "worktree", "lock", str(worktrees / "locks-later"))
    report = clean.apply(decided_path, decided_sha, host, apply=True, probe=quiet)
    outcome = {Path(a["path"]).name: a for a in report["actions"]}
    ctx.check("idle build output is deleted", not (repo / "target").exists())
    loose_logs = outcome.get("*", {})
    ctx.check("two names for one idle log pass the recheck and free the bytes the plan counted",
              loose_logs.get("result") == "applied" and not (repo / ".cache/a.log").exists()
              and loose_logs.get("freed_bytes") == next(a["bytes"] for a in json.loads(decided_path.read_text(
                  encoding="utf-8"))["actions"] if Path(a["path"]).name == "*"))
    archive = host["archive"] / decided_sha[:16]
    ctx.check("a worktree's named receipt is archived with its digest before git removes it",
              not (repo / ".ci-transfer/with-receipt").exists() and hashlib.sha256(
                  (archive / "repo/.ci-transfer/with-receipt/artifacts/out.json").read_bytes()).hexdigest()
              == hashlib.sha256(b'{"run": 1}\n').hexdigest()
              if (archive / "repo/.ci-transfer/with-receipt/artifacts/out.json").is_file() else False)
    ctx.check("the receipt is extracted with its digest before the rest is deleted",
              not (repo / "artifacts/CORE-950").exists() and hashlib.sha256(
                  (archive / "repo/artifacts/CORE-950/run/receipt.json").read_bytes()).hexdigest() == sha)
    ctx.check("hand-written scratch files reach the archive before deletion",
              not (repo / ".cache/scratch").exists() and (archive / "repo/.cache/scratch/tool.py").is_file())
    ctx.check("a directory that changed after planning is skipped",
              (repo / ".cache/stale-build/new-after-plan.o").exists()
              and outcome["stale-build"]["result"] == "skipped")
    ctx.check("a worktree that turned dirty is skipped, never forced",
              (worktrees / "turns-dirty/src.txt").exists() and outcome["turns-dirty"]["result"] == "skipped")
    ctx.check("a clean merged worktree is removed through git", not (worktrees / "clean").exists())
    ctx.check("a worktree locked after planning is skipped",
              (worktrees / "locks-later").exists() and outcome["locks-later"]["result"] == "skipped")
    archived = subprocess.run(["git", "-C", str(repo), "show", outcome["unmerged"].get("archive_ref", "-") + ":notes.md"],
                              capture_output=True, text=True)
    ctx.check("an unmerged worktree is archived under a ref before removal",
              not (worktrees / "unmerged").exists() and archived.stdout == "untracked note\n")
    ctx.equal("an archived worktree's ignored hand-written file reaches the archive first",
              (archive / "repo/.cache/worktrees/unmerged/.cache/ignored-plan.txt").read_text(encoding="utf-8")
              if (archive / "repo/.cache/worktrees/unmerged/.cache/ignored-plan.txt").is_file() else None,
              "ignored only copy\n")
    ctx.check("the linked directory outside the repository is untouched", (outside / "precious.txt").is_file())
    ctx.check("the protected root is untouched", (protected / "login.db").is_file())
    ctx.check("tracked source is untouched", (repo / "src.txt").read_text(encoding="utf-8") == "source\n")

    forged = json.loads(decided_path.read_text(encoding="utf-8"))
    forged["actions"].append({"path": str(protected / "login.db"), "kind": "cache", "action": "delete",
                              "bytes": 1024, "reasons": [], "preserve": [],
                              "fingerprint": {"files": 1, "logical_bytes": 1024, "newest_mtime_ns": 0}})
    forged["actions"].append({"path": str(outside), "kind": "cache", "action": "delete", "bytes": 9,
                              "reasons": [], "preserve": [],
                              "fingerprint": {"files": 1, "logical_bytes": 9, "newest_mtime_ns": 0}})
    forged_path = work / "plan-forged.json"
    forged_path.write_bytes(json.dumps(forged).encode())
    forged_report = clean.apply(forged_path, hashlib.sha256(forged_path.read_bytes()).hexdigest(), host, apply=True,
                                probe=quiet)
    refused = {Path(a["path"]).name: a["result"] for a in forged_report["actions"]}
    ctx.check("even an approved plan cannot delete inside a protected root",
              refused.get("login.db") == "refused" and (protected / "login.db").is_file())
    ctx.check("even an approved plan cannot delete outside the host roots",
              refused.get("outside") == "refused" and (outside / "precious.txt").is_file())
    return {"approved_plan_sha256": decided_sha, "actions": report["actions"], "freed_bytes": report["freed_bytes"]}


def quiet(paths):
    """An open-file probe that sees every process and finds nothing open."""
    return {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}


def small_repo(path, progress=None):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / ".gitignore").write_text(".cache/\ntarget/\nartifacts/\n.ci-transfer/\n", encoding="utf-8")
    (path / "src.txt").write_text("source\n", encoding="utf-8")
    if progress is not None:
        (path / "docs").mkdir()
        (path / "docs/implementation-progress.md").write_text(progress, encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "base")
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    return path


def fixture_host(work, repo):
    return {"name": "fixture", "repos": {"core": repo}, "controlled_root": work / "controlled",
            "env_root": work / "environment", "protected": [], "toolchains": [], "archive": work / "archive"}


def approve(path, plan):
    path.write_bytes(json.dumps(plan, indent=2).encode())
    return hashlib.sha256(path.read_bytes()).hexdigest()


def outcomes(report):
    return {Path(a["path"]).name: a for a in report["actions"]}


def decision_tests(ctx, inventory, clean, base):
    """A decision must fit its unit: its kind, the receipts the plan preserves, and an identity that
    can be verified."""
    repo = small_repo(base / "repo")
    receipt = repo / "artifacts/CORE-970/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"r": 1}\n', encoding="utf-8")
    (repo / "artifacts/CORE-970/run/bulk.bin").write_bytes(b"\1" * 64)
    (repo / "artifacts/CORE-971").mkdir()
    (repo / "artifacts/CORE-971/data.bin").write_bytes(b"\2" * 64)
    digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
    roots = [{"path": str(repo), "kind": "git-repo",
              "receipts": inventory.receipt_refs(f"`artifacts/CORE-970/run/receipt.json` SHA-256 `{digest}`")}]
    plan_path = base / "plan.json"
    approve(plan_path, inventory.plan(inventory.scan(roots, probe=quiet)))
    host = fixture_host(base, repo)

    def decide(name, path, decision, plan=plan_path):
        reviews = base / (name + "-reviews.json")
        reviews.write_text(json.dumps([{"path": str(path), "decision": decision, "reason": "fixture"}]),
                           encoding="utf-8")
        return lambda: clean.decide(plan, reviews, base / (name + "-decided.json"))
    ctx.rejects("a review cannot archive a unit that is not a worktree as one", clean.Refused,
                decide("as-worktree", repo / "artifacts/CORE-971", "archive-worktree-then-remove"))
    ctx.rejects("a review cannot plainly delete a unit whose receipts the plan preserves", clean.Refused,
                decide("drop-receipt", repo / "artifacts/CORE-970", "delete"))

    forged = json.loads(plan_path.read_text(encoding="utf-8"))
    for action in forged["actions"]:
        action["action"] = {"CORE-971": "archive-worktree-then-remove", "CORE-970": "delete"}.get(
            Path(action["path"]).name, action["action"])
    forged_path = base / "forged.json"
    report = outcomes(clean.apply(forged_path, approve(forged_path, forged), host, apply=True, probe=quiet))
    ctx.check("apply refuses a decision that does not fit the unit's kind, even in an approved plan",
              report["CORE-971"]["result"] == "refused" and (repo / "artifacts/CORE-971/data.bin").exists())
    ctx.check("apply refuses to delete a unit without extracting the receipts its plan preserves",
              report["CORE-970"]["result"] == "refused" and receipt.exists())

    (repo / ".cache/blind").mkdir(parents=True)
    (repo / ".cache/blind/a.log").write_text("log\n", encoding="utf-8")
    blind_path = base / "blind.json"
    with mock.patch.object(inventory, "identity", return_value=None):  # as when Windows cannot read ChangeTime
        approve(blind_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))
        decide("blind", repo / ".cache/blind", "delete", blind_path)()
        decided = base / "blind-decided.json"
        report = outcomes(clean.apply(decided, hashlib.sha256(decided.read_bytes()).hexdigest(), host, probe=quiet))
    ctx.check("an action whose identity cannot be verified is skipped, whatever the review decided",
              report["blind"]["result"] == "skipped" and "identity" in report["blind"].get("reason", ""))

def norm(path):
    """Parents resolved, last component kept."""
    path = Path(path)
    return path.parent.resolve() / path.name

def file_bytes(path):
    """The bytes one file holds on disk, as the inventory counts them."""
    info = os.lstat(path)
    blocks = getattr(info, "st_blocks", None)
    return max(info.st_size, blocks * 512 if blocks is not None else info.st_size)


def freed_tests(ctx, inventory, clean, base):
    """A file with several names is freed only when the last of its names goes, whatever a review kept."""
    repo = small_repo(base / "repo")
    for name in ("build-a", "build-b"):
        (repo / ".cache" / name).mkdir(parents=True)
        (repo / ".cache" / name / ".rustc_info.json").write_text("{}", encoding="utf-8")
    (repo / ".cache/build-a/shared.o").write_bytes(b"\5" * 8)
    os.link(repo / ".cache/build-a/shared.o", repo / ".cache/build-b/shared.o")
    plan_path = base / "plan.json"
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))
    approve(plan_path, plan)
    builds = sorted((a for a in plan["actions"] if Path(a["path"]).name.startswith("build-")), key=lambda a: a["bytes"])
    kept, doomed = builds[0]["path"], builds[1]["path"]  # the inventory counted the shared file in doomed
    reviews = base / "reviews.json"
    reviews.write_text(json.dumps([{"path": kept, "decision": "keep", "reason": "still in use"}]), encoding="utf-8")
    decided_path = base / "decided.json"
    clean.decide(plan_path, reviews, decided_path)
    alone = file_bytes(Path(doomed) / ".rustc_info.json")
    ctx.equal("decide counts no byte of a shared file a review keeps another name of",
              json.loads(decided_path.read_text(encoding="utf-8")).get("projected_freed_bytes"), alone)
    report = clean.apply(decided_path, hashlib.sha256(decided_path.read_bytes()).hexdigest(), fixture_host(base, repo),
                         apply=True, probe=quiet)
    ctx.check("apply frees no byte of a file whose other name stays",
              report["freed_bytes"] == alone and not Path(doomed).exists()
              and (Path(kept) / "shared.o").read_bytes() == b"\5" * 8)

    both = small_repo(base / "both")
    for name in ("build-a", "build-b"):
        (both / ".cache" / name).mkdir(parents=True)
        (both / ".cache" / name / ".rustc_info.json").write_text("{}", encoding="utf-8")
    (both / ".cache/build-a/shared.o").write_bytes(b"\5" * 8)
    os.link(both / ".cache/build-a/shared.o", both / ".cache/build-b/shared.o")
    own = {str(norm(both / ".cache" / name)): file_bytes(both / ".cache" / name / ".rustc_info.json")
           for name in ("build-a", "build-b")}
    shared = file_bytes(both / ".cache/build-a/shared.o")
    plan_path = base / "both.json"
    sha = approve(plan_path, inventory.plan(inventory.scan([{"path": str(both), "kind": "git-repo"}], probe=quiet)))
    report = clean.apply(plan_path, sha, fixture_host(base, both), apply=True, probe=quiet)
    went = [a for a in report["actions"] if a["result"] == "applied"]
    if os.name == "nt":  # a change time is read only through a name there, so the run cannot see past its own
        ctx.check("of two units sharing a file, the second is skipped once the first changed it, and only the "
                  "first one's own bytes count as freed",
                  len(went) == 1 and report["freed_bytes"] == own.get(str(norm(went[0]["path"])))
                  and [a.get("reason") for a in report["actions"] if a["result"] == "skipped"]
                  == ["changed since planning"])
    else:  # removing the first name changes the file's ctime, a change of the run's own
        ctx.check("of two units sharing a file, both go in one run, the shared file freed once with the last",
                  len(went) == 2 and report["freed_bytes"] == sum(own.values()) + shared)

def archive_tests(ctx, inventory, clean, base):
    """An archive is never overwritten, every copy is verified against the plan, and nothing is
    published before it is verified."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)
    receipt = repo / "artifacts/CORE-980/receipt.json"
    roots = [{"path": str(repo), "kind": "git-repo",
              "receipts": inventory.receipt_refs("回條 `artifacts/CORE-980/receipt.json`。\n")}]

    def planned(name, body):
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_bytes(body)
        (repo / "artifacts/CORE-980/bulk.bin").write_bytes(b"\1" * 64)
        path = base / (name + ".json")
        return path, approve(path, inventory.plan(inventory.scan(roots, probe=quiet)))

    def archived():
        return sorted(p.read_bytes() for p in host["archive"].rglob("receipt.json"))
    for name, body in (("first", b'{"v": 1}\n'), ("second", b'{"v": 2}\n')):
        clean.apply(*planned(name, body), host, apply=True, probe=quiet)
    ctx.equal("two runs that archive the same receipt path keep both versions", archived(),
              [b'{"v": 1}\n', b'{"v": 2}\n'])
    path, _ = planned("drifted", b'{"v": 3}\n')
    forged = json.loads(path.read_text(encoding="utf-8"))
    for action in forged["actions"]:
        for record in action["preserve"]:
            record["sha256"] = "0" * 64  # what the plan recorded is not what the file holds now
    path = base / "drifted-forged.json"
    report = outcomes(clean.apply(path, approve(path, forged), host, apply=True, probe=quiet))
    ctx.check("a receipt copy is checked against the digest the plan recorded, not its source's",
              report["CORE-980"]["result"] == "failed" and receipt.read_bytes() == b'{"v": 3}\n'
              and archived() == [b'{"v": 1}\n', b'{"v": 2}\n'])

    notes = small_repo(base / "notes")
    (notes / ".cache/notes").mkdir(parents=True)
    (notes / ".cache/notes/a.txt").write_text("first note\n", encoding="utf-8")
    (notes / ".cache/notes/b.txt").write_text("second note\n", encoding="utf-8")
    plan_path = base / "notes.json"
    approve(plan_path, inventory.plan(inventory.scan([{"path": str(notes), "kind": "git-repo"}], probe=quiet)))
    reviews = base / "notes-reviews.json"
    reviews.write_text(json.dumps([{"path": str(notes / ".cache/notes"), "decision": "extract-all-then-delete",
                                    "reason": "keep every note"}]), encoding="utf-8")
    decided = base / "notes-decided.json"
    clean.decide(plan_path, reviews, decided)
    copy = shutil.copy2  # what clean.py calls; on Windows it never reaches shutil.copyfile

    def corrupt(source, destination, *args, **kwargs):
        result = copy(source, destination, *args, **kwargs)
        if Path(source).name == "b.txt":
            written = Path(result)
            written.write_bytes(written.read_bytes().replace(b"note", b"NOTE"))  # same size, other bytes
        return result
    with mock.patch.object(shutil, "copy2", corrupt):
        report = outcomes(clean.apply(decided, hashlib.sha256(decided.read_bytes()).hexdigest(),
                                      fixture_host(base, notes), apply=True, probe=quiet))
    ctx.check("a directory is archived file by file, and one bad copy stops the deletion",
              report["notes"]["result"] == "failed"
              and (notes / ".cache/notes/b.txt").read_text(encoding="utf-8") == "second note\n")
    ctx.check("a copy that failed verification is never published", not list(host["archive"].rglob("b.txt")))

def candidate_index(run):
    """The bytes of run's candidate index, naming its one package by path and digest."""
    return json.dumps({"candidates": [{"path": f"artifacts/ci/local-pr/{run}/host-{run}.zip",
                                       "sha256": hashlib.sha256(run.encode() * 100).hexdigest()}]}).encode()


def candidates_progress(*runs):
    """A progress document naming each run's candidate index with its digest, newest first."""
    return "".join(f"候選 `artifacts/CORE-039/{run}/verified-candidates.json` SHA-256 "
                   f"`{hashlib.sha256(candidate_index(run)).hexdigest()}`。\n" for run in runs)


def standing_tests(ctx, inventory, clean, base):
    """Each run recomputes the roots no action may touch, the current latest candidate among them."""
    progress = candidates_progress
    repo = small_repo(base / "repo", progress("old"))
    for run in ("old", "new"):
        package = repo / f"artifacts/ci/local-pr/{run}/host-{run}.zip"
        package.parent.mkdir(parents=True)
        package.write_bytes(run.encode() * 100)
        index = repo / f"artifacts/CORE-039/{run}/verified-candidates.json"
        index.parent.mkdir(parents=True)
        index.write_bytes(candidate_index(run))
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet)))
    host = fixture_host(base, repo)

    def publish(text):
        (repo / "docs/implementation-progress.md").write_text(text, encoding="utf-8")
        git(repo, "commit", "-q", "-am", "progress")
        git(repo, "update-ref", "refs/remotes/origin/main", "main")
    publish(progress("new", "old"))
    report = outcomes(clean.apply(plan_path, sha, host, probe=quiet))
    ctx.check("a package that became the latest candidate after planning is refused",
              report["new"]["result"] == "refused" and report["build"]["result"] == "would apply")
    publish(progress("gone", "new", "old"))
    report = clean.apply(plan_path, sha, host, probe=quiet)
    ctx.check("while a repository's latest candidate cannot be read, nothing in it is deleted",
              all(a["result"] in ("untouched", "refused") for a in report["actions"]))


def quarantine_tests(ctx, inventory, clean, base):
    """A directory goes into quarantine before its recursive delete: a writer that reaches it by name
    can no longer add to it, and a change found there moves it back."""
    def scratch(name):
        repo = small_repo(base / name)
        (repo / ".cache/scratch").mkdir(parents=True)
        (repo / ".cache/scratch/tool.py").write_text("print('only copy')\n", encoding="utf-8")
        plan_path = base / (name + ".json")
        approve(plan_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))
        reviews = base / (name + "-reviews.json")
        reviews.write_text(json.dumps([{"path": str(repo / ".cache/scratch"), "decision": "extract-unrecognized-then-delete",
                                        "reason": "fixture"}]), encoding="utf-8")
        decided = base / (name + "-decided.json")
        clean.decide(plan_path, reviews, decided)
        return repo, lambda: outcomes(clean.apply(decided, hashlib.sha256(decided.read_bytes()).hexdigest(),
                                                  fixture_host(base, repo), apply=True, probe=quiet))["scratch"]

    repo, run = scratch("by-name")
    late = repo / ".cache/scratch/late.txt"
    remove = clean.budget.inventory_remove

    def writer_then_remove(path):
        if Path(path).name == "scratch" and ".staging" not in Path(path).parts and not late.exists():
            # a writer that names the tree while it is deleted, wherever the delete runs
            late.parent.mkdir(parents=True, exist_ok=True)
            late.write_text("written while the tree went\n", encoding="utf-8")
        remove(path)
    with mock.patch.object(clean.budget, "inventory_remove", writer_then_remove):
        result = run()
    ctx.check("a file written by name while the tree is deleted lands outside it and survives",
              result["result"] == "applied" and late.is_file())
    if os.open not in os.supports_dir_fd:
        return  # a write through a handle inside the tree needs dir_fd
    copy = shutil.copyfile
    for name, also_by_name in (("by-handle", False), ("blocked", True)):
        repo, run = scratch(name)
        handle = os.open(repo / ".cache/scratch", os.O_RDONLY)

        def hooked(source, destination, *args, **kwargs):
            result = copy(source, destination, *args, **kwargs)
            os.close(os.open("inside.txt", os.O_CREAT | os.O_WRONLY, dir_fd=handle))
            if also_by_name:
                (repo / ".cache/scratch").mkdir(exist_ok=True)
                (repo / ".cache/scratch/by-name.txt").write_text("new\n", encoding="utf-8")
            return result
        try:
            with mock.patch.object(shutil, "copyfile", hooked):
                result = run()
        finally:
            os.close(handle)
        held = list((base / "controlled/quarantine").glob("*/scratch/inside.txt"))
        if also_by_name:
            ctx.check("a tree that changed in quarantine and cannot move back stays there, reported, undeleted",
                      result["result"] == "failed" and "quarantine" in result.get("reason", "")
                      and len(held) == 1 and (held[0].parent / "tool.py").is_file()
                      and (repo / ".cache/scratch/by-name.txt").is_file())
        else:
            ctx.check("a tree that changed in quarantine moves back whole and is skipped",
                      result["result"] == "skipped" and (repo / ".cache/scratch/inside.txt").is_file()
                      and (repo / ".cache/scratch/tool.py").is_file() and not held)

def worktree_archive_tests(ctx, inventory, clean, base):
    """A worktree is archived through git's plumbing: its staged and its working content, without a
    hook, its HEAD, index and files untouched until it goes; a rerun of the same action reuses its ref."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)
    trees = repo / ".cache/worktrees"

    def side_tree(name):
        git(repo, "worktree", "add", "-q", "-b", name, str(trees / name), "main")
        return trees / name

    def decided(name, paths, forced=()):
        plan_path = base / (name + ".json")
        approve(plan_path, inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet)))
        reviews = base / (name + "-reviews.json")
        reviews.write_text(json.dumps([{"path": str(p), "decision": "archive-worktree-then-remove",
                                        "reason": "fixture"} for p in paths]), encoding="utf-8")
        out = base / (name + "-decided.json")
        clean.decide(plan_path, reviews, out)
        plan = json.loads(out.read_text(encoding="utf-8"))
        for action in plan["actions"]:  # approved without the reasons decide refuses: apply must find them
            if any(norm(action["path"]) == norm(p) for p in forced):
                action.update(action="archive-worktree-then-remove",
                              reasons=[r for r in action["reasons"] if r not in clean.ARCHIVE_STOPS])
        return out, approve(out, plan)

    def state(tree):
        head = subprocess.run(["git", "-C", str(tree), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        branch = subprocess.run(["git", "-C", str(tree), "symbolic-ref", "-q", "HEAD"], capture_output=True,
                                text=True).stdout
        index = (repo / ".git/worktrees" / tree.name / "index").read_bytes()
        return head, branch, index, sorted((p.relative_to(tree).as_posix(), p.read_bytes())
                                           for p in tree.rglob("*") if p.is_file() and ".git" not in p.parts)

    def show(ref):
        return subprocess.run(["git", "-C", str(repo), "show", ref], capture_output=True, text=True).stdout

    side = side_tree("staged")
    (side / "notes.md").write_text("only-staged-v1\n", encoding="utf-8")
    git(side, "add", "notes.md")
    (side / "notes.md").write_text("on-disk-v2\n", encoding="utf-8")
    sub = small_repo(base / "sub")
    held = side_tree("holds-module")
    git(held, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod")
    git(held, "commit", "-q", "-m", "add a submodule")
    (held / "mod/local.txt").write_text("only in the submodule\n", encoding="utf-8")
    plan_path, sha = decided("first", [side], forced=[held])
    before = {tree.name: state(tree) for tree in (side, held)}
    marker = base / "hook-ran"
    for hook in ("post-checkout", "pre-commit", "post-commit", "reference-transaction", "post-index-change"):
        (repo / ".git/hooks" / hook).write_text(f"#!/bin/sh\necho {hook} >> '{marker.as_posix()}'\n",
                                                 encoding="utf-8")
        (repo / ".git/hooks" / hook).chmod(0o755)
    real, stopped = clean.git, []

    def interrupted(cwd, *args, **kwargs):  # the run stops right before git drops the worktree
        if args[:2] == ("worktree", "remove") and not stopped:
            stopped.append(cwd)
            return subprocess.CompletedProcess(args, 1, "", "simulated interruption")
        return real(cwd, *args, **kwargs)
    with mock.patch.object(clean, "git", interrupted):
        first = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))
    ctx.check("an interrupted archive leaves the worktree's HEAD, branch, index and files as they were",
              first["staged"]["result"] == "skipped" and state(side) == before["staged"])
    ref = first["staged"].get("archive_ref", "missing")
    second = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))
    refs = subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/archive"],
                          capture_output=True, text=True).stdout.split()
    ctx.check("a rerun of the interrupted action completes under the same archive ref",
              second["staged"]["result"] == "applied" and second["staged"].get("archive_ref") == ref
              and refs == [ref] and not side.exists())
    ctx.check("the archive keeps the staged version and the working one",
              show(ref + "^:notes.md") == "only-staged-v1\n" and show(ref + ":notes.md") == "on-disk-v2\n")
    ctx.check("no git hook runs while a worktree is archived and removed", not marker.exists())
    ctx.check("a worktree holding a submodule is left whole, its HEAD, index and files untouched",
              second["holds-module"]["result"] == "skipped" and state(held) == before["holds-module"]
              and any(Path(w["worktree"]).name == "holds-module" for w in inventory.worktrees(repo)))

    blind = side_tree("blind")
    (blind / ".cache").mkdir()
    (blind / ".cache/plan.txt").write_text("ignored only copy\n", encoding="utf-8")
    plan_path, sha = decided("blind", [blind])
    listing = clean.inventory.status_entries

    def refused(cwd, *extra):  # git cannot list ignored files when the archive asks for them
        return None if "--ignored=traditional" in extra and sys._getframe(1).f_code.co_name in (
            "collect", "extract", "<genexpr>") else listing(cwd, *extra)
    with mock.patch.object(clean.inventory, "status_entries", refused):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["blind"]
    ctx.check("a worktree whose ignored files git cannot list is kept whole, never read as having none",
              result["result"] == "failed" and (blind / ".cache/plan.txt").is_file())


def second_review_cleanup_tests(ctx, root, budget, inventory, clean, base):
    """The second review's cleanup findings, one function per finding."""
    swapped_file_tests(ctx, inventory, clean, base / "swapped")
    group_archive_tests(ctx, inventory, clean, base / "group-archive")
    worktree_stop_tests(ctx, inventory, clean, base / "worktree-stops")
    temporary_index_tests(ctx, inventory, clean, base / "temporary-index")
    hidden_untracked_tests(ctx, inventory, clean, base / "hidden-untracked")
    index_recheck_tests(ctx, inventory, clean, base / "index-recheck")
    tampered_index_tests(ctx, inventory, clean, base / "tampered-index")
    nested_receipt_tests(ctx, inventory, clean, base / "nested-receipts")
    linux_root_tests(ctx, inventory, clean, base / "linux-root")
    linux_roots_tests(ctx, budget, inventory)
    real_path_tests(ctx, inventory, clean, base / "real-paths")
    evidence_plan_tests(ctx, inventory, clean, base / "evidence-plans")
    projection_tests(ctx, inventory, clean, base / "projections")
    plan_format_tests(ctx, inventory, clean, base / "plan-format")
    exit_status_tests(ctx, budget, inventory, clean, base / "exit-status")
    bytecode_tests(ctx, root, base / "bytecode")


def one_action(inventory, repo, name, path):
    """A plan holding only the action named name, approved at path."""
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))
    plan["actions"] = [a for a in plan["actions"] if Path(a["path"]).name == name]
    return path, approve(path, plan)


def swapped_file_tests(ctx, inventory, clean, base):
    """A file action ends in an unlink of the very file the plan measured, which it claimed into quarantine.
    A directory or another file that takes the old name after that is new, and stays."""
    repo = small_repo(base / "repo")
    (repo / "artifacts").mkdir()
    (repo / ".cache").mkdir()
    real = clean.publish

    def attempt(label, name, victim, into_directory):
        (repo / "artifacts/old.bin").write_bytes(b"\1" * 64)
        for log in ("a.log", "b.log"):
            (repo / ".cache" / log).write_bytes(log.encode() * 8)
        plan_path, sha = one_action(inventory, repo, name, base / (label + ".json"))

        def publish(staged, archive):  # the old name is taken right after the last check
            result = real(staged, archive)
            victim.unlink(missing_ok=True)  # claimed into quarantine already
            if into_directory:
                victim.mkdir()
                (victim / "new.txt").write_text("written after the last check\n", encoding="utf-8")
            else:
                victim.write_bytes(b"another file under the same name\n")
            return result
        with mock.patch.object(clean, "publish", publish):
            result = outcomes(clean.apply(plan_path, sha, fixture_host(base, repo), apply=True, probe=quiet))[name]
        survived = (victim / "new.txt").is_file() if into_directory else \
            victim.is_file() and victim.read_bytes() == b"another file under the same name\n"
        for path in (repo / "artifacts/old.bin", repo / ".cache/a.log", repo / ".cache/b.log"):
            shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
        return result, survived
    result, survived = attempt("single-dir", "old.bin", repo / "artifacts/old.bin", True)
    ctx.check("a directory that takes an approved file's name after the last check stays",
              result["result"] == "applied" and survived)
    result, survived = attempt("member-dir", "*", repo / ".cache/b.log", True)
    ctx.check("a directory that takes a group member's name after the last check stays",
              result["result"] == "applied" and survived)
    result, survived = attempt("member-file", "*", repo / ".cache/a.log", False)
    ctx.check("another file that takes a group member's name after the last check stays",
              result["result"] == "applied" and survived)


def group_archive_tests(ctx, inventory, clean, base):
    """extract-all-then-delete on a group archives and verifies every member before any of them goes."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)
    logs = {name: name.encode() * 8 for name in ("a.log", "b.log")}

    def decided(label):
        (repo / ".cache").mkdir(exist_ok=True)
        for name, body in logs.items():
            (repo / ".cache" / name).write_bytes(body)
        plan_path, _ = one_action(inventory, repo, "*", base / (label + ".json"))
        reviews = base / (label + "-reviews.json")
        reviews.write_text(json.dumps([{"path": str(repo / ".cache/*"), "decision": "extract-all-then-delete",
                                        "reason": "keep every log"}]), encoding="utf-8")
        out = base / (label + "-decided.json")
        clean.decide(plan_path, reviews, out)
        sha = hashlib.sha256(out.read_bytes()).hexdigest()
        return out, sha, host["archive"] / sha[:16]

    def archived(directory):
        return {p.name: p.read_bytes() for p in directory.rglob("*.log")}
    plan_path, sha, directory = decided("whole")
    result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["*"]
    ctx.check("extract-all on a group archives every member, each verified, before deleting them",
              result["result"] == "applied" and archived(directory) == logs
              and not any((repo / ".cache" / name).exists() for name in logs))
    copy = shutil.copy2

    def corrupt(source, destination, *args, **kwargs):
        result = copy(source, destination, *args, **kwargs)
        if Path(source).name == "b.log":
            Path(result).write_bytes(b"x" * 16)  # same size, other bytes
        return result
    plan_path, sha, directory = decided("bad-copy")
    with mock.patch.object(shutil, "copy2", corrupt):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["*"]
    ctx.check("a group whose member fails its archive check deletes and publishes no member",
              result["result"] == "failed" and archived(directory) == {}
              and all((repo / ".cache" / name).read_bytes() == body for name, body in logs.items()))


def worktree_stop_tests(ctx, inventory, clean, base):
    """A worktree holding another repository anywhere below it, ignored trees included, or a subtree git
    or the walk cannot read, is never archived. Its plan entry names why even when it is kept, a review
    cannot ask for the archive, and an archive that meets one at apply time is skipped, the tree whole."""
    repo = small_repo(base / "repo")
    trees = repo / ".cache/worktrees"

    def side_tree(name):
        git(repo, "worktree", "add", "-q", "-b", name, str(trees / name), "main")
        (trees / name / "src.txt").write_text("edited\n", encoding="utf-8")  # dirty: kept unless a review archives it
        return trees / name
    holder = side_tree("holds-repo")
    private = holder / "target/private"  # ignored, and a third-party name the hand-written walk skips
    private.mkdir(parents=True)
    git(private, "init", "-q", "-b", "main")
    (private / "only.txt").write_text("only here\n", encoding="utf-8")
    git(private, "add", "only.txt")
    git(private, "commit", "-q", "-m", "the only copy of this commit")
    sealed = []
    if os.name != "nt":
        for name, folder in (("ignored-sealed", ".cache/sealed"), ("untracked-sealed", "notes")):
            tree = side_tree(name)
            (tree / folder).mkdir(parents=True)
            (tree / folder / "plan.txt").write_text("only copy\n", encoding="utf-8")
            (tree / folder).chmod(0)
            sealed.append((tree, tree / folder))
    try:
        plan = inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet))
        entries = {Path(a["path"]).name: a for a in plan["actions"]}
        ctx.check("a kept worktree's plan entry names a repository below it, even in an ignored tree",
                  "nested_checkout" in entries["holds-repo"]["reasons"])
        ctx.check("a kept worktree's plan entry names a subtree nobody can read",
                  all("unreadable" in entries[tree.name]["reasons"] for tree, _ in sealed))
        plan_path = base / "plan.json"
        approve(plan_path, plan)
        for tree in [holder] + [tree for tree, _ in sealed]:
            reviews = base / (tree.name + "-reviews.json")
            reviews.write_text(json.dumps([{"path": str(tree), "decision": "archive-worktree-then-remove",
                                            "reason": "fixture"}]), encoding="utf-8")
            ctx.rejects(f"a review cannot archive a worktree its plan says the archive cannot keep ({tree.name})",
                        clean.Refused, lambda: clean.decide(plan_path, reviews, base / "never.json"))
        forged = json.loads(plan_path.read_text(encoding="utf-8"))
        for action in forged["actions"]:
            if action["kind"] == "worktree":  # an approved plan that lost the reasons: apply finds them again
                action.update(action="archive-worktree-then-remove", reasons=["dirty"])
        forged_path = base / "forged.json"
        report = outcomes(clean.apply(forged_path, approve(forged_path, forged), fixture_host(base, repo),
                                      apply=True, probe=quiet))
        listed = {Path(w["worktree"]).name for w in inventory.worktrees(repo)}
        kept = subprocess.run(["git", "-C", str(private), "log", "--format=%s"], capture_output=True, text=True).stdout
        ctx.check("an archive that meets a repository below the worktree is skipped, the tree and its commit kept",
                  report["holds-repo"]["result"] == "skipped" and "holds-repo" in listed
                  and kept == "the only copy of this commit\n")
        for tree, folder in sealed:
            ctx.check(f"an archive that meets a subtree it cannot read is skipped, the tree kept ({tree.name})",
                      report[tree.name]["result"] == "skipped" and tree.name in listed and folder.exists())
    finally:
        for _, folder in sealed:
            if folder.exists():
                folder.chmod(0o755)


def archive_worktree_plan(inventory, clean, repo, base, label, trees):
    """A reviewed plan that archives each of trees, and its approval."""
    plan_path = base / (label + ".json")
    approve(plan_path, inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet)))
    reviews = base / (label + "-reviews.json")
    reviews.write_text(json.dumps([{"path": str(tree), "decision": "archive-worktree-then-remove", "reason": "fixture"}
                                   for tree in trees]), encoding="utf-8")
    out = base / (label + "-decided.json")
    clean.decide(plan_path, reviews, out)
    return out, hashlib.sha256(out.read_bytes()).hexdigest()


def hidden_untracked_tests(ctx, inventory, clean, base):
    """A user's status.showUntrackedFiles=no hides ignored files from a plain git status too; the
    inventory and the worktree archive still see them, so an ignored only copy reaches the archive."""
    repo = small_repo(base / "repo")
    tree = repo / ".cache/worktrees/side"
    git(repo, "worktree", "add", "-q", "-b", "side", str(tree), "main")
    (tree / "notes.md").write_text("untracked note\n", encoding="utf-8")
    (tree / ".cache").mkdir()
    (tree / ".cache/plan.txt").write_text("ignored only copy\n", encoding="utf-8")
    git(repo, "config", "status.showUntrackedFiles", "no")
    ctx.equal("a checkout's ignored hand-written files are found whatever status.showUntrackedFiles says",
              [norm(f) for f in inventory.uncovered_ignored(tree, []) or []], [norm(tree / ".cache/plan.txt")])
    host = fixture_host(base, repo)
    decided, sha = archive_worktree_plan(inventory, clean, repo, base, "side", [tree])
    result = outcomes(clean.apply(decided, sha, host, apply=True, probe=quiet))["side"]
    kept = host["archive"] / sha[:16] / "repo/.cache/worktrees/side/.cache/plan.txt"
    ctx.equal("and an archived worktree's ignored only copy reaches the archive under that setting",
              (result["result"], kept.read_text(encoding="utf-8") if kept.is_file() else None),
              ("applied", "ignored only copy\n"))
    source = load(ctx.root, "ci/source.py", "source_module")
    (repo / "draft.md").write_text("not committed\n", encoding="utf-8")
    identity = source.source_identity(repo)
    ctx.check("and a checkout with an untracked file is dirty under that setting, as its snapshot says",
              "draft.md" in identity["files"] and identity["dirty"] is True)


def temporary_index_tests(ctx, inventory, clean, base):
    """The worktree archive's temporary index lives in the host's env_root/tmp, which K16 measures, never
    in the system's temporary directory."""
    repo = small_repo(base / "repo")
    tree = repo / ".cache/worktrees/side"
    git(repo, "worktree", "add", "-q", "-b", "side", str(tree), "main")
    (tree / "notes.md").write_text("only here\n", encoding="utf-8")
    host = fixture_host(base, repo)
    real, seen = clean.git, []

    def spy(cwd, *args, env=None):
        if env and "GIT_INDEX_FILE" in env:
            seen.append(Path(env["GIT_INDEX_FILE"]))
        return real(cwd, *args, env=env)
    with mock.patch.object(clean, "git", spy):
        result = outcomes(clean.apply(*archive_worktree_plan(inventory, clean, repo, base, "side", [tree]), host,
                                      apply=True, probe=quiet))["side"]
    tmp = norm(host["env_root"]) / "tmp"
    ctx.check("the worktree archive's temporary index lives in the host's env_root/tmp",
              result["result"] == "applied" and seen != [] and all(tmp in norm(p).parents for p in seen))


def index_recheck_tests(ctx, inventory, clean, base):
    """A worktree's index and HEAD stay what its archive recorded until git drops the worktree. Staging
    other content, or moving a detached HEAD, after the index was copied and with every file on disk
    unchanged, moves the tree back from quarantine and skips it."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)

    def run(*args, data=None):
        return subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", *args],
                              input=data, capture_output=True, check=True).stdout.decode().strip()
    late_blob = run("-C", str(repo), "hash-object", "-w", "--stdin", data=b"staged after the copy\n")

    def restage(tree):  # the index changes, the file on disk does not
        git(tree, "update-index", "--cacheinfo", f"100644,{late_blob},notes.md")
        return late_blob

    def commit(tree):  # a commit only this detached HEAD reaches; no file changes
        moved = run("-C", str(tree), "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "only on this HEAD")
        git(tree, "update-ref", "--no-deref", "HEAD", moved)
        return moved
    real = clean.quarantine
    for label, change, read in (("restaged", restage, ("ls-files", "-s", "notes.md")),
                                ("moved-head", commit, ("rev-parse", "HEAD"))):
        tree = repo / ".cache/worktrees" / label
        git(repo, "worktree", "add", "-q", "--detach", str(tree), "main")
        (tree / "notes.md").write_text("on disk\n", encoding="utf-8")
        git(tree, "add", "notes.md")
        plan_path, sha = archive_worktree_plan(inventory, clean, repo, base, label, [tree])
        changed = []

        def late(target, host, slot):  # after the archive copied the index, right before the tree moves
            changed.append(change(target))
            return real(target, host, slot)
        with mock.patch.object(clean, "quarantine", late):
            result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))[label]
        listed = {Path(w["worktree"]).name for w in inventory.worktrees(repo)}
        now = subprocess.run(["git", "-C", str(tree), *read], capture_output=True, text=True).stdout
        ctx.check(f"a worktree whose index or HEAD moved after its archive was made is moved back and skipped "
                  f"({label})", result["result"] == "skipped" and label in listed and changed != []
                  and changed[0] in now and (tree / "notes.md").read_text(encoding="utf-8") == "on disk\n")

    plain = repo / ".cache/worktrees/plain"  # clean and merged: the plan removes it through git alone
    git(repo, "worktree", "add", "-q", "--detach", str(plain), "main")
    plan_path, sha = one_action(inventory, repo, "plain", base / "plain.json")

    def staged_late(target, host, slot):
        git(target, "update-index", "--add", "--cacheinfo", f"100644,{late_blob},late.txt")
        return real(target, host, slot)
    with mock.patch.object(clean, "quarantine", staged_late):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["plain"]
    ctx.check("a clean worktree that gains a staged file before git drops it is moved back and skipped",
              result["result"] == "skipped" and late_blob in subprocess.run(
                  ["git", "-C", str(plain), "ls-files", "-s", "late.txt"], capture_output=True, text=True).stdout)


def tampered_index_tests(ctx, inventory, clean, base):
    """A latest index whose bytes no longer match the digest its progress document declares releases
    nothing, even when it still parses: its repository stands whole for every action of the run."""
    repo = small_repo(base / "repo", candidates_progress("old"))
    for run in ("old", "new"):
        package = repo / f"artifacts/ci/local-pr/{run}/host-{run}.zip"
        package.parent.mkdir(parents=True)
        package.write_bytes(run.encode() * 100)
        index = repo / f"artifacts/CORE-039/{run}/verified-candidates.json"
        index.parent.mkdir(parents=True)
        index.write_bytes(candidate_index(run))
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet)))
    (repo / "docs/implementation-progress.md").write_text(candidates_progress("new", "old"), encoding="utf-8")
    git(repo, "commit", "-q", "-am", "progress")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    (repo / "artifacts/CORE-039/new/verified-candidates.json").write_bytes(b'{"candidates": []}')
    report = clean.apply(plan_path, sha, fixture_host(base, repo), probe=quiet)
    ctx.check("a latest index that no longer matches its declared digest releases nothing in its repository",
              all(a["result"] in ("untouched", "refused") for a in report["actions"])
              and any(a["result"] == "refused" and "host-new.zip" in os.listdir(a["path"])
                      for a in report["actions"] if Path(a["path"]).is_dir()))


def nested_receipt_tests(ctx, inventory, clean, base):
    """A directory receipt and a receipt inside it are both kept: each declared digest is verified, and
    the archive receives the outermost directory once."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)
    body = b'{"inner": 1}\n'
    text = (f"目錄回條 `artifacts/CORE-990/run/`。\n"
            f"回條 `artifacts/CORE-990/run/receipt.json` SHA-256 `{hashlib.sha256(body).hexdigest()}`。\n")

    def planned(label, recorded=None):
        (repo / "artifacts/CORE-990/run").mkdir(parents=True, exist_ok=True)
        (repo / "artifacts/CORE-990/run/receipt.json").write_bytes(body)
        (repo / "artifacts/CORE-990/run/bulk.bin").write_bytes(b"\1" * 64)
        plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo",
                                               "receipts": inventory.receipt_refs(text)}], probe=quiet))
        for action in plan["actions"]:
            for record in action["preserve"]:
                if recorded and record["path"].endswith("receipt.json"):
                    record["sha256"] = recorded  # what the plan recorded is not what the file holds
        path = base / (label + ".json")
        sha = approve(path, plan)
        return path, sha, host["archive"] / sha[:16] / "repo/artifacts/CORE-990/run"
    plan_path, sha, kept = planned("forged", "0" * 64)
    result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["CORE-990"]
    ctx.check("a receipt inside a kept directory is still checked against the digest the plan recorded",
              result["result"] == "failed" and (repo / "artifacts/CORE-990/run/receipt.json").is_file()
              and not kept.exists())
    plan_path, sha, kept = planned("both")
    result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["CORE-990"]
    ctx.check("a directory receipt and a receipt inside it are archived once, each verified, before the unit goes",
              result["result"] == "applied" and not (repo / "artifacts/CORE-990").exists()
              and (kept / "receipt.json").read_bytes() == body and (kept / "bulk.bin").read_bytes() == b"\1" * 64)


def linux_root_tests(ctx, inventory, clean, base):
    """On Linux the cleaner's open-file probe sees every process only as root, so it applies a plan there
    only as root. A dry run changes nothing and is not held to it."""
    repo = small_repo(base / "repo")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))
    host = fixture_host(base, repo)
    with mock.patch.object(clean.sys, "platform", "linux"), \
            mock.patch.object(clean.os, "geteuid", return_value=1000, create=True):
        ctx.rejects("on Linux the cleaner refuses to apply a plan without root", clean.Refused,
                    lambda: clean.apply(plan_path, sha, host, apply=True))
        dry = outcomes(clean.apply(plan_path, sha, host, apply=False, probe=quiet))
    ctx.check("on Linux without root a dry run still reports, changing nothing",
              dry["build"]["result"] == "would apply" and (repo / ".cache/build").is_dir())
    leases = []
    with mock.patch.object(clean.sys, "platform", "linux"), \
            mock.patch.object(clean.os, "geteuid", return_value=1000, create=True), \
            mock.patch.object(clean.budget, "Lease", lambda *a, **k: leases.append(a) or mock.MagicMock()), \
            mock.patch.object(sys, "argv", ["clean.py", "apply", str(plan_path), "--approve", sha, "--apply",
                                            "--host", "fixture"]), \
            mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(cli_host(base / "cli", repo))}):
        ctx.rejects("on Linux the CLI refuses to apply without root", clean.Refused, clean.main)
    ctx.equal("on Linux without root the CLI refuses before it takes the slot", leases, [])


def linux_roots_tests(ctx, budget, inventory):
    """From WSL the inventory scans hjw's roots.json list as Linux reaches it, the list budget and clean
    read: the same protected roots and toolchains, through the platform's views."""
    roots = budget.load_roots()
    with mock.patch.object(budget, "platform_name", return_value="linux"):
        cfg = budget.host(roots, "hjw")
        scanned = inventory.host_roots("linux")
    protected = sorted(r["path"] for r in scanned if r["kind"] == "protected" and r.get("reason") != "single latest candidate")
    ctx.equal("linux: the inventory protects exactly what roots.json protects", protected,
              sorted(str(p) for p in cfg["protected"]))
    ctx.equal("linux: the inventory's toolchains are roots.json's",
              sorted(r["path"] for r in scanned if r["kind"] == "toolchain"), sorted(str(p) for p in cfg["toolchains"]))
    # Simulated from Windows the paths are WindowsPath, so compare them with forward slashes.
    ctx.check("linux: a protected D: root is reached through /mnt/d",
              "/mnt/d/Yuki-Bocchi" in [p.replace("\\", "/") for p in protected])


def real_path_tests(ctx, inventory, clean, base):
    """A protected root named through a link still covers what lies at its real path: refusal compares
    real paths, following links for the comparison only."""
    repo = small_repo(base / "repo")
    data = repo / ".cache/bocchi-data"
    data.mkdir(parents=True)
    (data / "session.log").write_text("the protected root's own file\n", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))
    dir_link(base / "protected-link", data)  # the host names its protected root through this link
    host = dict(fixture_host(base, repo), protected=[base / "protected-link"])
    result = outcomes(clean.apply(plan_path, sha, host, probe=quiet))["bocchi-data"]
    ctx.check("a child reached through a protected root's real path is refused",
              result["result"] == "refused" and "protected" in result.get("reason", ""))


def evidence_plan_tests(ctx, inventory, clean, base):
    """The plan CORE-059 publishes is evidence: decide and apply refuse it, and any plan that names a path
    through {workspace} or {home}, even only in a path's hex."""
    repo = small_repo(base / "repo")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))
    places = [("{workspace}", base)]
    hexed = json.loads(json.dumps(plan))
    for action in hexed["actions"]:
        action["path_hex"] = inventory.published({"path_hex": os.fsencode(action["path"]).hex()}, places)["path_hex"]
    reviews = base / "reviews.json"
    reviews.write_text("[]", encoding="utf-8")
    for label, shown in (("the published evidence", inventory.evidence_plan(plan, places)),
                         ("a plan naming paths by placeholder", inventory.published(plan, places)),
                         ("a plan naming a path by placeholder only in its hex", hexed)):
        path = base / (label.replace(" ", "-") + ".json")
        sha = approve(path, shown)
        ctx.rejects(f"decide refuses {label}", clean.Refused, lambda: clean.decide(path, reviews, base / "never.json"))
        ctx.rejects(f"apply refuses {label}", clean.Refused,
                    lambda: clean.apply(path, sha, fixture_host(base, repo), probe=quiet))


def projection_tests(ctx, inventory, clean, base):
    """decide recomputes both projections from the final actions: the bytes their deletes free, and the
    host's total after them, which keeps every preserved receipt and, for an action that archives what
    the plan does not size, its whole unit."""
    repo = small_repo(base / "repo")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    (repo / ".cache/build/out.o").write_bytes(b"\1" * 5000)
    (repo / ".cache/notes").mkdir(parents=True)
    (repo / ".cache/notes/plan.txt").write_bytes(b"\2" * 7000)
    body = b'{"run": 1}\n'
    (repo / "artifacts/CORE-981/run").mkdir(parents=True)
    (repo / "artifacts/CORE-981/run/receipt.json").write_bytes(body)
    (repo / "artifacts/CORE-981/run/bulk.bin").write_bytes(b"\3" * 9000)
    text = f"回條 `artifacts/CORE-981/run/receipt.json` SHA-256 `{hashlib.sha256(body).hexdigest()}`。\n"
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo",
                                           "receipts": inventory.receipt_refs(text)}], probe=quiet))
    plan_path = base / "plan.json"
    approve(plan_path, plan)
    unit = {Path(a["path"]).name: a for a in plan["actions"]}
    receipt = unit["CORE-981"]["preserve"][0]["bytes"]
    every = plan["totals"]["all"]
    for label, decisions, freed, kept in (
            ("a review keeps the build output", {"build": "keep"},
             unit["CORE-981"]["bytes"], receipt),
            ("a review deletes the notes", {"notes": "delete"},
             unit["build"]["bytes"] + unit["notes"]["bytes"] + unit["CORE-981"]["bytes"], receipt),
            ("a review archives all of the notes", {"notes": "extract-all-then-delete"},
             unit["build"]["bytes"] + unit["notes"]["bytes"] + unit["CORE-981"]["bytes"],
             receipt + unit["notes"]["bytes"])):
        reviews = base / (label.replace(" ", "-") + ".reviews.json")
        reviews.write_text(json.dumps([{"path": unit[name]["path"], "decision": decision, "reason": "fixture"}
                                       for name, decision in decisions.items()]), encoding="utf-8")
        out = base / (label.replace(" ", "-") + ".json")
        clean.decide(plan_path, reviews, out)
        decided = json.loads(out.read_text(encoding="utf-8"))
        ctx.equal(f"after {label}, decide projects the bytes freed and the host's total after them",
                  (decided["projected_freed_bytes"], decided["projected_after_bytes"]), (freed, every - freed + kept))


def cli_host(base, repo):
    """A roots file naming one fixture host whose only repository is repo, with a stale lease of a dead
    holder and a temporary file a recovery would clear."""
    base.mkdir(parents=True, exist_ok=True)
    controlled, environment = base / "controlled", base / "environment"
    (environment / "tmp").mkdir(parents=True)
    (environment / "tmp/leftover.bin").write_bytes(b"t" * 64)
    (base / "lock").mkdir()
    roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(controlled), "env_root": str(environment)}},
        "repos": {"core": str(repo)}, "protected": [], "toolchains": [],
        "archive": str(base / "archive"), "lock": str(base / "lock")}}}
    (base / "roots.json").write_text(json.dumps(roots), encoding="utf-8")
    return base / "roots.json"


def plan_format_tests(ctx, inventory, clean, base):
    """apply checks the plan's whole format before anything with a side effect: a malformed action late
    in the plan stops the run before the first action, and a plan in another format before the slot."""
    repo = small_repo(base / "repo")
    for name in ("first", "second"):
        (repo / ".cache" / name).mkdir(parents=True)
        (repo / ".cache" / name / ".rustc_info.json").write_text("{}", encoding="utf-8")
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))
    plan["actions"].sort(key=lambda a: Path(a["path"]).name != "first")
    for label, spoil in (("fingerprint", lambda a: a.pop("fingerprint")),
                         ("byte count", lambda a: a.update(bytes="many")),
                         ("path hex", lambda a: a.update(path_hex="not hex")),
                         ("action name", lambda a: a.update(action="shred"))):
        spoiled = json.loads(json.dumps(plan))
        spoil(next(a for a in spoiled["actions"] if Path(a["path"]).name == "second"))
        path = base / f"spoiled-{label.replace(' ', '-')}.json"
        sha = approve(path, spoiled)
        try:
            clean.apply(path, sha, fixture_host(base, repo), apply=True, probe=quiet)
            refused = False
        except clean.Refused:
            refused = True
        except Exception:  # met the malformed field halfway through the run
            refused = False
        ctx.check(f"a plan with a malformed {label} in a later action is refused before the first action",
                  refused and (repo / ".cache/first").is_dir())
    old = base / "format-1.json"
    sha = approve(old, {"format": 1, "dry_run": True, "actions": []})
    roots = cli_host(base / "cli", repo)
    stale = dead_holder(clean.budget)
    (base / "cli/lock/lease.json").write_text(stale, encoding="utf-8")
    ran = subprocess.run([sys.executable, str(Path(clean.__file__)), "apply", str(old), "--approve", sha, "--apply",
                          "--host", "fixture"], capture_output=True, env=dict(os.environ, YUKI_V4_ROOTS_PATH=str(roots)))
    ctx.check("a plan in another format is refused before the slot is taken or any recovery runs",
              ran.returncode != 0 and (base / "cli/environment/tmp/leftover.bin").is_file()
              and (base / "cli/lock/lease.json").read_text(encoding="utf-8") == stale)


def exit_status_tests(ctx, budget, inventory, clean, base):
    """A failed action makes the CLI exit non-zero, and the report names every quarantine slot still
    holding a tree, on stdout when there is no --report file."""
    import contextlib
    import io
    repo = small_repo(base / "repo")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))
    roots = cli_host(base / "cli", repo)
    index = next(i for i, a in enumerate(json.loads(plan_path.read_text())["actions"]) if a["path"].endswith("build"))
    slot = base / "cli/controlled/quarantine" / f"{sha[:16]}-{index}"
    (slot / "build").mkdir(parents=True)  # an earlier attempt stopped with the tree here
    (slot / "build/kept.bin").write_bytes(b"k")
    for label, extra in (("without a report file", []), ("with a report file", ["--report", str(base / "report.json")])):
        shown = io.StringIO()
        with mock.patch.object(sys, "argv", ["clean.py", "apply", str(plan_path), "--approve", sha, "--apply",
                                             "--host", "fixture", *extra]), \
                mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(roots)}), \
                mock.patch.object(inventory, "default_probe", quiet), \
                mock.patch.object(clean.os, "geteuid", return_value=0, create=True), \
                contextlib.redirect_stdout(shown):
            status = clean.main()
        printed = json.loads(shown.getvalue().strip().splitlines()[-1])
        ctx.check(f"a failed action makes the CLI exit non-zero, {label}",
                  printed["results"].get("failed") == 1 and status != 0)
        ctx.check(f"stdout names the quarantine slot still holding a tree, {label}",
                  printed.get("in_quarantine") == [str(slot)])
    report = json.loads((base / "report.json").read_text(encoding="utf-8"))
    ctx.equal("the report file names the quarantine slot still holding a tree", report.get("in_quarantine"),
              [str(slot)])


def bytecode_tests(ctx, root, base):
    """clean.py writes no bytecode beside the sources it imports."""
    copy = base / "v4"
    shutil.copytree(root / "ci/v4", copy, ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    ran = subprocess.run([sys.executable, str(copy / "clean.py"), "--help"], capture_output=True, env=env)
    ctx.check("clean.py imports its modules without writing bytecode",
              ran.returncode == 0 and not any(copy.rglob("*.pyc")))


def third_review_cleanup_tests(ctx, root, budget, inventory, clean, base):
    """The third review's cleanup findings, one function per finding."""
    atomic_save_tests(ctx, inventory, clean, base / "atomic-save")
    other_volume_tests(ctx, inventory, clean, base / "other-volume")
    approved_head_tests(ctx, inventory, clean, base / "approved-head")
    hidden_change_tests(ctx, inventory, clean, base / "hidden-changes")
    registered_repo_tests(ctx, inventory, clean, base / "registered-repo")
    approval_tests(ctx, inventory, clean, base / "approval")
    nested_format_tests(ctx, inventory, clean, base / "nested-format")
    staging_failure_tests(ctx, inventory, clean, base / "staging-failure")
    archived_projection_tests(ctx, clean)
    hard_link_run_tests(ctx, inventory, clean, base / "hard-links")
    linked_temporary_tests(ctx, inventory, clean, base / "linked-temporary")
    if os.environ.get("YUKI_V4_HOST") == "win":
        # The WSL tmpfs does not support user xattrs. Only this small no-build fixture needs ext4.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            empty_file_claim_tests(ctx, inventory, clean, Path(directory) / "empty-file")
    else:
        empty_file_claim_tests(ctx, inventory, clean, base / "empty-file")


@contextlib.contextmanager
def recycled_empty_inodes(inventory, made_up=True, recycled=True):
    """macOS's exFAT gives an empty file, which holds no cluster, an inode number it makes up, and another
    once the file's vnode is recycled, as a long walk or a cleanup between plan and apply does; while the
    file is held open, a name and the handle show the same number. Here the volume reads as one that makes
    them up when made_up is true, else as one whose inodes are real, where another number means another
    file; when recycled is true, lstat and fstat both show every empty regular file another number."""
    real_os_lstat, real_os_fstat, real_path_lstat = os.lstat, os.fstat, Path.lstat

    class Shown:
        def __init__(self, info):
            self._info, self.st_ino = info, info.st_ino + 7919

        def __getattr__(self, name):
            return getattr(self._info, name)

    def shown(info):
        return Shown(info) if recycled and stat.S_ISREG(info.st_mode) and info.st_size == 0 else info
    with mock.patch.object(os, "lstat", lambda path, *a, **k: shown(real_os_lstat(path, *a, **k))), \
            mock.patch.object(os, "fstat", lambda fd: shown(real_os_fstat(fd))), \
            mock.patch.object(Path, "lstat", lambda self: shown(real_path_lstat(self))), \
            mock.patch.object(inventory, "made_up_inodes", lambda device, path: made_up):
        yield


def empty_file_claim_tests(ctx, inventory, clean, base):
    """An empty file the plan approved goes even though macOS's exFAT gave it another made-up inode number
    between plan and apply. One saved over right before the move by another empty file, with the same
    mtime, is another file on a volume whose inodes are real, and stays: it may hold bytes outside its
    data, in a resource fork or extended attributes, that a digest of the data never reads."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)
    (repo / "artifacts").mkdir(exist_ok=True)
    empty = repo / "artifacts/empty.bin"
    empty.write_bytes(b"")
    with recycled_empty_inodes(inventory, made_up=True, recycled=False):
        plan_path, sha = one_action(inventory, repo, "empty.bin", base / "recycled.json")
    with recycled_empty_inodes(inventory, made_up=True):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet)).get("empty.bin", {})
    ctx.check("an empty file whose made-up inode number changes between plan and apply, as on exFAT, is deleted",
              result.get("result") == "applied" and not empty.exists())
    empty.write_bytes(b"")
    plan_path, sha = one_action(inventory, repo, "empty.bin", base / "replaced.json")
    rename, fired = os.rename, []

    def replaced_first(source, destination, *args, **kwargs):
        if not fired and norm(source) == norm(empty):
            fired.append(True)
            info = os.lstat(empty)
            spare = empty.with_name("empty.new")
            spare.write_bytes(b"")
            os.utime(spare, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(spare, empty)
        return rename(source, destination, *args, **kwargs)
    with mock.patch.object(os, "rename", replaced_first):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet)).get("empty.bin", {})
    ctx.check("an empty file saved over by another empty one right before the move stays, the action skipped",
              fired == [True] and result.get("result") == "skipped" and empty.exists())
    if os.name == "nt":
        late_written_tests(ctx, inventory, clean, repo, host, base)
        return  # Windows holds no handle: its claim compares the name's own lstat with the plan's
    # a write the held handle shows, whatever the quarantined name still showed a moment before, stops it
    full = repo / "artifacts/full.bin"
    full.write_bytes(b"bytes")
    plan_path, sha = one_action(inventory, repo, "full.bin", base / "written.json")
    real_fstat, moved = os.fstat, []

    class Grown:
        def __init__(self, info):
            self._info, self.st_size = info, info.st_size + 48

        def __getattr__(self, name):
            return getattr(self._info, name)

    def moving(source, destination, *args, **kwargs):
        if norm(source) == norm(full):
            moved.append(True)
        return rename(source, destination, *args, **kwargs)
    with mock.patch.object(os, "rename", moving), \
            mock.patch.object(os, "fstat", lambda fd: Grown(real_fstat(fd)) if moved else real_fstat(fd)):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet)).get("full.bin", {})
    ctx.check("a file the held handle shows written after the move stays, though its name showed the old size",
              moved == [True] and result.get("result") == "skipped" and full.exists())
    # a file swapped for a FIFO after the last probe is never opened: opening its read end would let a
    # writer blocked on it go on writing into a pipe nobody reads
    fifo = repo / "artifacts/pipe.bin"
    fifo.write_bytes(b"bytes")
    plan_path, sha = one_action(inventory, repo, "pipe.bin", base / "fifo.json")
    real_open, opened = os.open, []

    def swapped(paths):
        fifo.unlink()
        os.mkfifo(fifo)
        return quiet(paths)

    def watching(path, flags, *args, **kwargs):
        with contextlib.suppress(OSError):
            if stat.S_ISFIFO(os.lstat(path).st_mode):
                opened.append(str(path))
        return real_open(path, flags, *args, **kwargs)
    with mock.patch.object(os, "open", watching):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=swapped)).get("pipe.bin", {})
    ctx.check("a file swapped for a FIFO after the last probe is skipped without being opened",
              not opened and result.get("result") == "skipped" and stat.S_ISFIFO(os.lstat(fifo).st_mode))
    # a FIFO that takes the name right before the move is moved, seen, and moved back, never opened
    late = repo / "artifacts/late.bin"
    with contextlib.suppress(FileNotFoundError):  # gone as applied, or a FIFO a failing check left
        late.unlink()
    late.write_bytes(b"bytes")
    plan_path, sha = one_action(inventory, repo, "late.bin", base / "late-rename.json")
    moved_in, opened = [], []

    def swapping(source, destination, *args, **kwargs):
        if norm(source) == norm(late) and not moved_in:
            moved_in.append(True)
            late.unlink()
            os.mkfifo(late)
        return rename(source, destination, *args, **kwargs)
    with mock.patch.object(os, "rename", swapping), mock.patch.object(os, "open", watching):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet)).get("late.bin", {})
    ctx.check("a FIFO that takes the name right before the move is moved back unopened, the action skipped",
              moved_in == [True] and not opened and result.get("result") == "skipped"
              and stat.S_ISFIFO(os.lstat(late).st_mode))
    late_written_tests(ctx, inventory, clean, repo, host, base)


def late_written_tests(ctx, inventory, clean, repo, host, base):
    """What a writer does to a claimed file after the claim checked it, before it goes, stops the delete:
    new bytes of the same size under the old mtime, or an extended attribute on an empty file."""
    real = clean.collect
    for name, label in (("rewritten.bin", "rewritten to other bytes of the same size, its mtime put back"),
                        ("tagged.bin", "given an extended attribute")):
        victim = repo / "artifacts" / name
        victim.write_bytes(b"bytes" if name == "rewritten.bin" else b"")
        plan_path, sha = one_action(inventory, repo, name, base / f"{name}.json")
        done = []

        def collecting(action, pairs, *args, **kwargs):
            for place, _ in pairs:
                info = os.lstat(place)
                if name == "rewritten.bin":
                    Path(place).write_bytes(b"BYTES")
                    os.utime(place, ns=(info.st_atime_ns, info.st_mtime_ns))
                    done.append(True)
                elif sys.platform == "darwin":
                    done.append(subprocess.run(["xattr", "-w", "org.example.kept", "v", str(place)]).returncode == 0)
                elif hasattr(os, "setxattr"):
                    with contextlib.suppress(OSError):
                        os.setxattr(place, "user.kept", b"v")
                        done.append(True)
            return real(action, pairs, *args, **kwargs)
        with mock.patch.object(clean, "collect", collecting):
            result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet)).get(name, {})
        if done == [True]:
            ctx.check(f"a claimed file {label} after the claim stays, the action skipped",
                      result.get("result") == "skipped" and victim.exists())


def atomic_save_tests(ctx, inventory, clean, base):
    """A file action claims each file before it goes: it moves the name into quarantine and deletes it only
    once the moved file is still the one the plan measured, with the same bytes. An editor's atomic save, or
    an in-place rewrite that keeps size and mtime, that lands right before the move is moved back and the
    action skipped; one that lands right before the delete writes a new file under the old name, which
    stays."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)
    rename, unlink, replace = os.rename, os.unlink, os.replace
    new = b"the editor's new version\n"

    def saved(victim):  # write a new version beside the file, then put it over the old one
        temporary = victim.with_name(victim.name + ".swp")
        temporary.write_bytes(new)
        replace(temporary, victim)  # Windows' rename never replaces; editors replace there

    def rewritten(victim):  # other bytes of the same size, written in place, the mtime put back
        info = os.lstat(victim)
        with open(victim, "r+b") as handle:
            handle.write(b"\0" * info.st_size)
        os.utime(victim, ns=(info.st_atime_ns, info.st_mtime_ns))

    def attempt(label, name, victim, when):
        (repo / "artifacts").mkdir(exist_ok=True)
        (repo / ".cache").mkdir(exist_ok=True)
        (repo / "artifacts/old.bin").write_bytes(b"\1" * 64)
        for log in ("a.log", "b.log"):
            (repo / ".cache" / log).write_bytes(log.encode() * 8)
        plan_path, sha = one_action(inventory, repo, name, base / (label + ".json"))
        fired = []

        def hooked_rename(source, destination, *args, **kwargs):
            if when in ("rename", "rewrite") and not fired and norm(source) == norm(victim):
                fired.append(when)
                saved(victim) if when == "rename" else rewritten(victim)
            return rename(source, destination, *args, **kwargs)

        def hooked_unlink(path, *args, **kwargs):
            if when == "unlink" and not fired and Path(path).name == victim.name:
                fired.append(when)
                saved(victim)
            return unlink(path, *args, **kwargs)
        with mock.patch.object(os, "rename", hooked_rename), mock.patch.object(os, "unlink", hooked_unlink):
            result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))[name]
        unit = [repo / "artifacts/old.bin"] if name == "old.bin" else [repo / ".cache/a.log", repo / ".cache/b.log"]
        kept = {path.name: path.read_bytes() for path in unit if path.is_file()}
        for path in (repo / "artifacts/old.bin", repo / ".cache/a.log", repo / ".cache/b.log"):
            path.unlink(missing_ok=True)
        return result, kept, fired
    result, kept, fired = attempt("save-before-move", "old.bin", repo / "artifacts/old.bin", "rename")
    ctx.check("a file an editor saves over right before the cleaner moves it is moved back, the action skipped",
              fired == ["rename"] and result["result"] == "skipped" and kept.get("old.bin") == new)
    result, kept, fired = attempt("rewrite-before-move", "old.bin", repo / "artifacts/old.bin", "rewrite")
    ctx.check("a file rewritten in place right before the move, its size and mtime kept, is moved back and skipped",
              fired == ["rewrite"] and result["result"] == "skipped" and kept.get("old.bin") == b"\0" * 64)
    result, kept, fired = attempt("save-before-delete", "old.bin", repo / "artifacts/old.bin", "unlink")
    ctx.check("a file an editor saves under the old name right before the delete stays; the approved one goes",
              fired == ["unlink"] and result["result"] == "applied" and kept.get("old.bin") == new)
    result, kept, fired = attempt("member-save-before-move", "*", repo / ".cache/b.log", "rename")
    ctx.check("a group whose member is saved over right before its move puts every member back and is skipped",
              fired == ["rename"] and result["result"] == "skipped"
              and kept == {"a.log": b"a.log" * 8, "b.log": new})
    result, kept, fired = attempt("member-save-before-delete", "*", repo / ".cache/b.log", "unlink")
    ctx.check("a member an editor saves under the old name right before the delete stays",
              fired == ["unlink"] and result["result"] == "applied" and kept == {"b.log": new})


def other_volume_tests(ctx, inventory, clean, base):
    """A file on another volume than the controlled root cannot move into its quarantine, so its action is
    refused and the file kept: it is never unlinked in place instead."""
    import types
    repo = small_repo(base / "repo")
    (repo / "artifacts").mkdir()
    (repo / "artifacts/far.bin").write_bytes(b"\1" * 64)
    target, real = norm(repo / "artifacts/far.bin"), os.lstat

    def elsewhere(path, *args, **kwargs):  # far.bin reads as on another device, for the plan and the run alike
        info = real(path, *args, **kwargs)
        if isinstance(path, (str, os.PathLike)) and norm(path) == target:
            fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
            return types.SimpleNamespace(**dict(fields, st_dev=info.st_dev + 1))
        return info
    with mock.patch.object(os, "lstat", elsewhere):
        plan_path, sha = one_action(inventory, repo, "far.bin", base / "far.json")
        result = outcomes(clean.apply(plan_path, sha, fixture_host(base, repo), apply=True, probe=quiet))["far.bin"]
    ctx.check("a file on another volume than the controlled root is refused, never unlinked in place",
              result["result"] == "refused" and "volume" in result.get("reason", "") and target.is_file())


def approved_head_tests(ctx, inventory, clean, base):
    """A worktree goes only with the HEAD its plan approved, still inside one of the plan's integration refs,
    checked when its index is copied and again right before git drops it; nothing recaptures that baseline.
    Git's own record of the worktree is copied into the run's archive before git drops it."""
    repo = small_repo(base / "repo")
    host = fixture_host(base, repo)

    def run(*args):
        return subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", *args],
                              capture_output=True, check=True, text=True).stdout.strip()

    def listed(name):
        return any(Path(w["worktree"]).name == name for w in inventory.worktrees(repo))
    tree = repo / ".cache/worktrees/moved"
    git(repo, "worktree", "add", "-q", "--detach", str(tree), "main")
    plan_path, sha = one_action(inventory, repo, "moved", base / "moved.json")
    approved = run("-C", str(tree), "rev-parse", "HEAD")
    real, made = clean.checkout_changed, []

    def then_commit(action, target):  # a commit on the same tree, right after the first check
        found = real(action, target)
        made.append(run("-C", str(target), "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "only on this HEAD"))
        git(target, "update-ref", "--no-deref", "HEAD", made[-1])
        return found
    with mock.patch.object(clean, "checkout_changed", then_commit):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["moved"]
    ctx.check("a worktree whose HEAD moved to a new commit of the same tree after the first check is skipped",
              result["result"] == "skipped" and listed("moved") and made != [] and made[0] != approved
              and run("-C", str(tree), "rev-parse", "HEAD") == made[0])

    only = run("-C", str(repo), "commit-tree", "main^{tree}", "-p", "main", "-m", "reached by origin/main alone")
    git(repo, "update-ref", "refs/remotes/origin/main", only)
    rewound = repo / ".cache/worktrees/rewound"
    git(repo, "worktree", "add", "-q", "--detach", str(rewound), only)
    plan_path, sha = one_action(inventory, repo, "rewound", base / "rewound.json")
    moved = clean.quarantine

    def rewind(target, host, slot):  # the integration ref leaves HEAD behind after the index was copied
        git(repo, "update-ref", "refs/remotes/origin/main", "main")
        return moved(target, host, slot)
    with mock.patch.object(clean, "quarantine", rewind):
        result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["rewound"]
    ctx.check("a worktree whose HEAD no integration ref holds any longer is moved back and skipped",
              result["result"] == "skipped" and listed("rewound") and (rewound / "src.txt").is_file())

    plain = repo / ".cache/worktrees/plain"
    git(repo, "worktree", "add", "-q", "--detach", str(plain), "main")
    plan_path, sha = one_action(inventory, repo, "plain", base / "plain.json")
    head = run("-C", str(plain), "rev-parse", "HEAD")
    result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["plain"]
    kept = [p for p in (host["archive"] / sha[:16]).rglob("HEAD") if p.parent.name == "plain"]
    ctx.check("git's record of a worktree is copied into the run's archive before git drops it",
              result["result"] == "applied" and not listed("plain")
              and [p.read_text(encoding="utf-8").strip() for p in kept] == [head])


def hidden_change_tests(ctx, inventory, clean, base):
    """An entry flagged assume-unchanged or skip-worktree hides its edits from git status: such a worktree is
    a review item, never removed as clean, and apply finds the flag again even in a plan that lost it. The
    archive's own git add honours the same flags, so it is never archived either."""
    repo = small_repo(base / "repo")
    trees = repo / ".cache/worktrees"
    for name, flag in (("assumed", "--assume-unchanged"), ("skipped", "--skip-worktree")):
        git(repo, "worktree", "add", "-q", "--detach", str(trees / name), "main")
        (trees / name / "src.txt").write_text("edited where git does not look\n", encoding="utf-8")
        git(trees / name, "update-index", flag, "src.txt")
    plan = inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet))
    entries = {Path(a["path"]).name: a for a in plan["actions"]}
    for name in ("assumed", "skipped"):
        ctx.check(f"a worktree hiding edits behind an index flag is a review item ({name})",
                  entries[name]["action"] == "review" and "hidden_changes" in entries[name]["reasons"])
    plan_path = base / "plan.json"
    approve(plan_path, plan)
    reviews = base / "reviews.json"
    reviews.write_text(json.dumps([{"path": str(trees / "assumed"), "decision": "archive-worktree-then-remove",
                                    "reason": "fixture"}]), encoding="utf-8")
    ctx.rejects("a review cannot archive a worktree whose index hides edits", clean.Refused,
                lambda: clean.decide(plan_path, reviews, base / "never.json"))
    forged = json.loads(plan_path.read_text(encoding="utf-8"))
    for action in forged["actions"]:
        if action["kind"] == "worktree":  # an approved plan that lost the reason: apply finds the flag again
            action.update(action={"assumed": "git worktree remove"}.get(Path(action["path"]).name,
                                                                        "archive-worktree-then-remove"), reasons=[])
    forged_path = base / "forged.json"
    report = outcomes(clean.apply(forged_path, approve(forged_path, forged), fixture_host(base, repo),
                                  apply=True, probe=quiet))
    for name in ("assumed", "skipped"):
        ctx.check(f"apply skips a worktree whose index hides edits, the edits kept ({name})",
                  report[name]["result"] == "skipped" and (trees / name / "src.txt").read_text(encoding="utf-8")
                  == "edited where git does not look\n")


def registered_repo_tests(ctx, inventory, clean, base):
    """A registered repository whose .git is missing is held whole and stands for the run; it is never
    scanned as a plain directory."""
    repo = small_repo(base / "repo")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan(inventory.repo_root(repo), probe=quiet)))
    (repo / ".git").rename(base / "git-away")
    try:
        roots = inventory.repo_root(repo)
        report = clean.apply(plan_path, sha, fixture_host(base, repo), probe=quiet)
    finally:
        (base / "git-away").rename(repo / ".git")
    ctx.check("a registered repository without its .git is held whole, never a plain root",
              [r["kind"] for r in roots] == ["protected"])
    ctx.check("while a registered repository's .git is missing, nothing in it is deleted",
              all(a["result"] in ("untouched", "refused") for a in report["actions"])
              and (repo / ".cache/build").is_dir())


def approval_tests(ctx, inventory, clean, base):
    """apply needs --approve before anything else, in the CLI and in ready(); and the CLI hands the plan it
    checked to the run, so the file is read once."""
    import contextlib
    import io
    repo = small_repo(base / "repo")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))
    roots = cli_host(base / "cli", repo)
    leases = []

    def lease(*args, **kwargs):
        leases.append(args)
        return contextlib.nullcontext()
    with mock.patch.object(clean.budget, "Lease", lease), \
            mock.patch.object(sys, "argv", ["clean.py", "apply", str(plan_path), "--apply", "--host", "fixture"]), \
            mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(roots)}), \
            mock.patch.object(clean.os, "geteuid", return_value=0, create=True), \
            contextlib.redirect_stderr(io.StringIO()):
        ctx.rejects("the CLI refuses apply without --approve", (SystemExit, clean.Refused), clean.main)
    ctx.equal("without --approve the CLI refuses before it takes the slot", leases, [])
    ctx.rejects("ready() refuses to apply a plan without an approval", clean.Refused,
                lambda: clean.ready(plan_path, None, True, probe=quiet))

    class Swapping:  # the plan file changes once the slot is held
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            plan_path.write_text('{"format": 2, "dry_run": true, "actions": []}', encoding="utf-8")

        def __exit__(self, *exc):
            return False
    shown = io.StringIO()
    with mock.patch.object(clean.budget, "Lease", Swapping), \
            mock.patch.object(sys, "argv", ["clean.py", "apply", str(plan_path), "--approve", sha, "--apply",
                                            "--host", "fixture"]), \
            mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(roots)}), \
            mock.patch.object(inventory, "default_probe", quiet), \
            mock.patch.object(clean.os, "geteuid", return_value=0, create=True), \
            contextlib.redirect_stdout(shown):
        try:
            status = clean.main()
        except clean.Refused:
            status = None
    ctx.check("the CLI applies the plan it checked, whatever the file holds once the slot is taken",
              status == 0 and not (repo / ".cache/build").exists())


def nested_format_tests(ctx, inventory, clean, base):
    """The format check covers every nested field an action's kind is read for, so a malformed one late in
    the plan stops the run before the first action."""
    repo = small_repo(base / "repo")
    (repo / ".cache/first").mkdir(parents=True)
    (repo / ".cache/first/.rustc_info.json").write_text("{}", encoding="utf-8")
    git(repo, "worktree", "add", "-q", "--detach", str(repo / ".cache/second"), "main")
    receipt = repo / "artifacts/CORE-982/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_bytes(b'{"run": 1}\n')
    text = f"回條 `artifacts/CORE-982/run/receipt.json` SHA-256 `{hashlib.sha256(receipt.read_bytes()).hexdigest()}`。\n"
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo",
                                           "receipts": inventory.receipt_refs(text)}], probe=quiet))
    plan["actions"].sort(key=lambda a: Path(a["path"]).name != "first")
    named = {Path(a["path"]).name: a for a in plan["actions"]}
    ctx.check("the fixture plans the first unit, a worktree and a unit preserving a receipt",
              named["first"]["action"] == "delete" and named["second"]["action"] == "git worktree remove"
              and named["CORE-982"]["preserve"] != [])
    for label, name, spoil in (
            ("a worktree's repository given as a list", "second", lambda a: a["git"].update(repo=["x"])),
            ("a worktree's HEAD given as a number", "second", lambda a: a["git"].update(head=7)),
            ("a worktree's integration refs given as text", "second",
             lambda a: a["git"].update(integration_refs="refs/remotes/origin/main")),
            ("a fingerprint's file count given as text", "second", lambda a: a["fingerprint"].update(files="many")),
            ("a preserved receipt's size given as text", "CORE-982", lambda a: a["preserve"][0].update(bytes="x")),
            ("a preserved receipt's source given as a list", "CORE-982",
             lambda a: a["preserve"][0].update(source=["x"]))):
        spoiled = json.loads(json.dumps(plan))
        spoil(next(a for a in spoiled["actions"] if Path(a["path"]).name == name))
        path = base / (label.replace(" ", "-").replace("'", "") + ".json")
        sha = approve(path, spoiled)
        try:
            clean.apply(path, sha, fixture_host(base, repo), apply=True, probe=quiet)
            refused = False
        except clean.Refused:
            refused = True
        except Exception:  # met the malformed field halfway through the run
            refused = False
        ctx.check(f"a plan with {label} in a later action is refused before the first action",
                  refused and (repo / ".cache/first").is_dir())


def staging_failure_tests(ctx, inventory, clean, base):
    """A failure while clearing an action's staging copies is recorded beside the action's own result: the
    report keeps what was removed, the bytes freed and the quarantine, and the CLI exits non-zero."""
    import contextlib
    import io
    repo = small_repo(base / "repo")
    body = b'{"run": 1}\n'
    receipt = repo / "artifacts/CORE-983/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_bytes(body)
    (repo / "artifacts/CORE-983/run/bulk.bin").write_bytes(b"\1" * 4096)
    text = f"回條 `artifacts/CORE-983/run/receipt.json` SHA-256 `{hashlib.sha256(body).hexdigest()}`。\n"
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo",
                                           "receipts": inventory.receipt_refs(text)}], probe=quiet))
    remove = clean.budget.inventory_remove

    def busy(path):
        if ".staging" in Path(path).parts:
            raise OSError("staging busy")
        return remove(path)
    plan_path = base / "plan.json"
    sha = approve(plan_path, plan)
    with mock.patch.object(clean.budget, "inventory_remove", busy):
        try:
            report = clean.apply(plan_path, sha, fixture_host(base, repo), apply=True, probe=quiet)
        except OSError:
            report = None
    entry = outcomes(report)["CORE-983"] if report else {}
    ctx.check("a staging failure after an action removed its unit keeps the report, the action's result and its "
              "freed bytes", report is not None and entry.get("result") == "applied" and not receipt.exists()
              and entry.get("freed_bytes", 0) > 0 and report["freed_bytes"] > 0 and "in_quarantine" in report
              and "staging busy" in entry.get("staging", ""))

    receipt.parent.mkdir(parents=True)
    receipt.write_bytes(body)
    (repo / "artifacts/CORE-983/run/bulk.bin").write_bytes(b"\1" * 4096)
    plan_path = base / "cli-plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan(
        [{"path": str(repo), "kind": "git-repo", "receipts": inventory.receipt_refs(text)}], probe=quiet)))
    shown = io.StringIO()
    with mock.patch.object(clean.budget, "inventory_remove", busy), \
            mock.patch.object(sys, "argv", ["clean.py", "apply", str(plan_path), "--approve", sha, "--apply",
                                            "--host", "fixture"]), \
            mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(cli_host(base / "cli", repo))}), \
            mock.patch.object(inventory, "default_probe", quiet), \
            mock.patch.object(clean.os, "geteuid", return_value=0, create=True), \
            contextlib.redirect_stdout(shown):
        try:
            status = clean.main()
        except OSError:
            status = None
    lines = shown.getvalue().strip().splitlines()
    printed = json.loads(lines[-1]) if lines else {}
    ctx.check("a staging failure makes the CLI exit non-zero, its summary still naming what went",
              status not in (0, None) and printed.get("results", {}).get("applied") == 1
              and printed.get("freed_bytes", 0) > 0 and "in_quarantine" in printed)


def archived_projection_tests(ctx, clean):
    """An archived copy is a file of its own for every name archived, counted apart from the inode bytes a
    delete frees."""
    kept_elsewhere = {"action": "extract-all-then-delete", "bytes": 0, "unshared_bytes": 0,
                      "shared": [[1, 9, 4096, 1, 2]], "preserve": []}
    ctx.equal("archiving one name of a file another unit keeps frees nothing and adds its copy",
              clean.projection({"totals": {"all": 4096}, "actions": [kept_elsewhere]}), (0, 8192))
    both = {"action": "extract-all-then-delete", "bytes": 4096, "unshared_bytes": 0,
            "shared": [[1, 9, 4096, 2, 2]], "preserve": []}
    ctx.equal("archiving both names of one file frees the file once and adds a copy per name",
              clean.projection({"totals": {"all": 4096}, "actions": [both]}), (4096, 8192))


def hard_link_run_tests(ctx, inventory, clean, base):
    """Within one run, removing one name of a file changes the change time and link count its other names
    show. A later action holding another name accepts exactly that change, from a file or a directory
    action, and nothing else."""
    repo = small_repo(base / "repo")
    (repo / "artifacts/dir-a").mkdir(parents=True)
    for first, second in (("one.bin", "two.bin"), ("dir-a/x.bin", "three.bin"), ("pair-a.bin", "pair-b.bin")):
        (repo / "artifacts" / first).write_bytes(first.encode().ljust(4096, b"\1"))
        os.link(repo / "artifacts" / first, repo / "artifacts" / second)
    size = file_bytes(repo / "artifacts/one.bin")
    plan_path = base / "plan.json"
    sha = approve(plan_path, inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet)))

    def touching(paths):  # pair-b.bin changes once its other name is gone: rewritten in place, mtime kept
        if any(Path(p).name == "pair-b.bin" for p in paths):
            victim = repo / "artifacts/pair-b.bin"
            info = os.lstat(victim)
            with open(victim, "r+b") as handle:
                handle.write(b"\2" * 8)
            os.utime(victim, ns=(info.st_atime_ns, info.st_mtime_ns))
        return quiet(paths)
    report = outcomes(clean.apply(plan_path, sha, fixture_host(base, repo), apply=True, probe=touching))
    went = {name: report[name]["result"] for name in ("one.bin", "two.bin", "dir-a", "three.bin", "pair-a.bin")}
    if os.name == "nt":  # a change time is read only through a name there, so the run cannot see past its own
        ctx.equal("on Windows a later action holding another name of a file this run removed is skipped", went,
                  {"one.bin": "applied", "two.bin": "skipped", "dir-a": "applied", "three.bin": "skipped",
                   "pair-a.bin": "applied"})
        return
    ctx.equal("a later action accepts the change this run's own removal made to its file's other name", went,
              {name: "applied" for name in went})
    ctx.check("a file freed by removing its last name counts once in the freed bytes",
              sum(report[name].get("freed_bytes", 0) for name in went) == 2 * size)
    ctx.check("any other change to a name whose file this run touched still skips its action, the name kept",
              report["pair-b.bin"]["result"] == "skipped" and (repo / "artifacts/pair-b.bin").is_file())


def linked_temporary_tests(ctx, inventory, clean, base):
    """Every directory a cleanup creates, the temporary git index under env_root/tmp and the quarantine, is
    created only once its path is checked to hold no link, so nothing lands where a link points."""
    repo = small_repo(base / "repo")
    plain = repo / ".cache/worktrees/plain"
    git(repo, "worktree", "add", "-q", "--detach", str(plain), "main")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    (base / "real-env").mkdir()
    dir_link(base / "env-link", base / "real-env")
    plan_path, sha = one_action(inventory, repo, "plain", base / "plain.json")
    host = dict(fixture_host(base, repo), env_root=base / "env-link")
    result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["plain"]
    ctx.check("an env_root reached through a link gets no temporary index, and the worktree stays",
              result["result"] in ("failed", "refused") and os.listdir(base / "real-env") == []
              and any(Path(w["worktree"]).name == "plain" for w in inventory.worktrees(repo)))
    (base / "real-parent").mkdir()
    dir_link(base / "parent-link", base / "real-parent")
    plan_path, sha = one_action(inventory, repo, "build", base / "build.json")
    host = dict(fixture_host(base, repo), controlled_root=base / "parent-link/controlled")
    result = outcomes(clean.apply(plan_path, sha, host, apply=True, probe=quiet))["build"]
    ctx.check("a controlled root below a link gets no quarantine, and the unit stays",
              result["result"] in ("failed", "refused") and os.listdir(base / "real-parent") == []
              and (repo / ".cache/build").is_dir())


def fixture_tool(command):
    """The program a command runs: a bare name, or on Windows the path check.py found it at."""
    return Path(str(command[0])).stem


def fixture_version(command):
    """A fixture toolchain's answer to --version, or to rustc -vV, which also names the host a build
    key reads."""
    return fixture_tool(command) + " 1.96.0 (fixture)" + ("\nhost: fixture-host" if "-vV" in command else "")


def environment_tests(ctx, root):
    sys.path.insert(0, str(root / "ci"))
    check = load(root, "ci/check.py", "check_module")
    saved = dict(os.environ)
    try:
        os.environ.update({name: "/controlled/" + name for name in
                           ("CARGO_TARGET_DIR", "CARGO_HOME", "UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache",
                            "TMPDIR", "ELECTRON_CACHE", "ELECTRON_BUILDER_CACHE", "PLAYWRIGHT_BROWSERS_PATH",
                            "YUKI_E2E_OUTPUT", "AWS_SECRET_ACCESS_KEY")}, CARGO_BUILD_JOBS="1")
        env = check.clean_environment()
    finally:
        os.environ.clear()
        os.environ.update(saved)
    for name in ("CARGO_TARGET_DIR", "UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache", "TMPDIR",
                 "ELECTRON_CACHE", "ELECTRON_BUILDER_CACHE", "PLAYWRIGHT_BROWSERS_PATH", "YUKI_E2E_OUTPUT"):
        # Windows folds environment names to upper case.
        value = next((v for k, v in env.items() if k.upper() == name.upper()), None)
        ctx.equal("card environment passes " + name, value, "/controlled/" + name)
    ctx.check("card environment still drops unrelated secrets", "AWS_SECRET_ACCESS_KEY" not in env)
    ctx.equal("card builds are not incremental: CI never reuses incremental state, which doubles a target",
              env.get("CARGO_INCREMENTAL"), "0")
    ctx.equal("card environment passes CARGO_BUILD_JOBS, which a memory-capped platform sets",
              next((v for k, v in env.items() if k.upper() == "CARGO_BUILD_JOBS"), None), "1")


KILLED_WRITER = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
import budget
def die(*args, **kwargs):
    os._exit(9)
json.dump = json.dumps = die
budget.Lease(sys.argv[2], "killed-while-writing", budget.load_policy()).acquire(timeout=0)
"""

CONTENDER = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
import budget
marker = os.path.join(sys.argv[2], "holding")
for _ in range(3):
    lease = budget.Lease(sys.argv[2], "contender-" + sys.argv[3], budget.load_policy())
    lease.acquire(timeout=60)
    try:
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        print("two holders", flush=True)
        os._exit(3)
    time.sleep(0.02)
    os.unlink(marker)
    lease.release()
print("done", flush=True)
"""


def dead_holder(budget):
    """The lease of a process on this machine that has exited."""
    import socket
    gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    return json.dumps({"owner": "dead", "platform": budget.platform_name(), "machine": socket.gethostname(),
                       "pid": int(gone.stdout), "heartbeat": time.time(), "started": "", "open_stages": []})


def slot_tests(ctx, root, budget, policy, base):
    """B1 and B9: a stale slot passes to exactly one waiter, and a holder never writes another
    holder's generation."""
    from unittest import mock
    work = base / "slot"

    # Two waiters judged the same dead holder, here the lease of the format before generations, read
    # as generation 0. A takes over first; B then acts on what it saw earlier.
    race = work / "race"
    race.mkdir(parents=True)
    (race / "lease.json").write_text(dead_holder(budget), encoding="utf-8")
    first, second = budget.Lease(race, "A", policy), budget.Lease(race, "B", policy)
    first.acquire(timeout=0)
    holder = (race / "lease.1").read_bytes()
    seen = []
    real_current, real_running = budget.Lease.current, budget.Lease._others_running

    def earlier(self):
        if self is second and not seen:
            seen.append("current")
            return 0
        return real_current(self)

    def nothing_ran(self, *args, **kwargs):
        if self is second and seen == ["current"]:
            seen.append("running")
            return []
        return real_running(self, *args, **kwargs)
    with mock.patch.object(budget.Lease, "current", earlier), \
            mock.patch.object(budget.Lease, "_others_running", nothing_ran):
        outcome = attempt(second, 0.5)
    ctx.check("a waiter acting on a stale lease it read earlier leaves the new holder alone",
              first.held and outcome == "busy" and not second.held and (race / "lease.1").read_bytes() == holder
              and not (race / "lease.2").exists())
    second.release()
    first.release()

    # A waiter that judged the old holder gone while it still ran takes the slot. The old holder
    # must notice, and its late writes must not reach the new generation.
    late = work / "late"
    old = budget.Lease(late, "old", policy)
    old.acquire(timeout=0)
    with mock.patch.object(budget.Lease, "_running", lambda self, n, holder: None):
        new = budget.Lease(late, "new", policy)
        new.acquire(timeout=0)
    replaced = {name: (late / name).read_bytes() for name in ("lease.1", "lease.1.beat")}
    kept = old.still_held()
    old.open_stage("late-stage")
    old.close_stage("late-stage")
    old.release()
    ctx.check("a holder that sees a newer generation knows it lost the slot", kept is False and bool(old.lost))
    ctx.check("an old holder's stage updates and release leave the new holder's generation as it was",
              new.held and all((late / name).read_bytes() == data for name, data in replaced.items())
              and not (late / "lease.1.released").exists())
    new.release()
    after = budget.Lease(late, "after", policy)
    ctx.check("the new holder's release frees the slot",
              (late / "lease.1.released").exists() and attempt(after, 0) == "held" and after.generation == 2)
    after.release()

    # A lease without content counts as stale once it is older than the threshold, never before.
    empty = work / "empty"
    empty.mkdir()
    (empty / "lease.0").write_bytes(b"")
    ctx.equal("a fresh empty lease is waited for, not taken", attempt(budget.Lease(empty, "eager", policy), 0), "busy")
    old_enough = time.time() - policy["lease"]["stale_seconds"] - 10
    os.utime(empty / "lease.0", (old_enough, old_enough))
    patient = budget.Lease(empty, "patient", policy)
    attempt(patient, 0)
    ctx.check("an empty lease older than the stale threshold is recovered", patient.held and patient.generation == 1)
    patient.release()

    # A process killed while it writes its lease leaves the slot free, not held by nobody.
    killed = work / "killed"
    script = base / "killed-writer.py"
    script.write_text(KILLED_WRITER, encoding="utf-8")
    subprocess.run([sys.executable, str(script), str(root / "ci/v4"), str(killed)], capture_output=True)
    after = budget.Lease(killed, "after-kill", policy)
    attempt(after, 0)
    ctx.check("a holder killed while writing its lease leaves the slot free", after.held)
    after.release()

    # release() waits for a heartbeat in flight, so none is written once the generation has ended.
    beating = work / "beating"
    fast = dict(policy, lease=dict(policy["lease"], heartbeat_seconds=0.001))
    quick = budget.Lease(beating, "quick", fast)
    quick.acquire(timeout=0)
    time.sleep(0.2)
    quick.release()
    last = (beating / "lease.0.beat").read_bytes()
    time.sleep(0.1)
    ctx.check("a released generation ends and its heartbeat stops, even with a beat in flight",
              (beating / "lease.0.released").exists() and (beating / "lease.0.beat").read_bytes() == last
              and not list(beating.glob("*.tmp")))

    # Four processes contend for a slot whose holder died; no two of them ever hold it at once.
    crowd = work / "crowd"
    crowd.mkdir()
    (crowd / "lease.json").write_text(dead_holder(budget), encoding="utf-8")
    script = base / "contender.py"
    script.write_text(CONTENDER, encoding="utf-8")
    contenders = [subprocess.Popen([sys.executable, str(script), str(root / "ci/v4"), str(crowd), str(n)],
                                   stdout=subprocess.PIPE, text=True) for n in range(4)]
    outputs = [p.communicate(timeout=300)[0].strip() for p in contenders]
    ctx.equal("contenders for a dead holder's slot never overlap", outputs, ["done"] * 4)
    log = [json.loads(line) for line in (crowd / "lease-log.jsonl").read_text(encoding="utf-8").splitlines()]
    ctx.equal("the dead holder is recovered exactly once", sum(e["event"] == "recovered" for e in log), 1)
    return {"slot_events": sorted({entry["event"] for entry in log})}


def record_tests(ctx, budget, policy):
    """B4: every stage record holds an in-flight observation and a failure from any step, and
    validate() derives the peak and status from the observations themselves."""
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    work, measure = lasting(counter([10, 20, 30, 0]))
    short = budget.stage("short", work, measure, policy, cleanup=lambda: None)
    ctx.check("a short stage still takes an observation while it runs",
              any(o["at"] == "during" for o in short["observations"]))
    ctx.equal("a short stage sampled once while it works validates", budget.validate(short, policy), [])

    def failing(label):
        def step():
            raise OSError(label + " broke")
        return step
    for label, arguments in (("reclaim", {"reclaim": failing("reclaim"), "cleanup": lambda: None}),
                             ("cleanup", {"cleanup": failing("cleanup")})):
        try:
            record = budget.stage("broken-" + label, lambda: None, counter([warn + 1, 10, 10, 0]), policy, **arguments)
        except OSError:
            record = None
        ctx.check(f"a {label} that raises still yields a failing stage record",
                  record is not None and record["status"] == "fail"
                  and any(label + " broke" in p for p in record["problems"]))
        if record is not None:
            ctx.check(f"a failed {label} still measures after cleanup", isinstance(record["post_cleanup"], int))

    forged = dict(short, observations=[{"at": "pre_stage", "bytes": 0}, {"at": "during", "bytes": h + 1},
                                       {"at": "post_stage", "bytes": 0}, {"at": "post_cleanup", "bytes": 0}],
                  pre_stage=0, post_stage=0, post_cleanup=0, peak_observed=0, over_h=False, status="pass")
    ctx.check("a record stating a peak below its own observations does not validate",
              budget.validate(forged, policy) != [])
    ctx.check("a record passing an observation over H does not validate",
              budget.validate(dict(forged, peak_observed=h + 1), policy) != [])
    unobserved = dict(short, observations=[o for o in short["observations"] if o["at"] != "during"])
    ctx.check("a record without an in-flight observation does not validate",
              budget.validate(unobserved, policy) != [])
    return {"short_stage": short}


def fixture_roots_host(base, name):
    """A host entry in its own roots file, with a stale lease of a dead holder and a temporary file."""
    host = base / name
    controlled = host / "controlled"
    (controlled / "tmp").mkdir(parents=True)
    (controlled / "tmp" / "leftover.bin").write_bytes(b"t" * 64)
    (host / "lock").mkdir()
    roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(controlled)}}, "repos": {}, "protected": [], "toolchains": [],
        "archive": str(host / "archive"), "lock": str(host / "lock")}}}
    (host / "roots.json").write_text(json.dumps(roots), encoding="utf-8")
    return host


def fixture_roots(host):
    """The roots a fixture host's lease records: its controlled root, which is also its env root."""
    return {"controlled_root": str(host / "controlled"), "env_root": str(host / "controlled")}


def ordering_tests(ctx, root, budget, policy, base):
    """B2: a refused or dry-run cleanup takes no slot, so it never runs a recovery that deletes, and a
    recovery never follows a temporary root that is a link."""
    work = base / "ordering"
    work.mkdir()
    plan = work / "plan.json"
    plan.write_bytes(json.dumps({"format": 2, "dry_run": True, "actions": []}).encode())
    approved = hashlib.sha256(plan.read_bytes()).hexdigest()
    for label, arguments in (("a dry run with a wrong digest", ["--approve", "0" * 64]),
                             ("an applied plan with a wrong digest", ["--approve", "0" * 64, "--apply"]),
                             ("an approved dry run", ["--approve", approved])):
        host = fixture_roots_host(work, label.replace(" ", "-"))
        (host / "lock/lease.0").write_text(generation_record(budget, 0, roots=fixture_roots(host)), encoding="utf-8")
        before = lease_files(host / "lock")
        subprocess.run([sys.executable, str(root / "ci/v4/clean.py"), "apply", str(plan), *arguments,
                        "--host", "fixture"], capture_output=True,
                       env=dict(os.environ, YUKI_V4_ROOTS_PATH=str(host / "roots.json")))
        ctx.check(label + " takes no slot and clears no temporary file",
                  (host / "controlled/tmp/leftover.bin").is_file() and lease_files(host / "lock") == before)

    host = fixture_roots_host(work, "linked-tmp")
    outside = work / "outside-tmp"
    outside.mkdir()
    (outside / "precious.txt").write_text("not a temporary\n", encoding="utf-8")
    shutil_rmtree(host / "controlled/tmp")
    dir_link(host / "controlled/tmp", outside)
    (host / "lock/lease.0").write_text(generation_record(budget, 0, roots=fixture_roots(host)), encoding="utf-8")
    lease = budget.Lease(host / "lock", "after-dead", policy, fixture_roots(host))
    recovery = (attempt(lease, 0) == "held" and lease.recovery or [{}])[0]
    ctx.check("a recovery does not follow a temporary root that is a link",
              (outside / "precious.txt").is_file() and "temporary_refused" in recovery
              and not (host / "lock/lease.0.recovered").exists())
    lease.release()


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(path)


def suite_tests(ctx, root, budget, policy, base):
    """B2 and B3: suite.py --k16 refuses before it takes the slot, its exit code fails with either the
    suite or the K16 stage, and over the warning line it runs the real reclaim first."""
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    suite = load(root, "ci/suite.py", "suite_module")
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    work = base / "suite"
    work.mkdir()
    outcomes = {}
    cases = {"over H, suite passes": ([0, h + 1, 0, 0], 0), "suite fails, capacity fine": ([0, 10, 10, 0], 1),
             "over the warning line": ([warn + 1, 10, 10, 10, 0], 0), "both pass": ([0, 10, 10, 0], 0)}
    saved = dict(os.environ)
    try:
        for label, (values, suite_exit) in cases.items():
            host = fixture_roots_host(work, label.replace(" ", "-").replace(",", ""))
            cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
            (cfg["controlled_root"] / "cargo-home/registry").mkdir(parents=True)
            (cfg["controlled_root"] / "cargo-target/debug").mkdir(parents=True)
            (cfg["controlled_root"] / "cargo-target/debug/old.rlib").write_bytes(b"r" * 64)
            out = host / "out"
            work_fn, measure = lasting(counter(values))  # the suite runs until it is sampled once
            with mock.patch.object(budget, "host", return_value=cfg), \
                    mock.patch.object(budget, "fetch_crates", lambda cwd, env: None), \
                    mock.patch.object(budget, "observe_host", side_effect=lambda _, m=measure: m()), \
                    mock.patch.object(budget.inventory, "default_probe", quiet_probe), \
                    mock.patch.object(suite, "run", side_effect=lambda o, w=work_fn, e=suite_exit: (
                        o.mkdir(parents=True, exist_ok=True), (o / "suite.json").write_text("{}"), w())[2] or e):
                code = suite.guarded(out, "fixture")
            record = json.loads((host / "out-k16-stage.json").read_text(encoding="utf-8"))
            outcomes[label] = {"exit": code, "k16": record["status"], "reclaimed": record["reclaimed"],
                               "target_left": (cfg["controlled_root"] / "cargo-target/debug/old.rlib").exists()}
        host = fixture_roots_host(work, "existing-out")
        cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
        (host / "lock/lease.json").write_text(dead_holder(budget), encoding="utf-8")
        (cfg["controlled_root"] / "cargo-home/registry").mkdir(parents=True)
        (host / "out").mkdir()
        with mock.patch.object(budget, "host", return_value=cfg):
            try:
                refused = suite.guarded(host / "out", "fixture")
            except (SystemExit, FileExistsError, ValueError):
                refused = "raised"
    finally:
        os.environ.clear()
        os.environ.update(saved)
    ctx.check("suite --k16 exits non-zero when the K16 stage fails though the suite passed",
              outcomes["over H, suite passes"]["exit"] != 0 and outcomes["over H, suite passes"]["k16"] == "fail")
    ctx.check("suite --k16 exits non-zero and records a failing stage when the suite fails",
              outcomes["suite fails, capacity fine"]["exit"] != 0
              and outcomes["suite fails, capacity fine"]["k16"] == "fail")
    ctx.check("over the warning line the suite reclaims the controlled root's build output first",
              outcomes["over the warning line"]["reclaimed"] and not outcomes["over the warning line"]["target_left"])
    ctx.check("a suite and K16 stage that both pass exit 0", outcomes["both pass"]["exit"] == 0
              and outcomes["both pass"]["target_left"])
    ctx.check("suite --k16 refuses an existing output before it takes the slot",
              refused != 0 and (host / "controlled/tmp/leftover.bin").is_file()
              and not (host / "lock/lease-log.jsonl").exists())
    return outcomes


def build_slot_tests(ctx, root, budget, policy, base):
    """B13: a controlled variable must be absolute, a card that builds runs in the host's build slot
    (taken or inherited by a verified token), and cases find the binary where cargo put it."""
    import re
    import shutil
    from unittest import mock
    work = base / "build-slot"
    host = fixture_roots_host(work, "host")
    controlled = host / "controlled"
    env = budget.controlled_env(policy, controlled)
    here = os.getcwd()
    os.chdir(controlled)
    try:
        relative = budget.check_env(dict(env, TMPDIR="tmp"), policy, controlled)
    finally:
        os.chdir(here)
    ctx.check("a relative TMPDIR is refused, even when checked from inside the controlled root",
              any("TMPDIR" in p for p in relative))

    quick = dict(policy, lease=dict(policy["lease"], wait_seconds=1))
    (host / "policy.json").write_text(json.dumps(quick), encoding="utf-8")
    git = shutil.which("git")
    child = {k: v for k, v in os.environ.items()
             if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "HOME", "USERPROFILE", "LANG", "LC_ALL"}}
    child.update(env, PATH=os.path.dirname(git) if git else "", YUKI_V4_HOST="fixture",
                 YUKI_V4_ROOTS_PATH=str(host / "roots.json"), YUKI_V4_POLICY_PATH=str(host / "policy.json"))
    child.pop("YUKI_V4_LEASE", None)

    def card(name, extra):
        out = work / name
        subprocess.run([sys.executable, str(root / "ci/check.py"), "CORE-005", "--out", str(out)],
                       env=dict(child, **extra), capture_output=True, timeout=120)
        return json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    holder = budget.Lease(host / "lock", "another-build", quick)
    holder.acquire(timeout=0)
    try:
        busy = card("busy", {})
        inherited = card("inherited", {"YUKI_V4_LEASE": holder.token})
        forged = card("forged", {"YUKI_V4_LEASE": "0" * 32})
    finally:
        holder.release()
    taken = card("taken", {})
    ctx.equal("check.py records its commands with {workspace} and {home}, never this machine's paths",
              private_paths([[m.get("command"), m.get("worker_command")] for m in (busy, inherited, forged, taken)],
                            budget.inventory.workspace()), [])
    ctx.check("a card that builds waits for the host's build slot and fails when it stays busy",
              busy["status"] == "failed" and "slot" in (busy["failure"] or ""))
    ctx.check("a card that builds inherits a slot whose live lease carries its token",
              (inherited.get("build_slot") or {}).get("slot") == "inherited"
              and "slot" not in (inherited["failure"] or ""))
    ctx.check("a token that is not the live lease's is refused",
              forged["status"] == "failed" and "slot" in (forged["failure"] or ""))
    log = [json.loads(line) for line in (host / "lock/lease-log.jsonl").read_text(encoding="utf-8").splitlines()]
    probe = budget.Lease(host / "lock", "probe", policy)
    ctx.check("a card that builds takes a free slot itself and releases it",
              (taken.get("build_slot") or {}).get("slot") == "taken" and probe.judge(probe.current())[0] == "ended"
              and any(e["event"] == "released" and e["owner"] == "check:CORE-005" for e in log))

    try:
        from tests.harness.cargo_target import cargo_binary
    except ImportError:
        cargo_binary = None
    exe = "yuki-core.exe" if os.name == "nt" else "yuki-core"
    elsewhere = work / "elsewhere-target"
    checkout = resolved(work / "checkout")  # a checkout of its own: nothing is written into root's target
    found = {}
    if cargo_binary:
        # A build record as ci/check.py writes it: each binary by its path under the target and its bytes.
        record = work / "rust-build.json"
        binaries = {"service": {"path": "ci/" + exe, "sha256": hashlib.sha256(b"service").hexdigest()},
                    "release": {"path": "release/" + exe, "sha256": hashlib.sha256(b"release").hexdigest()}}
        record.write_text(json.dumps({"binaries": binaries}), encoding="utf-8")
        for target in (elsewhere, checkout / "rel-target", checkout / "target"):
            for role, entry in binaries.items():
                (target / entry["path"]).parent.mkdir(parents=True, exist_ok=True)
                (target / entry["path"]).write_bytes(role.encode())
        for label, value in (("absolute", str(elsewhere)), ("relative", "rel-target"), ("unset", None)):
            changed = dict({"CARGO_TARGET_DIR": value} if value else {}, YUKI_RUST_BUILD=str(record))
            with mock.patch.dict(os.environ, changed):
                if value is None:
                    os.environ.pop("CARGO_TARGET_DIR", None)
                found[label] = cargo_binary(checkout)
                found["release " + label] = cargo_binary(checkout, profile="release")
    ctx.check("cases find the binary under an absolute CARGO_TARGET_DIR",
              found.get("absolute") == elsewhere / "ci" / exe)
    ctx.check("a relative CARGO_TARGET_DIR is where cargo, run from the checkout, put it",
              found.get("relative") == checkout / "rel-target" / "ci" / exe)
    ctx.check("without CARGO_TARGET_DIR cases use the checkout's target",
              found.get("unset") == checkout / "target" / "ci" / exe)
    hardcoded = re.compile(r"""(ctx\.root|ROOT)\s*/\s*['"]target['"]?\s*/\s*profile|ctx\.root\s*/\s*['"]target""")
    stale = sorted(f"{folder}/{p.name}" for folder in ("tests/cases", "tests/harness", "ci")
                   for p in (root / folder).glob("[!.]*.py") if hardcoded.search(p.read_text(encoding="utf-8")))
    ctx.equal("no case, harness or CI tool reads the binary from the checkout's own target", stale, [])
    return {"slot_outcomes": {"busy": busy["failure"], "inherited": inherited.get("build_slot"),
                              "taken": taken.get("build_slot")}}


def measurement_tests(ctx, root, budget, inventory, policy, base):
    """B5: a host is measured from one platform root list, each root reached once from whichever side
    holds the slot; a root that cannot be reached or a directory git cannot open fails it."""
    from unittest import mock
    roots = budget.load_roots()
    seen = {}
    for side in ("windows", "linux"):
        with mock.patch.object(budget, "platform_name", return_value=side):
            seen[side] = sorted(str(p).replace("\\", "/") for p in budget.host(roots, "hjw").get("measured", []))
    ctx.equal("from Windows, hjw is its two controlled roots and the shared transfer, once each", seen["windows"],
              ["D:/yuki-v41/transfer", "D:/yuki-v41/windows", "wsl://yuki-v41-ci/var/yuki-v41/linux"])
    ctx.equal("from WSL, hjw is the same three roots, once each", seen["linux"],
              ["/mnt/d/yuki-v41/transfer", "/mnt/d/yuki-v41/windows", "/var/yuki-v41/linux"])

    work = base / "measure"
    sides = {name: work / name for name in ("side-a", "side-b", "transfer")}
    for name, path in sides.items():
        path.mkdir(parents=True)
        if name != "transfer":
            (path / "build.o").write_bytes(b"b" * 100)
    two = {"format": 1, "hosts": {"two": {
        "platforms": {"a": {"controlled_root": str(sides["side-a"]), "transfer": str(sides["transfer"])},
                      "b": {"controlled_root": str(sides["side-b"]), "transfer": str(sides["transfer"])}},
        "repos": {}, "protected": [], "toolchains": [], "archive": str(work / "archive"), "lock": str(work / "lock")}}}
    cfg = budget.host(two, "two")
    totals = [budget.observe_host(cfg) if "measured" in cfg else None for _ in range(3)]
    ctx.check("repeated observations count each side once and never accumulate",
              len(set(totals)) == 1 and totals[0] is not None and totals[0] >= 200)
    shutil_rmtree(sides["side-b"])
    ctx.rejects("a side that cannot be reached fails the observation", OSError, lambda: budget.observe_host(cfg))

    # Windows reads the WSL root through the distribution's own Python, running the same walk().
    inside = budget.walk([sides["side-a"]])
    ran = subprocess.run([sys.executable, "-", str(sides["side-a"])], input=budget.WALK_SCRIPT.encode(),
                         capture_output=True)
    ctx.equal("the walk sent to another platform measures what the local walk does",
              json.loads(ran.stdout) if ran.returncode == 0 else ran.stderr.decode(), inside)
    wsl = {"measured": [str(sides["side-a"]), "wsl://ci-distro/var/ci"], "repos": {},
           "platforms": {"linux": {"wsl_exe": "wsl.exe", "wsl_distribution": "ci-distro", "wsl_user": "ci"}}}
    asked = []

    def distro(answer, code=0):
        def run(command, **kwargs):
            asked.append(command)
            return subprocess.CompletedProcess(command, code, stdout=json.dumps(answer).encode(), stderr=b"no")
        return run
    with mock.patch.object(budget.subprocess, "run", distro({"logical": 1000, "allocated": 1000, "unreadable": []})):
        total = budget.observe_host(wsl)
    ctx.check("a root only WSL can read is measured inside the distribution named in roots.json, once",
              total == max(inside["logical"], inside["allocated"]) + 1000 and len(asked) == 1
              and asked[0][:7] == ["wsl.exe", "--distribution", "ci-distro", "--user", "ci", "--exec", "python3.12"]
              and asked[0][-1] == "/var/ci")
    for label, run in (("a distribution that cannot be reached", distro({}, code=1)),
                       ("an unreadable entry inside the distribution", distro(
                           {"logical": 1, "allocated": 0, "unreadable": ["/var/ci"]}))):
        with mock.patch.object(budget.subprocess, "run", run):
            ctx.rejects(label + " fails the observation", OSError, lambda: budget.observe_host(wsl))

    repo = work / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    with mock.patch.object(budget.inventory, "status_entries", return_value=[("!?", "sealed")]):
        ctx.rejects("a directory git cannot open fails the observation, never counts as zero", OSError,
                    lambda: budget.observe_host(dict(cfg, measured=[], repos={"core": repo})))
    return {"hjw_measured": seen}


RUN_CHECK = """import json, pathlib, sys
out = pathlib.Path(sys.argv[sys.argv.index("--out") + 1])
out.mkdir(parents=True)
(out / "manifest.json").write_text(json.dumps({"status": STATUS}), encoding="utf-8")
sys.exit(CODE)
"""


def fake_snapshot(path, code):
    """A source snapshot whose ci/check.py writes a manifest and exits with code, with the registry
    every yuki-core snapshot carries."""
    files = {"ci/check.py": RUN_CHECK.replace("STATUS", repr("verified" if code == 0 else "failed"))
             .replace("CODE", str(code)).encode(),
             "ci/checks.json": json.dumps({"cards": {"CORE-060": {"builds": True}}}).encode()}
    listed = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    source = {"files": listed, "tree_sha256": hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()}
    path.write_bytes(zipped({**files, ".yuki-source.json": json.dumps(source).encode()}))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def zipped(files):
    import io
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
    return buffer.getvalue()


def driver_tests(ctx, root, budget, policy, base):
    """B6 and B3: the host-side driver takes the slot before it unpacks or measures, reclaims only
    runs of finished or dead holders, records and cleans up a run refused over H, and exits non-zero
    when the card or the K16 stage fails."""
    import contextlib
    import io
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    windows = load(root, "ci/windows.py", "windows_module")
    drive = getattr(windows, "drive", None)
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    work = base / "driver"
    controlled, transfer, lock = work / "controlled", work / "transfer", work / "lock"
    transfer.mkdir(parents=True)
    roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(controlled), "transfer": str(transfer)}},
        "repos": {}, "protected": [], "toolchains": [], "archive": str(work / "archive"), "lock": str(lock)}}}

    def attempt(run_id, code, values, wait=30):
        snapshot = transfer / (run_id + ".zip")
        sent = {"roots": transfer / (run_id + "-roots.json"), "policy": transfer / (run_id + "-policy.json")}
        sent["roots"].write_text(json.dumps(roots), encoding="utf-8")
        sent["policy"].write_text(json.dumps(policy), encoding="utf-8")
        settings = {"run_id": run_id, "zip_sha256": fake_snapshot(snapshot, code), "host": "fixture", "platform": "any",
                    "snapshot": str(snapshot), "mode": "card", "card": "CORE-060", "fault": None,
                    "host_candidate": False, "release_candidate": False, "dirty": False, "wait_seconds": wait,
                    "roots_path": str(sent["roots"]), "policy_path": str(sent["policy"]),
                    **{name + "_sha256": hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sent.items()}}
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed), mock.patch.object(budget.inventory, "default_probe", quiet_probe):
                exit_code = drive(settings, roots=roots, policy=policy, measure=counter(values))
        except Exception as error:
            exit_code = type(error).__name__
        marked = [line for line in printed.getvalue().splitlines() if line.startswith("YUKI-V4-RUN ")]
        report = json.loads(marked[-1][len("YUKI-V4-RUN "):]) if marked else None
        k16 = transfer / (run_id + "-k16.json")
        return {"exit": exit_code, "report": report, "snapshot_left": snapshot.exists(),
                "k16": json.loads(k16.read_text(encoding="utf-8")) if k16.exists() else None,
                "runs": sorted(p.name for p in (controlled / "runs").iterdir()) if (controlled / "runs").exists() else []}

    if drive is None:
        ctx.check("the host-side driver is importable from the snapshot as windows.drive", False)
        return {}
    holder = budget.Lease(lock, "another-run", policy)
    holder.acquire(timeout=0)
    try:
        waited = attempt("waits", 0, [0], wait=0.5)
    finally:
        holder.release()
    ctx.check("a driver that cannot take the slot creates, unpacks and measures nothing",
              waited["exit"] == "Busy" and waited["runs"] == [] and waited["snapshot_left"] and waited["k16"] is None)

    (controlled / "runs/0123dead").mkdir(parents=True)
    (controlled / "runs/0123dead/left.o").write_bytes(b"d" * 32)
    waiting = transfer / "waiting-run.zip"
    waiting.write_bytes(b"a run still waiting for the slot")
    reclaimed = attempt("reclaims", 0, [warn + 1, 10, 10, 10, 0])
    ctx.check("over the warning line the driver removes a finished run's directory and keeps a waiting run",
              reclaimed["k16"] is not None and reclaimed["k16"]["reclaimed"] and reclaimed["runs"] == []
              and waiting.exists())
    ctx.check("a passing run exits 0 and reports the digests of both evidence files",
              reclaimed["exit"] == 0 and reclaimed["report"] is not None
              and reclaimed["report"]["evidence"].get("k16") == hashlib.sha256(
                  (transfer / "reclaims-k16.json").read_bytes()).hexdigest()
              and "out" in reclaimed["report"]["evidence"])

    over = attempt("over-h", 0, [h + 1, h + 1, h + 1])
    ctx.check("a run refused over H still writes its failing K16 record and removes its own snapshot",
              over["exit"] == 1 and over["k16"] is not None and over["k16"]["status"] == "fail"
              and not over["snapshot_left"] and over["runs"] == [])
    failed = attempt("card-fails", 1, [10, 10, 10, 0])
    ctx.check("a failing card makes the driver exit non-zero with a failing stage",
              failed["exit"] == 1 and failed["k16"] is not None and failed["k16"]["status"] == "fail")
    return {name: {k: v for k, v in result.items() if k != "k16"} for name, result in
            (("waited", waited), ("reclaimed", reclaimed), ("over_h", over), ("card_fails", failed))}


def booted_launch(launch, answers_at, stepped=0):
    """Run the Linux launch script with /bin/sh as a distribution that just booted, on a clock of its
    own: systemd answers on its private socket at once, and on the system bus only from second
    answers_at (None: never). A probe the bus does not answer waits out its --timeout, busctl's 25
    seconds when it gives none. After its first reading the wall clock reads stepped seconds behind,
    as when WSL steps it back. Reports whether every probe addressed systemd itself, whether
    systemd-run ran, the launch's exit status, and the second at which it dispatched or gave up."""
    with tempfile.TemporaryDirectory(prefix="yuki-boot-") as work:
        work = Path(work)
        bin_dir = work / "bin"
        bin_dir.mkdir()
        clock, calls = work / "clock", work / "bus-args"
        clock.write_text("1000")
        answers = f'[ $t -ge {1000 + answers_at} ] && exit 0\n' if answers_at is not None else ""
        tools = {
            "systemctl": "exit 0",
            "date": (f'if [ -e "{work}/read" ]; then echo $(($(cat "{clock}") - {stepped})); '
                     f'else touch "{work}/read"; cat "{clock}"; fi'),
            "sleep": f'echo $(($(cat "{clock}") + $1)) > "{clock}"',
            "busctl": (f'echo "$*" >> "{calls}"; t=$(cat "{clock}")\n' + answers
                       + 'w=25; for a in "$@"; do case $a in --timeout=*) w=${a#--timeout=}; w=${w%s};; esac; done\n'
                       + f'echo $((t + w)) > "{clock}"; exit 1'),
            "systemd-run": f'cat "{clock}" > "{work}/ran"',
        }
        for name, body in tools.items():
            (bin_dir / name).write_text("#!/bin/sh\n" + body + "\n")
            (bin_dir / name).chmod(0o755)
        script = work / "launch.sh"
        script.write_text(launch)
        done = subprocess.run(["/bin/sh", str(script)], env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
                              capture_output=True, timeout=60)
        ran = work / "ran"
        probes = calls.read_text().splitlines() if calls.exists() else []
        return {"systemd_pinged": bool(probes) and all("org.freedesktop.systemd1" in a for a in probes),
                "ran": ran.exists(), "exit": done.returncode,
                "at": int((ran if ran.exists() else clock).read_text()) - 1000}


def slot_binding_tests(ctx, budget, policy, base):
    """A checkout outside the workspace expands {workspace} somewhere else and finds a lock of its
    own there, while the env root, under {home}, is the one every checkout shares: such a lock once
    emptied the TMPDIR of a suite running under the real slot. The env root names the one slot that
    may empty it, so a lock it does not name never takes a slot, makes no lock and empties nothing,
    also while the slot is free. One slot still guards each platform's env root."""
    env = base / "binding-env"
    workspace, outside = base / "binding-workspace", base / "binding-outside"
    foreign = getattr(budget, "ForeignSlot", type("NotRaised", (Exception,), {}))

    def lease(root, owner, env_root=env):
        return budget.Lease(root / "lock", owner, policy, {"controlled_root": root, "env_root": env_root})

    def take(held):
        held.acquire(timeout=0)
        held.release()
        return "taken"

    def outcome(held):
        try:
            return take(held)
        except Exception as error:  # the case goes on to its remaining checks
            return type(error).__name__

    holder = lease(workspace, "core:suite")
    holder.acquire(timeout=0)
    try:
        running = env / "tmp" / "yc-running" / "barrier.ready"
        running.parent.mkdir(parents=True)
        running.write_bytes(b"r")
        ctx.rejects("a lock the env root does not name never takes a slot over it, while its own slot is held",
                    foreign, lambda: take(lease(outside, "check:outside")))
        ctx.check("the refused lock is never made", not (outside / "lock").exists())
        ctx.check("the running stage's temporaries survive the refused lock", running.exists())
    finally:
        holder.release()
    ctx.rejects("a lock the env root does not name is refused while its own slot is free",
                foreign, lambda: take(lease(outside, "check:outside")))
    ctx.equal("the env root's own slot is taken again", take(lease(workspace, "core:suite")), "taken")
    ctx.equal("the same slot guards another platform's env root",
              take(lease(workspace, "linux", base / "binding-env-linux")), "taken")
    # Without hard links (exFAT) a slot identity is created, then written: a reader may find it
    # empty, or cut short by a writer that died (Astra, third review of this thread).
    damaged, damaged_env = base / "binding-damaged", base / "binding-damaged-env"
    (damaged / "lock").mkdir(parents=True)
    (damaged / "lock" / "slot-id").write_bytes(b"x")
    ctx.equal("a lock whose slot identity is cut short never binds an env root",
              outcome(lease(damaged, "damaged", damaged_env)), "ForeignSlot")
    ctx.check("and the cut identity is never published to the env root", not (damaged_env / "slot-id").exists())
    writing = base / "binding-writing"
    (writing / "lock").mkdir(parents=True)
    (writing / "lock" / "slot-id").write_bytes(b"")
    writer = threading.Timer(0.5, lambda: (writing / "lock" / "slot-id").write_bytes(uuid.uuid4().hex.encode()))
    writer.start()
    try:
        ctx.equal("a slot identity still being written is waited for, not refused",
                  outcome(lease(writing, "patient", base / "binding-writing-env")), "taken")
    finally:
        writer.join()


def unit_bytes(text):
    """A systemd memory size such as 2G or 2560M, in bytes."""
    units = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
    return int(text[:-1]) * units[text[-1]] if text[-1] in units else int(text)


def runner_tests(ctx, root, budget, policy, base):
    """B7 and B3: the Mac side checks the card against the registry before any name or command, names
    run files by a fresh UUID, takes every remote path from roots.json quoted for cmd.exe, deletes
    the remote evidence only after both files are fetched and verified, and fails with K16."""
    import re
    import uuid
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    windows = load(root, "ci/windows.py", "windows_module")
    work = base / "runner"
    work.mkdir()
    roots = budget.load_roots()
    roots["hosts"]["mac"]["platforms"]["macos"]["controlled_root"] = str(work / "mac")
    hjw = roots["hosts"]["hjw"]
    hjw["platforms"]["windows"]["transfer"] = "D:/yuki v41/transfer"
    source = {"files": {"ci/checks.json": "0"}, "tree_sha256": "f" * 64, "commit": None, "dirty": False}
    work_fn, measure = lasting(counter([10, 10, 10, 0]))
    passing = budget.stage("fixture", work_fn, measure, policy, cleanup=lambda: None)
    over_h = budget.stage("over", lambda: None, counter([10, policy["hard_limit_bytes"] + 1, 10, 0]), policy)
    result = b"{}"  # every passing manifest declares its evidence, as ci/check.py's always does
    manifest = zipped({"manifest.json": json.dumps({"status": "verified", "artifacts": {
        "case-result.json": hashlib.sha256(result).hexdigest()}}).encode(), "case-result.json": result})
    local = work / "mac/transfer"
    real = subprocess.run
    uploaded, published_at_delete = {}, []

    def scenario(card, fetch, linux=False, record=passing, wsl_transfer="/mnt/d/yuki-v41-fixture/transfer",
                 unpack_fails=False, noise=False, evidence=manifest):
        hjw["platforms"]["linux"]["transfer"] = wsl_transfer
        (work / "roots.json").write_text(json.dumps(roots), encoding="utf-8")
        calls = []
        k16 = json.dumps(dict(record, stage=("linux:" if linux else "windows:") + card)).encode()  # this run's
        out = work / ("out-" + uuid.uuid4().hex)

        def fake(command, *args, **kwargs):
            if command[0] not in ("ssh", "scp"):
                return real(command, *args, **kwargs)
            calls.append([str(part) for part in command])
            text = " ".join(map(str, command))
            if command[0] == "scp" and not str(command[-1]).startswith(str(local)):
                uploaded.update({Path(p).name: Path(p).read_bytes() for p in command[2:-1]})
            if command[0] == "ssh" and "del " in text and "-k16.json" in text:
                published_at_delete.append((out / "manifest.json").is_file() and (out / "k16-stage.json").is_file())
            if command[0] == "ssh" and ("driver.py" in text or "launch.sh" in text):
                digests = {"out": hashlib.sha256(evidence).hexdigest(), "k16": hashlib.sha256(k16).hexdigest()}
                run_id = re.search(r"([0-9a-f]{32})-(driver\.py|launch\.sh)", text).group(1)
                line = "YUKI-V4-RUN " + json.dumps({"run_id": run_id, "exit_code": 0, "k16": record["status"],
                                                    "evidence": digests})
                if noise:  # what a Windows tool prints in the console's code page, through ssh's own decoding
                    said = b"\xb2\xbb\xca\xc7\n" + line.encode() + b"\n"
                    return real([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({said!r}); "
                                 f"sys.stderr.buffer.write({said[:5]!r})"], *args, **kwargs)
                return subprocess.CompletedProcess(command, 0, stdout="driver output\n" + line + "\n", stderr="")
            if command[0] == "scp" and str(command[-1]).startswith(str(local)) and fetch:
                run_id = re.search(r"([0-9a-f]{32})-out\.zip", text).group(1)
                (local / (run_id + "-out.zip")).write_bytes(evidence)
                (local / (run_id + "-k16.json")).write_bytes(k16 if fetch == "ok" else k16 + b" ")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        def full_disk(*args, **kwargs):
            raise OSError(28, "No space left on device")
        argv = ["windows.py", card, "--out", str(out), *(["--linux"] if linux else [])]
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(work / "roots.json")}))
            patches.enter_context(mock.patch.object(sys, "argv", argv))
            patches.enter_context(mock.patch.object(windows, "source_identity", return_value=source))
            patches.enter_context(mock.patch.object(windows.subprocess, "run", side_effect=fake))
            if unpack_fails:
                patches.enter_context(mock.patch.object(windows.zipfile.ZipFile, "extractall", full_disk))
            try:
                code = windows.main()
            except SystemExit as stop:
                code = stop.code
            except Exception as error:
                code = type(error).__name__
        return code, calls, sorted(p.name for p in local.iterdir()) if local.exists() else []

    def deletes_evidence(calls):
        return [i for i, c in enumerate(calls) if c[0] == "ssh" and "-k16.json" in c[-1] and "del " in c[-1]]

    code, calls, left = scenario("CORE 060", "ok")
    ctx.check("a card outside the registry is refused before any file or command",
              code not in (0, None) and calls == [] and left == [])
    code, calls, left = scenario("CORE-060", "ok", linux=True)
    uploads = [c for c in calls if c[0] == "scp" and not c[-1].startswith(str(local))]
    names = sorted(Path(a).name for c in uploads for a in c[2:-1])
    ctx.check("run files are named by a fresh UUID, never by the card",
              bool(names) and all(re.fullmatch(r"[0-9a-f]{32}(\.zip|-driver\.py|-launch\.sh|-roots\.json|-policy\.json)", n)
                                  for n in names))
    sent = {kind: next((data for name, data in uploaded.items() if name.endswith(f"-{kind}.json")), None)
            for kind in ("roots", "policy")}
    driver = next((data.decode("utf-8") for name, data in uploaded.items() if name.endswith("-driver.py")), "")
    ctx.check("the launcher sends the driver the roots and policy it used, with their SHA-256",
              sent["roots"] == (work / "roots.json").read_bytes()
              and sent["policy"] == (root / "ci/v4/budget-policy.json").read_bytes()
              and all(hashlib.sha256(data).hexdigest() in driver for data in sent.values() if data))
    commands = [c[-1] for c in calls if c[0] == "ssh"]
    ctx.check("remote paths come from roots.json and stay one argument after OpenSSH joins them",
              any("/mnt/d/yuki-v41-fixture/transfer/" in c for c in commands)
              and any('"D:\\yuki v41\\transfer\\' in c for c in commands)
              and not any("yuki-v41/transfer" in c or "yuki-v41\\transfer" in c for c in commands))
    # wsl.exe matches its options on the raw command line: a quoted "--distribution" is not an
    # option, and the whole line runs in the default distribution (core060-guard/lin-03).
    ctx.check("wsl.exe gets its options and values unquoted, so the line never reaches the default distribution",
              any(re.fullmatch(r'"C:\\Program Files\\WSL\\wsl\.exe" --distribution yuki-v41-ci --user root '
                               r'--exec /bin/sh /mnt/d/yuki-v41-fixture/transfer/[0-9a-f]{32}-launch\.sh', c)
                  for c in commands))
    # PR #158's Linux suite: the unit's cgroup OOM-killed clippy, and systemd's default OOMPolicy=stop
    # then killed the driver as well, which left no evidence and a slot never released.
    launch = next((data.decode("utf-8") for name, data in uploaded.items() if name.endswith("-launch.sh")), "")
    ctx.check("an OOM kill in the Linux unit ends only the killed process; the driver still records and releases",
              "-p OOMPolicy=continue" in launch)
    # PR #158's CORE-048 on hjw: the run cold-booted the distribution, systemd answered on its private
    # socket before dbus was up, and systemd-run failed with "Failed to connect to bus".
    # Each probe that goes unanswered waits out busctl's timeout, so only a deadline on the clock
    # bounds the wait (Astra, second review of this thread: the dispatch came at 131 s).
    if os.name == "nt":  # no /bin/sh to run the launcher in; check what it was given instead
        ctx.check("the launcher pings systemd on the system bus, each probe bounded, and dispatches nothing without it",
                  "org.freedesktop.systemd1" in launch and "exit 75" in launch and "--timeout=" in launch)
    else:
        booted = booted_launch(launch, 4)
        ctx.check("systemd-run starts once systemd answers on the system bus, after a cold boot",
                  booted["systemd_pinged"] and booted["ran"] and booted["exit"] == 0)
        for case, answers_at in (("never answers", None), ("answers only after two minutes", 130)):
            silent = booted_launch(launch, answers_at)
            ctx.equal(f"a system bus that {case} dispatches nothing and fails the launch within two minutes",
                      (silent["ran"], silent["exit"], silent["at"] <= 125), (False, 75, True))
        stepped = booted_launch(launch, None, stepped=60)
        ctx.equal("a wall clock stepped back a minute does not stretch the wait past two minutes",
                  (stepped["ran"], stepped["exit"], stepped["at"] <= 125), (False, 75, True))
    # PR #158's CORE-039 on hjw: the unit's 2G ceiling OOM-killed the release rustc at 2,132,160,512
    # bytes of anonymous memory. The VM is shared with the production bot, so the CI unit is the
    # kernel's first victim should the VM itself run short.
    hjw_linux = budget.load_roots()["hosts"]["hjw"]["platforms"]["linux"]
    ctx.check("the Linux unit's ceiling holds the release rustc 2G killed, with a quarter to spare",
              unit_bytes(hjw_linux["memory_max"]) >= 2132160512 * 5 // 4)
    ctx.check("the Linux unit is the kernel's first OOM victim, ahead of the production bot",
              "-p OOMScoreAdjust=1000" in launch)
    fetched = [i for i, c in enumerate(calls) if c[0] == "scp" and c[-1].startswith(str(local))]
    ctx.check("both evidence files are fetched and verified before the remote copy is deleted",
              code == 0 and fetched and deletes_evidence(calls) and min(deletes_evidence(calls)) > fetched[0])
    ctx.check("the remote evidence is deleted only once the local output is published whole",
              published_at_delete == [True])
    code, calls, left = scenario("CORE-060", "ok", noise=True)
    ctx.check("a driver whose output is not UTF-8, as a Windows tool's localized message is, still reports its run",
              code == 0)
    code, calls, left = scenario("CORE-060", "ok", evidence=zipped({"manifest.json": json.dumps(
        {"status": "verified"}).encode()}))
    ctx.check("a verified manifest that declares no evidence never passes the card", code not in (0, None))
    for fetch, label in ((None, "a failed fetch"), ("changed", "a fetched file that differs from the driver's digest")):
        code, calls, left = scenario("CORE-060", fetch)
        ctx.check(label + " keeps the remote evidence and fails the run",
                  code not in (0, None) and not deletes_evidence(calls))
    code, calls, left = scenario("CORE-060", "ok", unpack_fails=True)
    ctx.check("a local output that cannot be published keeps the verified archives here and the remote copies there",
              code not in (0, None) and not deletes_evidence(calls)
              and any(n.endswith("-out.zip") for n in left) and any(n.endswith("-k16.json") for n in left))
    for name in left:  # the operator's to keep; the later scenarios start from an empty transfer directory
        (local / name).unlink()
    code, calls, left = scenario("CORE-060", "ok", record=over_h)
    ctx.check("the runner exits non-zero when the K16 stage fails though the card passed", code not in (0, None))
    code, calls, left = scenario("CORE-060", "ok", linux=True, wsl_transfer="/mnt/d/yuki v41/transfer")
    ctx.check("a WSL path wsl.exe cannot take unquoted is refused before any file or command",
              code not in (0, None) and calls == [] and left == [])
    return {"upload_names": names}


def read_only_tests(ctx, budget, base):
    """A run directory holds whatever its card left there, read-only entries included: git leaves its
    objects read-only, which Windows refuses to delete (WinError 5 when EXT-071's run ended on hjw),
    and a directory without write permission keeps its entries on POSIX. The runner removes it whole."""
    run = base / "read-only-run"
    (run / "repo/.git/objects/09").mkdir(parents=True)
    (run / "repo/.git/objects/09/632345").write_bytes(b"object")
    os.chmod(run / "repo/.git/objects/09/632345", stat.S_IREAD)
    (run / "sealed").mkdir()
    (run / "sealed/left.txt").write_bytes(b"left")
    os.chmod(run / "sealed", stat.S_IREAD | stat.S_IEXEC)
    try:
        budget.inventory_remove(run)
        failure = None
    except OSError as error:
        failure = f"{type(error).__name__}: {error}"
    finally:
        if (run / "sealed").exists():
            os.chmod(run / "sealed", stat.S_IRWXU)
    ctx.equal("a run directory holding read-only files and directories is removed whole",
              (failure, os.path.lexists(run)), (None, False))
    if os.name == "nt":  # a local git clone hard-links its objects: one file, a name in the run and one outside
        shared = base / "outside-object"
        shared.write_bytes(b"object")
        os.chmod(shared, stat.S_IREAD)
        (base / "linked-run").mkdir()
        os.link(shared, base / "linked-run" / "object")
        try:
            budget.inventory_remove(base / "linked-run")
            failure = None
        except OSError as error:
            failure = f"{type(error).__name__}: {error}"
        ctx.equal("and a read-only file's name in the run goes while its name outside stays read-only",
                  (failure, os.path.lexists(base / "linked-run"), not os.stat(shared).st_mode & stat.S_IWRITE),
                  (None, False, True))
        os.chmod(shared, stat.S_IWRITE)


FOREIGN_CHECK = """import json, os, pathlib, sys
out = pathlib.Path(sys.argv[sys.argv.index("--out") + 1])
out.mkdir(parents=True)
names = ("YUKI_CORE_TOOLS_DIR", "YUKI_SOURCE_SNAPSHOT_SHA256", "YUKI_V4_PYTHON", "YUKI_V4_LEASE")
(out / "env.json").write_text(json.dumps({n: os.environ.get(n) for n in names}), encoding="utf-8")
tool = pathlib.Path(os.environ.get("YUKI_CORE_TOOLS_DIR") or "-") / "ci/v4/tool.py"
(out / "manifest.json").write_text(json.dumps({"status": "PASS" if tool.is_file() else "FAIL"}), encoding="utf-8")
try:  # a link out of the output, to a file of the run
    os.symlink(os.path.abspath(sys.argv[0]), out / "leak.py")
except OSError:
    pass
"""


def foreign_runner_tests(ctx, root, budget, policy, base):
    """Another repository's card reaches the test host as yuki-core's do. Its own checkout is the
    snapshot, with this runner and the yuki-core files its lock pins beside it, read from the pinned
    commit's git objects and checked. On the host its slot names its repository, and the card runs
    with the carried tools, the snapshot's digest and the driver's Python. It passes on its own
    repository's verdict."""
    import io
    import re
    import uuid
    import zipfile
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    windows = load(root, "ci/windows.py", "windows_module")
    work = base / "foreign"
    core, ext = work / "yuki-core", work / "yuki-extensions"
    (core / "ci/v4").mkdir(parents=True)
    tool = b"print('the locked tool')\n"
    (core / "ci/v4/tool.py").write_bytes(tool)
    git(core, "init", "-q", "-b", "main")
    git(core, "add", ".")
    git(core, "commit", "-q", "-m", "tools")
    pinned = subprocess.run(["git", "-C", str(core), "rev-parse", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    (core / "ci/v4/tool.py").write_bytes(b"print('a later working tree')\n")  # never what is sent
    (ext / "ci/v4").mkdir(parents=True)
    (ext / "ci/check.py").write_bytes(FOREIGN_CHECK.encode())  # write_text would turn its newlines into CRLF on Windows

    def pin(digest):
        (ext / "ci/v4/core-tools.lock.json").write_text(json.dumps(
            {"repo": "yuki-core", "commit": pinned, "files": {"ci/v4/tool.py": digest}}), encoding="utf-8")
    pin(hashlib.sha256(tool).hexdigest())
    git(ext, "init", "-q", "-b", "main")
    git(ext, "add", ".")
    git(ext, "commit", "-q", "-m", "card")

    roots = budget.load_roots()
    roots["hosts"]["mac"]["platforms"]["macos"]["controlled_root"] = str(work / "mac")
    (work / "roots.json").write_text(json.dumps(roots), encoding="utf-8")
    local = work / "mac/transfer"
    real = subprocess.run

    def k16(name):
        work_fn, measure = lasting(counter([10, 10, 10, 0]))
        return json.dumps(budget.stage(name, work_fn, measure, policy, cleanup=lambda: None)).encode()

    proof = {"files": {"proof.json": hashlib.sha256(b"proof").hexdigest()}}

    def launch(*argv, verdict="PASS", fields=None, stage="windows:EXT-071", answer_for=None, extra=None,
               drop=()):
        """windows.main() with argv, as (exit code, ssh and scp calls, files left here, uploads). The
        fake driver answers for this run, or for answer_for, with a K16 record of stage and a manifest
        of the card's own shape for the snapshot sent, changed by fields."""
        calls, uploaded, answer = [], {}, {}

        def fake(command, *args, **kwargs):
            if command[0] not in ("ssh", "scp"):
                return real(command, *args, **kwargs)
            calls.append([str(part) for part in command])
            text = " ".join(map(str, command))
            if command[0] == "scp" and not str(command[-1]).startswith(str(local)):
                uploaded.update({Path(p).name: Path(p).read_bytes() for p in command[2:-1]})
            if command[0] == "ssh" and "driver.py" in text:
                run_id = re.search(r"([0-9a-f]{32})-driver\.py", text).group(1)
                sent = hashlib.sha256(uploaded.get(run_id + ".zip", b"")).hexdigest()
                card = next(a for a in argv if "-" in a and not a.startswith("-"))
                stated = dict({"task": card, "status": verdict, "phase": "acceptance",
                               "source_snapshot_sha256": sent, **proof}, **(fields or {}))
                for key in drop:
                    stated.pop(key)
                answer.update(manifest=zipped({"manifest.json": json.dumps(stated).encode(), "proof.json": b"proof",
                                               **(extra or {})}), k16=k16(stage))
                digests = {"out": hashlib.sha256(answer["manifest"]).hexdigest(),
                           "k16": hashlib.sha256(answer["k16"]).hexdigest()}
                line = "YUKI-V4-RUN " + json.dumps({"run_id": answer_for or run_id, "exit_code": 0, "k16": "pass",
                                                    "evidence": digests})
                return subprocess.CompletedProcess(command, 0, stdout=line + "\n", stderr="")
            if command[0] == "scp" and str(command[-1]).startswith(str(local)) and answer:
                run_id = re.search(r"([0-9a-f]{32})-out\.zip", text).group(1)
                (local / (run_id + "-out.zip")).write_bytes(answer["manifest"])
                (local / (run_id + "-k16.json")).write_bytes(answer["k16"])
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        out = work / ("out-" + uuid.uuid4().hex)
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(work / "roots.json")}))
            patches.enter_context(mock.patch.object(sys, "argv", ["windows.py", *argv, "--out", str(out)]))
            patches.enter_context(mock.patch.object(windows, "CORE", core, create=True))
            patches.enter_context(mock.patch.object(windows.subprocess, "run", side_effect=fake))
            try:
                code = windows.main()
            except SystemExit as stop:
                code = stop.code
            except Exception as error:
                code = type(error).__name__
        left = sorted(p.name for p in local.iterdir()) if local.exists() else []
        return code, calls, left, uploaded

    code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext))
    bundle = next((data for name, data in uploaded.items() if name.endswith(".zip")), None)
    members = {}
    if bundle:
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
    listed = json.loads(members.get(".yuki-source.json", b"{}")).get("files", {})
    ctx.check("another repository's card is snapshotted from its own checkout",
              members.get("ci/check.py") == FOREIGN_CHECK.encode() and sorted(listed) == [
                  "ci/check.py", "ci/v4/core-tools.lock.json"])
    ctx.check("with this runner beside it, never inside the card's own tree",
              members.get(".yuki-runner/ci/windows.py") == (root / "ci/windows.py").read_bytes()
              and members.get(".yuki-runner/ci/v4/budget.py") == (root / "ci/v4/budget.py").read_bytes())
    ctx.equal("and the yuki-core files its lock pins, read from the pinned commit, not the working tree",
              members.get(".yuki-core-tools/ci/v4/tool.py"), tool)
    ctx.check("and it passes on its own repository's verdict", code == 0)
    code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext), verdict="FAIL")
    ctx.check("which can fail it", code not in (0, None))
    for name in left:
        (local / name).unlink()
    for label, options in (("another card's manifest", {"fields": {"task": "EXT-072"}}),
                           ("a preparation run's manifest", {"fields": {"phase": "preparation"}}),
                           ("a manifest of another snapshot", {"fields": {"source_snapshot_sha256": "0" * 64}}),
                           ("a K16 record of another stage", {"stage": "fixture"}),
                           ("evidence the driver reports for another run", {"answer_for": "e" * 32}),
                           ("a manifest whose declared evidence is missing",
                            {"fields": {"files": {"absent.json": hashlib.sha256(b"proof").hexdigest()}}}),
                           ("a manifest whose declared evidence has other bytes",
                            {"extra": {"proof.json": b"other"}}),
                           ("a manifest declaring evidence outside its output",
                            {"fields": {"files": {"../proof.json": hashlib.sha256(b"proof").hexdigest()}}}),
                           ("a manifest declaring no evidence", {"fields": {"files": {}}}),
                           ("a manifest without its evidence list", {"drop": ("files",)})):
        code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext), **options)
        ctx.check(label + " never passes the card", code not in (0, None))
        for name in left:
            (local / name).unlink()
    code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext))
    ctx.check("a manifest whose declared evidence arrived whole passes the card", code == 0)
    for name in left:
        (local / name).unlink()
    pin("0" * 64)
    code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext))
    ctx.check("a pinned file whose bytes are not the lock's refuses the run before any file or command",
              code not in (0, None) and calls == [] and left == [])
    tree = subprocess.run(["git", "-C", str(core), "rev-parse", "HEAD^{tree}"], capture_output=True,
                          text=True).stdout.strip()
    (ext / "ci/v4/core-tools.lock.json").write_text(json.dumps(
        {"repo": "yuki-core", "commit": tree, "files": {"ci/v4/tool.py": hashlib.sha256(tool).hexdigest()}}),
        encoding="utf-8")
    code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext))
    ctx.check("a lock whose commit names a tree, not a commit, is refused before any file or command",
              code not in (0, None) and calls == [] and left == [])
    pin(hashlib.sha256(tool).hexdigest())
    # A checkout carrying a source record of its own would be read by that record, never by git.
    (ext / ".yuki-source.json").write_text(json.dumps(windows.source_identity(ext)), encoding="utf-8")
    code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext))
    ctx.check("a checkout that carries a source record is refused before any file or command",
              code not in (0, None) and calls == [] and left == [])
    (ext / ".yuki-source.json").unlink()
    # Windows drops a name's trailing dots and spaces, and takes "\\" as a separator: ".yuki-runner./x"
    # and ".yuki-runner\\x" unpack as ".yuki-runner/x", ".yuki-source.json./x" as a folder of the record's name.
    aliases = (".yuki-runner./ci/windows.py", ".yuki-runner\\notes.txt", ".yuki-source.json./note.txt") \
        if os.name != "nt" else ()
    for name in (".yuki-runner/ci/windows.py", ".Yuki-Core-Tools/ci/v4/tool.py", ".YUKI-SOURCE.json", *aliases):
        planted = ext / name
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_bytes(b"planted\n")
        code, calls, left, uploaded = launch("EXT-071", "--repo", str(ext))
        ctx.check(f"a checkout that tracks the runner's own name {name} is refused before any file or command",
                  code not in (0, None) and calls == [] and left == [])
        planted.unlink()
        if planted.parent != ext:
            shutil.rmtree(ext / name.split("/")[0])
    for argv, label in ((("EXT-071",), "a foreign card without its repository"),
                        (("CORE-060", "--repo", str(ext)), "a yuki-core card with another repository"),
                        (("XYZ-001", "--repo", str(ext)), "a card of no known repository"),
                        (("suite", "--repo", str(ext)), "another repository's suite")):
        code, calls, left, uploaded = launch(*argv)
        ctx.check(label + " is refused before any file or command", code not in (0, None) and calls == [] and left == [])
    ctx.equal("a Desktop card runs its own wrapper under Node",
              getattr(windows, "card_command", lambda *a: None)("DESK-001", "OUT"),
              ["node", "build-tools/check-v41.mjs", "DESK-001", "--out", "OUT"])

    # The host side: the driver unpacks such a snapshot and runs the card in it.
    drive = getattr(windows, "drive", None)
    controlled, transfer, lockdir = work / "host/controlled", work / "host/transfer", work / "host/lock"
    transfer.mkdir(parents=True)
    host_roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(controlled), "transfer": str(transfer)}},
        "repos": {}, "protected": [], "toolchains": [], "archive": str(work / "host/archive"), "lock": str(lockdir)}}}
    files = {"ci/check.py": FOREIGN_CHECK.encode()}
    named = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    source = {"files": named, "tree_sha256": hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()}
    snapshot = transfer / "foreign.zip"
    snapshot.write_bytes(zipped({**files, ".yuki-source.json": json.dumps(source).encode(),
                                 ".yuki-core-tools/ci/v4/tool.py": tool}))
    sent = {"roots": transfer / "foreign-roots.json", "policy": transfer / "foreign-policy.json"}
    sent["roots"].write_text(json.dumps(host_roots), encoding="utf-8")
    sent["policy"].write_text(json.dumps(policy), encoding="utf-8")
    zip_sha = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    settings = {"run_id": "foreign", "zip_sha256": zip_sha, "host": "fixture", "platform": "any",
                "snapshot": str(snapshot), "mode": "card", "card": "EXT-071", "fault": None,
                "host_candidate": False, "release_candidate": False, "dirty": False, "wait_seconds": 30,
                "roots_path": str(sent["roots"]), "policy_path": str(sent["policy"]),
                **{name + "_sha256": hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sent.items()}}
    owners, real_lease = [], budget.Lease

    class Spy(real_lease):
        def __init__(self, directory, owner, *args, **kwargs):
            owners.append(owner)
            super().__init__(directory, owner, *args, **kwargs)
    printed = io.StringIO()
    try:
        with contextlib.redirect_stdout(printed), mock.patch.object(budget.inventory, "default_probe", quiet_probe), \
                mock.patch.object(budget, "Lease", Spy):
            exit_code = drive(settings, roots=host_roots, policy=policy, measure=counter([10, 10, 10, 0]))
    except Exception as error:
        exit_code = type(error).__name__
    evidence = {}
    if (transfer / "foreign-out.zip").is_file():
        with zipfile.ZipFile(transfer / "foreign-out.zip") as archive:
            evidence = {name: json.loads(archive.read(name)) for name in archive.namelist() if name.endswith(".json")}
    env = evidence.get("env.json", {})
    carried = Path(env.get("YUKI_CORE_TOOLS_DIR") or "-")
    ctx.equal("on the host a foreign card's slot names its repository", owners, ["extensions:EXT-071"])
    ctx.check("and the card runs from its unpacked checkout with the carried core tools",
              exit_code == 0 and evidence.get("manifest.json", {}).get("status") == "PASS"
              and carried.name == ".yuki-core-tools" and carried.parent.parent.name == "runs")
    ctx.equal("the snapshot's verified digest and the driver's Python",
              (env.get("YUKI_SOURCE_SNAPSHOT_SHA256"), env.get("YUKI_V4_PYTHON")), (zip_sha, sys.executable))
    packed = zipfile.ZipFile(transfer / "foreign-out.zip").namelist() if (transfer / "foreign-out.zip").is_file() else []
    ctx.check("a link the card leaves in its output is never followed into the evidence",
              bool(packed) and "leak.py" not in packed)
    return {"owners": owners}


def fetch_tests(ctx, root, budget, policy, base):
    """B2 of the post-r3 review: switching platforms empties the other platform's cargo downloads, so a
    single Rust card on hjw first fetches what its offline cache cannot give, before it runs; a card
    without Rust fetches nothing."""
    import io
    import zipfile
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    windows = load(root, "ci/windows.py", "windows_module")
    work = base / "fetch"
    controlled, transfer, lockdir = work / "controlled", work / "transfer", work / "lock"
    transfer.mkdir(parents=True)
    roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(controlled), "transfer": str(transfer)}},
        "repos": {}, "protected": [], "toolchains": [], "archive": str(work / "archive"), "lock": str(lockdir)}}}
    files = {"ci/check.py": RUN_CHECK.replace("STATUS", repr("verified")).replace("CODE", "0").encode(),
             "ci/checks.json": json.dumps({"cards": {"CORE-005": {"rust": True}, "CORE-060": {}}}).encode()}
    named = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    source = {"files": named, "tree_sha256": hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()}
    real = budget.execute
    results = {}
    for card in ("CORE-005", "CORE-060"):
        snapshot = transfer / (card + ".zip")
        snapshot.write_bytes(zipped({**files, ".yuki-source.json": json.dumps(source).encode()}))
        sent = {"roots": transfer / (card + "-roots.json"), "policy": transfer / (card + "-policy.json")}
        sent["roots"].write_text(json.dumps(roots), encoding="utf-8")
        sent["policy"].write_text(json.dumps(policy), encoding="utf-8")
        settings = {"run_id": card, "zip_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(), "host": "fixture",
                    "platform": "any", "snapshot": str(snapshot), "mode": "card", "card": card, "fault": None,
                    "host_candidate": False, "release_candidate": False, "dirty": False, "wait_seconds": 30,
                    "roots_path": str(sent["roots"]), "policy_path": str(sent["policy"]),
                    **{name + "_sha256": hashlib.sha256(path.read_bytes()).hexdigest() for name, path in sent.items()}}
        seen = []

        def spy(command, *args, **kwargs):
            seen.append([str(part) for part in command])
            if command[0] == "cargo":  # the offline cache is empty here; the network is not used
                return subprocess.CompletedProcess(command, 1 if "--offline" in command else 0, b"", b"")
            return real(command, *args, **kwargs)
        try:
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(budget, "execute", spy), \
                    mock.patch.object(budget.inventory, "default_probe", quiet_probe):
                code = windows.drive(settings, roots=roots, policy=policy, measure=counter([10, 10, 10, 0]))
        except Exception as error:
            code = type(error).__name__
        results[card] = (code, seen)
    code, seen = results["CORE-005"]
    cargo = [c for c in seen if c[0] == "cargo"]
    # Offline, cargo fetch unpacks the host's crates alone; online, it downloads every platform's.
    ctx.check("a Rust card on the test host fetches what its offline cargo cache cannot give, before it runs",
              code == 0 and [tuple(c) for c in cargo] == [("cargo", "fetch", "--locked", "--offline", "--target",
                                                           "host-tuple"),  # tuples: the card runs no cargo itself
                                                          ("cargo", "fetch", "--locked")]
              and seen.index(cargo[-1]) < next((i for i, c in enumerate(seen) if "ci/check.py" in c), -1))
    code, seen = results["CORE-060"]
    ctx.check("a card without Rust fetches nothing", code == 0 and not [c for c in seen if c[0] == "cargo"])

    if os.name != "nt":  # a card whose output folder is a link to a folder elsewhere
        linked = transfer / "linked.zip"
        check = (b"import json, os, pathlib, sys\n"
                 b"out = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])\n"
                 b"elsewhere = out.parent.parent / 'elsewhere'\n"
                 b"elsewhere.mkdir(parents=True, exist_ok=True)\n"
                 b"(elsewhere / 'manifest.json').write_text(json.dumps({'status': 'verified'}))\n"
                 b"os.symlink(elsewhere, out, target_is_directory=True)\n")
        own = {"ci/check.py": check, "ci/checks.json": files["ci/checks.json"]}
        named = {name: hashlib.sha256(data).hexdigest() for name, data in own.items()}
        record = {"files": named, "tree_sha256": hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()}
        linked.write_bytes(zipped({**own, ".yuki-source.json": json.dumps(record).encode()}))
        settings = dict(settings, run_id="linked", snapshot=str(linked), card="CORE-060",
                        zip_sha256=hashlib.sha256(linked.read_bytes()).hexdigest())
        try:
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(budget.inventory, "default_probe",
                                                                              quiet_probe):
                windows.drive(settings, roots=roots, policy=policy, measure=counter([10, 10, 10, 0]))
        except Exception:
            pass
        packed = transfer / "linked-out.zip"
        ctx.check("an output folder that is a link is never packed, so nothing elsewhere reaches the evidence",
                  packed.is_file() and zipfile.ZipFile(packed).namelist() == [])

    def evidence_run(run_id, check, *patches):
        """drive() on a card whose ci/check.py is check, under patches; the names its evidence packed."""
        own = {"ci/check.py": check, "ci/checks.json": files["ci/checks.json"]}
        named = {name: hashlib.sha256(data).hexdigest() for name, data in own.items()}
        record = {"files": named, "tree_sha256": hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()}
        snapshot = transfer / (run_id + ".zip")
        snapshot.write_bytes(zipped({**own, ".yuki-source.json": json.dumps(record).encode()}))
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(mock.patch.object(budget.inventory, "default_probe", quiet_probe))
                for patch in patches:
                    stack.enter_context(patch)
                windows.drive(dict(settings, run_id=run_id, snapshot=str(snapshot), card="CORE-060",
                                   zip_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest()),
                              roots=roots, policy=policy, measure=counter([10, 10, 10, 0]))
        except Exception:
            pass
        packed = transfer / (run_id + "-out.zip")
        return sorted(zipfile.ZipFile(packed).namelist()) if packed.is_file() else None
    writes = (b"import json, pathlib, sys\n"
              b"out = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])\n"
              b"(out / 'FOLDER').mkdir(parents=True)\n"
              b"(out / 'FOLDER' / 'note.txt').write_text('n')\n"
              b"(out / 'manifest.json').write_text(json.dumps({'status': 'verified'}))\n")

    # A junction inside the output, as Windows makes one: its folder is never walked into.
    packed = evidence_run("junction", writes.replace(b"FOLDER", b"junction"), mock.patch.object(
        windows.os.path, "isjunction", lambda path: os.path.basename(os.fspath(path)) == "junction"))
    ctx.equal("a junction inside the output folder is never walked into, so nothing behind it is packed",
              packed, ["manifest.json"])

    # A folder of the output that cannot be read while it is packed: the run keeps its only copy.
    scandir = os.scandir

    def unreadable(path=".", *args):
        if os.path.basename(os.fspath(path)) == "proof":
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return scandir(path, *args)
    evidence_run("unreadable", writes.replace(b"FOLDER", b"proof"), mock.patch.object(os, "scandir", unreadable))
    ctx.check("evidence that cannot be read while it is packed stays in the run, never deleted unpacked",
              any(path.name == "note.txt" and path.parent.name == "proof" for path in controlled.rglob("note.txt")))

    # The suite run directly, as hjw's Linux can, also finds an emptied cargo cache.
    suite = load(root, "ci/suite.py", "suite_module")
    host = fixture_roots_host(base, "suite-fetch")
    cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
    (cfg["controlled_root"] / "cargo-home/registry").mkdir(parents=True)  # a switch empties it, keeps it
    work_fn, measure = lasting(counter([0, 10, 10, 0]))
    seen = []

    def offline_misses(command, *args, **kwargs):
        seen.append(tuple(map(str, command)))
        return subprocess.CompletedProcess(command, 1 if "--offline" in command else 0, b"", b"")
    saved = dict(os.environ)
    try:
        with mock.patch.object(budget, "host", return_value=cfg), \
                mock.patch.object(budget, "observe_host", side_effect=lambda _, m=measure: m()), \
                mock.patch.object(budget.inventory, "default_probe", quiet_probe), \
                mock.patch.object(budget, "execute", offline_misses), \
                mock.patch.object(suite, "run", side_effect=lambda o, w=work_fn: (
                    o.mkdir(parents=True, exist_ok=True), (o / "suite.json").write_text("{}"), w())[2] or 0):
            code = suite.guarded(host / "out", "fixture")
    except Exception as error:
        code = repr(error)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    ctx.check("and so does the suite run directly, with the empty registry an emptied cache leaves",
              code == 0 and [c[:4] for c in seen if c[0] == "cargo"] == [("cargo", "fetch", "--locked", "--offline"),
                                                                         ("cargo", "fetch", "--locked")])
    return {}


def linkless_tests(ctx, budget, policy, base):
    """B1 and B9 on a volume without hard links, such as the Mac's exFAT controlled root (Errno 45 in
    core060-guard/final-rust-mac): each generation is still created exclusively with its content,
    and one caught half written reads as busy until it is stale by its mtime."""
    import errno
    from unittest import mock
    work = base / "linkless"
    work.mkdir()

    def no_link(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")
    first, second = budget.Lease(work, "A", policy), budget.Lease(work, "B", policy)
    with mock.patch.object(budget.os, "link", no_link):
        took = attempt(first, 0)
        lease = budget.parse(budget.read(work / "lease.0") or b"")
        ctx.check("without hard links a generation is still published with its holder's token",
                  took == "held" and lease is not None and lease.get("token") == first.token)
        waited = attempt(second, 0.3)
        ctx.check("without hard links a second holder still waits", waited == "busy" and not second.held)
        if first.held:
            first.release()
        attempt(second, 1)
        lease = budget.parse(budget.read(work / "lease.1") or b"")
        ctx.check("without hard links the slot passes on after release",
                  second.held and lease is not None and lease.get("token") == second.token)
        if second.held:
            second.release()
    half = work / "half"
    half.mkdir()
    (half / "lease.0").write_bytes(b'{"tok')
    ctx.equal("a generation caught half written is busy while younger than the stale threshold",
              attempt(budget.Lease(half, "C", policy), 0), "busy")
    old_enough = time.time() - policy["lease"]["stale_seconds"] - 10
    os.utime(half / "lease.0", (old_enough, old_enough))
    later = budget.Lease(half, "D", policy)
    ctx.check("a generation left half written is taken over once older than the stale threshold",
              attempt(later, 0) == "held" and later.generation == 1)
    later.release()
    return {"first": took, "second": waited}


def sharing_tests(ctx, budget, policy, base):
    """B1 on Windows: a file another process is reading cannot be replaced or removed for that moment
    (WinError 32 in core060-guard/final-win). The holder retries its heartbeat and its pruning
    instead of failing."""
    from unittest import mock
    work = base / "sharing"
    work.mkdir()
    for n in range(2):
        cycle = budget.Lease(work, f"cycle-{n}", policy)
        cycle.acquire(timeout=0)
        cycle.release()
    real = {"unlink": os.unlink, "replace": os.replace}
    refused = set()

    def open_elsewhere(kind, names):
        def operation(*args, **kwargs):
            name = Path(args[-1]).name
            if name in names and (kind, name) not in refused:
                refused.add((kind, name))
                raise PermissionError(13, "being used by another process", str(args[-1]))
            return real[kind](*args, **kwargs)
        return operation
    lease = budget.Lease(work, "sharing", policy)
    outcome = "released"
    with mock.patch.object(budget.os, "unlink", open_elsewhere("unlink", {"lease.0"})), \
            mock.patch.object(budget.os, "replace", open_elsewhere("replace", {"lease.2.beat"})):
        try:
            lease.acquire(timeout=0)
            lease.release()
        except (OSError, budget.Busy) as error:
            outcome = repr(error)
    ctx.check("a heartbeat or a pruned generation open in another process for a moment is written or removed once it is free",
              outcome == "released" and refused == {("unlink", "lease.0"), ("replace", "lease.2.beat")}
              and not (work / "lease.0").exists() and (work / "lease.2.beat").exists())
    return {"refused_once": sorted(f"{kind} {name}" for kind, name in refused)}


def private_paths(value, workspace):
    """Every string in value that names this machine's home directory or workspace."""
    places = [str(Path.home()), str(workspace)]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in private_paths(k, workspace) + private_paths(v, workspace)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in private_paths(v, workspace)]
    return [value] if isinstance(value, str) and any(place in value for place in places) else []


def portable_tree(budget, value):
    """value with every string, keys included, written through budget.portable()."""
    if isinstance(value, dict):
        return {portable_tree(budget, k): portable_tree(budget, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [portable_tree(budget, v) for v in value]
    return budget.portable(value) if isinstance(value, str) else value


def private_path_tests(ctx, budget, evidence):
    """The repository is public and each card's evidence is committed: nothing CORE-060 writes, nor
    any assertion name, names this machine's home directory or workspace. Paths are written as
    {workspace}/... or {home}/..., which expand() turns back into this machine's paths."""
    workspace = budget.inventory.workspace()
    portable = getattr(budget, "portable", None)
    samples = [str(workspace / "yuki-core" / "x.py"), str(Path.home() / ".cargo" / "bin"),
               str(workspace) + "-sibling/x.py"]
    shown = [portable(s) for s in samples] if portable else []
    ctx.check("evidence paths are written as {workspace}/ and {home}/, and expand() restores them",
              len(shown) == 3 and shown[0].startswith("{workspace}") and shown[1].startswith("{home}")
              and shown[2] == samples[2] and [str(budget.expand(s)) for s in shown[:2]] == samples[:2])
    names = [a["name"] for a in getattr(ctx, "assertions", [])]
    ctx.equal("no evidence file CORE-060 writes names this machine's home directory or workspace",
              private_paths([evidence, names], workspace), [])


def review_tests(ctx, root, budget, policy, base):
    """The first review's capacity-guard findings, one function per finding."""
    inventory = sys.modules["inventory"]
    return {"slot": slot_tests(ctx, root, budget, policy, base),
            "linkless": linkless_tests(ctx, budget, policy, base),
            "sharing": sharing_tests(ctx, budget, policy, base),
            "records": record_tests(ctx, budget, policy),
            "ordering": ordering_tests(ctx, root, budget, policy, base),
            "suite": suite_tests(ctx, root, budget, policy, base),
            "build_slot": build_slot_tests(ctx, root, budget, policy, base),
            "measurement": measurement_tests(ctx, root, budget, inventory, policy, base),
            "driver": driver_tests(ctx, root, budget, policy, base),
            "runner": runner_tests(ctx, root, budget, policy, base),
            "foreign": foreign_runner_tests(ctx, root, budget, policy, base),
            "read_only": read_only_tests(ctx, budget, base),
            "fetch": fetch_tests(ctx, root, budget, policy, base),
            "second_review": second_review_guard_tests(ctx, root, budget, policy, base),
            "third_review": third_review_guard_tests(ctx, root, budget, policy, base)}


def policy_tests(ctx, root, budget):
    policy = budget.load_policy()
    audit = json.loads((root / "docs/taskbook/v4.1/audit/budget-policy.json").read_text(encoding="utf-8"))
    ctx.equal("runtime H matches the taskbook", policy["hard_limit_bytes"], audit["hard_limit_bytes"])
    ctx.equal("runtime warning matches the taskbook", policy["warning_bytes"], audit["warning_bytes"])
    ctx.equal("runtime policy names its taskbook source digest", policy["source_sha256"],
              hashlib.sha256((root / policy["source"]).read_bytes()).hexdigest())
    roots = budget.load_roots()
    hosts = {name: budget.host(roots, name) for name in roots["hosts"]}
    ctx.check("every host has a controlled root and protected list",
              all(h["controlled_root"] and h["protected"] for h in hosts.values()))
    ctx.check("Windows CI state stays on D:", str(hosts["hjw"]["platforms"]["windows"]["controlled_root"])
              .upper().startswith("D:"))
    ctx.check("Yuki-Bocchi data is protected on hjw",
              any("Yuki-Bocchi" in str(p) for p in hosts["hjw"]["protected"]))
    text = (root / "ci/v4/roots.json").read_text(encoding="utf-8")
    ctx.check("roots.json names no user home or workspace path", str(Path.home()) not in text
              and str(root.parent) not in text)
    return policy, {name: {"protected": [budget.portable(str(p)) for p in h["protected"]]} for name, h in hosts.items()}


def roots_source_tests(ctx, budget, inventory):
    """roots.json is the one list of what a host protects: the inventory scans exactly those roots."""
    roots = budget.load_roots()
    hjw = budget.host(roots, "hjw")
    ctx.check("hjw protects the installed Yuki desktop and its data",
              "D:/Yuki-Desktop" in roots["hosts"]["hjw"]["protected"]
              and any(str(p).replace("\\", "/").lower().endswith("/yuki-desktop") for p in hjw["protected"]))
    ctx.equal("hjw names no repository it does not hold", hjw["repos"], {})
    for name, host in (("macos", "mac"), ("windows", "hjw")):
        if name != budget.platform_name():
            continue  # another host's registered repositories are absent here, so they read as unreadable
        cfg = budget.host(roots, host)
        scanned = inventory.host_roots(name)
        protected = {r["path"] for r in scanned if r["kind"] == "protected"
                     and r.get("reason") != "single latest candidate"}
        ctx.equal(f"{name}: the inventory protects exactly what roots.json protects",
                  sorted(protected), sorted(str(p) for p in cfg["protected"]))
        ctx.equal(f"{name}: the inventory's toolchains are roots.json's",
                  sorted(r["path"] for r in scanned if r["kind"] == "toolchain"), sorted(str(p) for p in cfg["toolchains"]))


def env_root_tests(ctx, budget, policy, base):
    """The controlled environment may live in its own root, measured with the controlled root. On the
    Mac the controlled root shares the repositories' exFAT volume, whose 128 KiB clusters multiply a
    cargo registry's disk use several times and which has no hard links or Unix modes; the
    environment goes to a root on the system volume, while the quarantine stays beside the repositories."""
    root, env_root = base / "env-root" / "controlled", base / "env-root" / "environment"
    root.mkdir(parents=True)
    env = budget.controlled_env(policy, root, env_root=env_root)
    ctx.check("every controlled variable points into the environment root",
              all(Path(v).parent == env_root or env_root in Path(v).parents for v in env.values()))
    ctx.equal("the environment root passes the environment check",
              budget.check_env(env, policy, root, env_root=env_root), [])
    ctx.check("a variable outside the environment root is refused, even inside the controlled root",
              budget.check_env(dict(env, CARGO_HOME=str(root / "cargo-home")), policy, root, env_root=env_root) != [])
    ctx.check("a temporary outside both roots is refused",
              budget.check_env(dict(env, TMPDIR=str(base / "elsewhere")), policy, root, env_root=env_root) != [])
    (env_root / policy["controlled_env"]["CARGO_TARGET_DIR"] / "debug").mkdir(parents=True, exist_ok=True)
    (env_root / policy["controlled_env"]["CARGO_TARGET_DIR"] / "debug" / "x.o").write_bytes(b"o" * 64)
    holder = budget.Lease(base / "env-root" / "lock", "env-root", policy, {"controlled_root": root, "env_root": env_root})
    holder.acquire(timeout=0)
    try:
        holder.reclaim(probe=quiet_probe)
    finally:
        holder.release()
    ctx.check("reclaim empties the build target where the environment put it",
              not any((env_root / policy["controlled_env"]["CARGO_TARGET_DIR"]).iterdir()))
    if budget.platform_name() == "macos":
        cfg = budget.host(budget.load_roots(), "mac")
        ctx.check("the Mac's environment root is measured with its controlled root",
                  str(cfg["env_root"]) in map(str, cfg["measured"]))
        probe = Path(cfg["env_root"]) / "tmp" / ("link-probe-" + os.urandom(4).hex())
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"x")
        try:
            os.link(probe, probe.with_name(probe.name + "-2"))
            linked = True
            probe.with_name(probe.name + "-2").unlink()
        except OSError:
            linked = False
        finally:
            probe.unlink()
        ctx.check("the Mac's environment root supports hard links, as cargo's tests need", linked)
        ctx.check("the Mac's environment root is not on the repositories' volume",
                  os.stat(cfg["env_root"]).st_dev != os.stat(cfg["repos"]["core"]).st_dev)


def resolved(path):
    """path created and written without links, as every controlled root must be: the Mac's own
    temporary directory is under /var, a link to /private/var."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def dead_pid():
    gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    return int(gone.stdout)


def generation_record(budget, n, **fields):
    """Generation n's file for a holder on this machine and platform, changed by fields."""
    import socket
    record = {"format": 2, "generation": n, "token": os.urandom(16).hex(), "owner": "fixture",
              "platform": budget.platform_name(), "machine": socket.gethostname(), "pid": dead_pid(),
              "start": None, "started": "", "heartbeat": time.time(), "roots": None, "job": None}
    record.update(fields)
    return json.dumps(record)


def attempt(lease, timeout):
    try:
        lease.acquire(timeout=timeout)
        return "held"
    except Exception as error:
        return "busy" if type(error).__name__ == "Busy" else repr(error)


def lasting(measure):
    """measure, and a stage's work that runs until measure has been called while it runs, as the
    in-flight sample of real work is."""
    import threading
    running, seen = threading.Event(), threading.Event()

    def observed():
        value = measure()
        if running.is_set():
            seen.set()
        return value

    def work():
        running.set()
        seen.wait(10)
        running.clear()
    return work, observed


def lease_files(directory):
    return sorted(p.name for p in Path(directory).iterdir() if p.name.startswith("lease."))


ORPHANING = """
import sys, time
sys.path.insert(0, sys.argv[1])
import budget
lease = budget.Lease(sys.argv[2], "orphaning", budget.load_policy())
lease.acquire(timeout=0)
child = lease.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
print(child.pid, flush=True)
time.sleep(120)
"""


def generation_tests(ctx, root, budget, policy, base):
    """B9 (second review): the slot passes through generations lease.0, lease.1, ...; a waiter takes it
    by creating the next one exclusively, so no file is renamed or removed to decide who holds it."""
    from unittest import mock
    work = resolved(base / "generations")

    # The reviewer's double holder: two waiters judge the same dead holder, A takes the slot, then B
    # acts on what it judged. B's exclusive create of the same generation fails and it finds A live.
    race = work / "race"
    race.mkdir()
    (race / "lease.0").write_text(generation_record(budget, 0), encoding="utf-8")
    a, b = budget.Lease(race, "A", policy), budget.Lease(race, "B", policy)
    real_publish = budget.Lease._publish

    def late(self, target, content):
        if self is b and not a.held:
            a.acquire(timeout=0)
        return real_publish(self, target, content)
    with mock.patch.object(budget.Lease, "_publish", late):
        outcome = attempt(b, 0)
    current = budget.parse(budget.read(race / "lease.1") or b"") or {}
    ctx.check("two waiters that judged the same dead holder: the first creates lease.1, the other finds it live",
              a.held and not b.held and outcome == "busy" and current.get("token") == a.token
              and not (race / "lease.2").exists())
    if a.held:
        a.release()

    # A waiter whose view is generations old creates a number a newer holder pruned; it must see the
    # newer generation and never hold the slot.
    old = work / "old-view"
    for n in range(4):
        cycle = budget.Lease(old, f"run-{n}", policy)
        cycle.acquire(timeout=0)
        cycle.release()
    holder = budget.Lease(old, "current", policy)
    holder.acquire(timeout=0)
    late_waiter = budget.Lease(old, "late", policy)
    looks = []
    real_current, real_judge = budget.Lease.current, budget.Lease.judge

    def old_view(self):
        if self is late_waiter and not looks:
            looks.append("current")
            return 1
        return real_current(self)

    def old_verdict(self, n):
        if self is late_waiter and len(looks) == 1:
            looks.append("judge")
            return "ended", "it ended when this waiter last looked"
        return real_judge(self, n)
    real_running = getattr(budget.Lease, "_others_running", None)

    def old_running(self, *args, **kwargs):  # it also looked for running generations back then
        if self is late_waiter and len(looks) == 2:
            looks.append("running")
            return []
        return real_running(self, *args, **kwargs)
    try:
        with contextlib.ExitStack() as patches:
            patches.enter_context(mock.patch.object(budget.Lease, "current", old_view))
            patches.enter_context(mock.patch.object(budget.Lease, "judge", old_verdict))
            if real_running:
                patches.enter_context(mock.patch.object(budget.Lease, "_others_running", old_running))
            outcome = attempt(late_waiter, 0)
    except AttributeError as error:
        outcome = repr(error)
    ctx.check("a waiter with a view generations old never holds the slot beside the current holder",
              outcome == "busy" and not late_waiter.held and holder.held and holder.still_held())
    holder.release()
    ctx.equal("each holder writes the next generation, and only ended ones below its predecessor are deleted",
              [n for n in lease_files(old) if not n.endswith(".tmp")],
              ["lease.2", "lease.2.released", "lease.3", "lease.3.beat", "lease.3.released",
               "lease.4", "lease.4.beat", "lease.4.released"])

    # On this machine and platform the holder's process decides, not its heartbeat.
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        quiet, reused = work / "quiet", work / "reused"
        for directory, start in ((quiet, budget.process_start(sleeper.pid) if hasattr(budget, "process_start") else None),
                                 (reused, "0.000001")):
            directory.mkdir()
            (directory / "lease.0").write_text(generation_record(budget, 0, pid=sleeper.pid, start=start, heartbeat=0),
                                               encoding="utf-8")
        ctx.equal("a holder whose process runs keeps the slot, however old its heartbeat",
                  attempt(budget.Lease(quiet, "waiter", policy), 0), "busy")
        taker = budget.Lease(reused, "waiter", policy)
        ctx.check("a holder's pid now running a process with another start does not keep the slot",
                  attempt(taker, 0) == "held" and taker.generation == 1)
        if taker.held:
            taker.release()
    finally:
        sleeper.kill()
        sleeper.wait()

    # A holder that finds a newer generation has lost the slot: its heartbeat stops its children,
    # and its stage fails.
    lost = work / "lost"
    fast = dict(policy, lease=dict(policy["lease"], heartbeat_seconds=0.05))
    loser = budget.Lease(lost, "superseded", fast)
    loser.acquire(timeout=0)
    try:
        child = loser.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    except AttributeError as error:
        child = None
        ctx.check("a holder starts its stage children in its own process group: " + repr(error), False)
    other = "linux" if budget.platform_name() != "linux" else "windows"
    (lost / f"lease.{loser.generation + 1}").write_text(generation_record(budget, 0, platform=other), encoding="utf-8")
    try:
        stopped = child.wait(timeout=20) is not None
    except subprocess.TimeoutExpired:
        stopped = False
        child.kill()
        child.wait()
    ctx.check("a holder that sees a newer generation has lost the slot, and its heartbeat stops its stage children",
              stopped and bool(loser.lost))
    work_fn, measure = lasting(counter([10, 10, 10, 0]))
    record = budget.stage("after-loss", work_fn, measure, policy, cleanup=lambda: None, interval=0, lease=loser)
    ctx.check("the stage of a holder that lost the slot fails",
              record["status"] == "fail" and any("lost" in p for p in record["problems"]))
    loser.release()

    # The single lease of the format before generations is read once, as generation 0.
    legacy, live_legacy = work / "legacy", work / "legacy-live"
    legacy.mkdir()
    (legacy / "lease.json").write_text(dead_holder(budget), encoding="utf-8")
    migrated = budget.Lease(legacy, "after-migration", policy)
    taken = attempt(migrated, 0)
    ctx.check("an old single lease of a dead holder is generation 0; the next holder takes generation 1",
              taken == "held" and migrated.generation == 1
              and [e.get("generation") for e in migrated.recovery or []] == [0])
    if migrated.held:
        migrated.release()
    live_legacy.mkdir()
    import socket
    (live_legacy / "lease.json").write_text(json.dumps(
        {"token": "f" * 32, "owner": "old-format", "platform": budget.platform_name(), "machine": socket.gethostname(),
         "pid": os.getpid(), "heartbeat": time.time()}), encoding="utf-8")
    ctx.equal("an old single lease of a live holder keeps the slot",
              attempt(budget.Lease(live_legacy, "after-migration", policy), 0), "busy")
    return {"race": outcome}


def group_tests(ctx, root, budget, policy, base):
    """B12 (second review): a generation records its platform, roots and process group; a killed
    holder's stage child keeps the slot; recovery clears only a gone generation's own paths, from its
    own platform; the warning-line reclaim waits for every other running generation."""
    work = resolved(base / "groups")
    cfg = budget.host(json.loads((fixture_roots_host(work, "records") / "roots.json").read_text(encoding="utf-8")),
                      "fixture")
    lease = budget.Lease(cfg["lock"], "recorder", policy, cfg)
    lease.acquire(timeout=0)
    record = budget.parse(budget.read(cfg["lock"] / f"lease.{lease.generation}") or b"") or {}
    ctx.check("a generation records its platform, process start, roots as its platform reaches them, and group",
              record.get("platform") == budget.platform_name()
              and record.get("start") == getattr(budget, "process_start", lambda _: "none")(os.getpid())
              and record.get("roots") == {"controlled_root": str(cfg["controlled_root"]), "env_root": str(cfg["env_root"])}
              and record.get("job") == ("Local\\yuki-v41-" + lease.token if os.name == "nt" else None))
    lease.release()

    # A holder killed while its stage child runs: the child keeps the slot until it ends.
    lock = work / "orphan-lock"
    script = base / "orphaning.py"
    script.write_text(ORPHANING, encoding="utf-8")
    holder = subprocess.Popen([sys.executable, str(script), str(root / "ci/v4"), str(lock)],
                              stdout=subprocess.PIPE, text=True)
    line = holder.stdout.readline().strip()
    holder.kill()
    holder.wait()
    waiter = budget.Lease(lock, "after-orphan", policy)
    while_child = attempt(waiter, 0) if line.isdigit() else "holder failed: " + line
    if line.isdigit():
        with contextlib.suppress(OSError):
            os.kill(int(line), signal.SIGKILL if os.name != "nt" else signal.SIGTERM)
    after_child = attempt(waiter, 15) if line.isdigit() else while_child
    ctx.check("a killed holder's stage child keeps the slot while it runs, and frees it when it ends",
              while_child == "busy" and after_child == "held")
    if waiter.held:
        waiter.release()

    # A generation of the other platform: its paths, as that platform reaches them, are left alone.
    cross = fixture_roots_host(work, "cross")
    cfg = budget.host(json.loads((cross / "roots.json").read_text(encoding="utf-8")), "fixture")
    theirs = {"controlled_root": str(resolved(work / "their-root")), "env_root": str(resolved(work / "their-env"))}
    (Path(theirs["env_root"]) / "tmp").mkdir()
    (Path(theirs["env_root"]) / "tmp" / "still-theirs").write_bytes(b"w" * 16)
    other = "linux" if budget.platform_name() != "linux" else "windows"
    (cfg["lock"] / "lease.0").write_text(generation_record(budget, 0, platform=other, roots=theirs, heartbeat=0),
                                         encoding="utf-8")
    recoverer = budget.Lease(cfg["lock"], "this-side", policy, cfg)
    ctx.check("a waiter on the other platform finds that generation live, and leaves its paths and its own alone",
              attempt(recoverer, 0) == "busy" and (Path(theirs["env_root"]) / "tmp" / "still-theirs").exists()
              and (cfg["controlled_root"] / "tmp" / "leftover.bin").exists())
    # An older generation of the other platform, below a dead one of this side as the lock directory
    # held it before a waiter always waited for the other platform, is skipped by a recovery here.
    (cfg["lock"] / "lease.1").write_text(generation_record(budget, 1), encoding="utf-8")
    first = attempt(recoverer, 0)
    entries = recoverer.recovery or []
    ctx.check("a recovery from the other platform leaves that generation's paths and this side's own, and says so",
              first == "held" and (Path(theirs["env_root"]) / "tmp" / "still-theirs").exists()
              and (cfg["controlled_root"] / "tmp" / "leftover.bin").exists()
              and any(e.get("generation") == 0 and other in str(e.get("skipped")) for e in entries))
    if recoverer.held:
        recoverer.release()
    from unittest import mock
    with mock.patch.object(budget, "platform_name", return_value=other):
        later = budget.Lease(cfg["lock"], "their-side", policy, dict(cfg, **{k: Path(v) for k, v in theirs.items()}))
        second = attempt(later, 0)
        if later.held:
            later.release()
    ctx.check("a later holder on that generation's own platform clears its temporaries there",
              second == "held" and not (Path(theirs["env_root"]) / "tmp" / "still-theirs").exists()
              and (cfg["controlled_root"] / "tmp" / "leftover.bin").exists()
              and any(e.get("generation") == 0 and "cleared_temporary_entries" in e for e in later.recovery or []))

    # The warning-line reclaim keeps the shared build output while another generation of this side runs.
    shared = fixture_roots_host(work, "shared")
    cfg = budget.host(json.loads((shared / "roots.json").read_text(encoding="utf-8")), "fixture")
    env = budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"])
    (Path(env["CARGO_TARGET_DIR"]) / "still-running.o").write_bytes(b"o" * 32)
    their_token, finished = "a" * 32, "b" * 32
    for token in (their_token, finished):
        (cfg["controlled_root"] / "runs" / token).mkdir(parents=True)
    earlier = budget.Lease(cfg["lock"], "earlier", policy, cfg)
    earlier.acquire(timeout=0)
    earlier.release()
    holding = budget.Lease(cfg["lock"], "holding", policy, cfg)
    holding.acquire(timeout=0)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:  # generation 0 runs again, as a holder that lost the slot without noticing yet would
        (cfg["lock"] / "lease.0.released").unlink()
        (cfg["lock"] / "lease.0").write_text(generation_record(
            budget, 0, pid=sleeper.pid, start=budget.process_start(sleeper.pid), token=their_token,
            roots=holding.roots()), encoding="utf-8")
        result = holding.reclaim(probe=quiet_probe)
        ctx.check("a warning-line reclaim keeps the shared build output and a running generation's run directory",
                  (Path(env["CARGO_TARGET_DIR"]) / "still-running.o").exists()
                  and (cfg["controlled_root"] / "runs" / their_token).exists()
                  and not (cfg["controlled_root"] / "runs" / finished).exists()
                  and result.get("running_generations") == [0])
    except AttributeError as error:
        ctx.check("the holder runs the warning-line reclaim: " + repr(error), False)
    finally:
        sleeper.kill()
        sleeper.wait()
    holding.reclaim(probe=quiet_probe)
    ctx.check("once that generation is gone, the reclaim clears the shared build output and its run directory",
              not (Path(env["CARGO_TARGET_DIR"]) / "still-running.o").exists()
              and not (cfg["controlled_root"] / "runs" / their_token).exists())
    holding.release()


def link_root_tests(ctx, root, budget, policy, base):
    """B11 and B13 (second review): a controlled or environment root must be a real directory with no
    link in its own path, and a registered repository must be measurable; anything else is a
    measurement failure or a refusal, never zero."""
    work = resolved(base / "link-roots")
    real = work / "real"
    (real / "controlled" / "tmp").mkdir(parents=True)
    (real / "controlled" / "tmp" / "held-by-other").write_bytes(b"h" * 100)
    linked = work / "linked"
    dir_link(linked, real)
    via = linked / "controlled"
    for label, top in (("a measured root reached through a link in its path", via), ("a measured root that is a link", linked)):
        ctx.rejects(label + " is a measurement failure, never zero", OSError,
                    lambda top=top: budget.observe_host({"measured": [str(top)], "repos": {}}))
    ran = subprocess.run([sys.executable, "-", str(via)], input=budget.WALK_SCRIPT.encode(), capture_output=True)
    ctx.check("the walk sent to another platform counts a root reached through a link as unreadable",
              ran.returncode == 0 and str(via) in json.loads(ran.stdout)["unreadable"])
    ctx.rejects("empty() refuses a directory with a link in its own path", OSError, lambda: budget.empty(via / "tmp"))
    ctx.check("and removes nothing behind it", (real / "controlled" / "tmp" / "held-by-other").exists())
    ctx.rejects("controlled_env refuses a controlled root with a link in its own path", OSError,
                lambda: budget.controlled_env(policy, via))
    env = {name: str(via / relative) for name, relative in policy["controlled_env"].items()}
    ctx.check("check_env refuses a controlled root with a link in its own path", budget.check_env(env, policy, via) != [])
    # The slot binds its env root first, writing nothing through a link, so the holder's env root
    # is real here and its controlled root is the one reached through a link.
    ctx.rejects("the slot is never taken over an env root with a link in its own path", OSError,
                lambda: budget.Lease(work / "lock-linked", "binder", policy,
                                     {"controlled_root": via, "env_root": via}).acquire(timeout=0))
    ctx.check("and nothing is written behind it", not (real / "controlled" / "slot-id").exists())
    host = {"controlled_root": via, "env_root": work / "real-env"}
    lease = budget.Lease(work / "lock", "reclaimer", policy, host)
    lease.acquire(timeout=0)
    try:
        ctx.rejects("the warning-line reclaim refuses a root with a link in its own path", OSError, lease.reclaim)
    except AttributeError as error:
        ctx.check("the holder runs the warning-line reclaim: " + repr(error), False)
    lease.release()
    ctx.check("and removes nothing behind it", (real / "controlled" / "tmp" / "held-by-other").exists())
    bare = work / "registered-without-git"
    (bare / "target").mkdir(parents=True)
    (bare / "target" / "huge.o").write_bytes(b"o" * 100)
    ctx.rejects("a registered repository without .git is a measurement failure, never skipped", OSError,
                lambda: budget.observe_host({"measured": [], "repos": {"core": bare}}))


def sampling_tests(ctx, root, budget, policy, base):
    """B15 (second review): the in-flight sampler starts only once the work has, a stage keeps a sample
    whose span overlaps the work's, and a refused suite still writes its record."""
    from unittest import mock
    events = []
    record = budget.stage("instant", lambda: events.append("run"), lambda: events.append("measure") or 0, policy,
                          interval=0)
    ctx.check("the in-flight sample starts only after the work has started",
              events[:2] == ["measure", "run"] and events[2] == "measure")
    ctx.check("a stage whose work ends before any sample overlaps it records a missing measurement and fails",
              record["status"] == "fail" and any("missing" in p and "during" in p for p in record["problems"]))
    ctx.check("validate() finds from the timestamps that no sample overlapped the work",
              budget.validate(dict(record, problems=[], status="pass"), policy) != [])
    # Python 3.12's time.time() on Windows ticks every 15.6 ms, so a sample just after the work can
    # carry the work's own end time (core060-r2-guard/final-win). A clock that never moves is the
    # extreme of that.
    events.clear()
    with mock.patch.object(budget.time, "time", return_value=1e9):
        record = budget.stage("coarse-clock", lambda: events.append("run"), lambda: events.append("measure") or 0,
                              policy, interval=0)
    ctx.check("a sample after the work never overlaps it, however coarse the wall clock",
              events[:2] == ["measure", "run"] and record["status"] == "fail"
              and any("missing" in p and "during" in p for p in record["problems"])
              and budget.validate(dict(record, problems=[], status="pass"), policy) != [])
    work_fn, measure = lasting(counter([10, 20, 30, 0]))
    record = budget.stage("sampled", work_fn, measure, policy, interval=0)
    spans = [o for o in record["observations"] if o["at"] == "during"]
    work = record.get("work") or {}
    ctx.check("a stage keeps a sample whose span overlaps its work, and validates",
              record["status"] == "pass" and budget.validate(record, policy) == [] and bool(spans)
              and all(o.get("start", 0) >= work.get("start", 1) for o in spans)
              and any(o.get("start", 1) <= work.get("end", 0) for o in spans))
    early = [dict(o, start=work.get("start", 0) - 2, end=work.get("start", 0) - 1) if o["at"] == "during" else o
             for o in record["observations"]]
    ctx.check("a record whose in-flight sample ended before its work started does not validate",
              budget.validate(dict(record, observations=early), policy) != [])

    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    suite = load(root, "ci/suite.py", "suite_module")
    host = fixture_roots_host(resolved(base / "sampling"), "refused")
    cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
    (cfg["controlled_root"] / "cargo-home/registry").mkdir(parents=True)
    out = host / "not-yet" / "deeper" / "out"
    saved = dict(os.environ)
    try:
        with mock.patch.object(budget, "host", return_value=cfg), \
                mock.patch.object(budget, "observe_host", return_value=policy["hard_limit_bytes"] + 1):
            code = suite.guarded(out, "fixture")
    except Exception as error:
        code = repr(error)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    stage_record = out.parent / (out.name + "-k16-stage.json")
    ctx.check("a suite refused over H creates its output's parents and writes its K16 record",
              code not in (0, None) and stage_record.is_file()
              and json.loads(stage_record.read_text(encoding="utf-8"))["status"] == "fail")


def business_build_tests(ctx, root, budget, policy, base):
    """B14 (second review): check.py runs a card that builds in the slot, in the controlled
    environment it sets itself, inside a K16 stage that refuses to start over H; a card that does not
    build takes no stage, and a card in an inherited slot leaves the measuring to its holder."""
    import argparse
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    check = load(root, "ci/check.py", "check_module")
    work = resolved(base / "business")
    host = fixture_roots_host(work, "host")
    cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
    cards = json.loads((root / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    ctx.check("the governance cards CORE-059 and CORE-060 do not build, so they run while the host is over H",
              not cards["CORE-059"].get("rust") and not cards["CORE-060"].get("rust"))
    real_run, real_output = subprocess.run, subprocess.check_output
    ran, measured = [], []

    def faked(command, *args, **kwargs):
        if command[0] in ("cargo", "rustc") or any(str(part).endswith("worker.py") for part in command):
            ran.append({"command": [str(c) for c in command], "env": kwargs.get("env") or dict(os.environ)})
            if command[0] == "cargo":
                time.sleep(0.2)  # long enough for the in-flight sample
            return subprocess.CompletedProcess(command, 0, b"", b"")
        return real_run(command, *args, **kwargs)

    def versions(command, *args, **kwargs):
        if fixture_tool(command) in ("cargo", "rustc"):
            return fixture_version(command)
        return real_output(command, *args, **kwargs)

    def card(name, out, total, extra=None):
        ran.clear()
        measured.clear()
        controlled = set(policy["controlled_env"]) | {"YUKI_V4_LEASE", "YUKI_V4_HOST"}
        values = {k: v for k, v in os.environ.items() if k not in controlled}
        values.update(YUKI_V4_ROOTS_PATH=str(host / "roots.json"), YUKI_V4_HOST="fixture", **(extra or {}))
        with mock.patch.dict(os.environ, values, clear=True), \
                mock.patch.object(subprocess, "run", faked), mock.patch.object(subprocess, "check_output", versions), \
                mock.patch.object(budget, "execute", faked, create=True), \
                mock.patch.object(budget, "observe_host", side_effect=lambda _: measured.append(1) or total):
            code = check.run_card(argparse.Namespace(card=name, out=work / out, fault=None))
        manifest = json.loads((work / out / "manifest.json").read_text(encoding="utf-8"))
        stage = work / out / "k16-stage.json"
        return code, manifest, json.loads(stage.read_text(encoding="utf-8")) if stage.exists() else None

    h = policy["hard_limit_bytes"]
    code, manifest, stage = card("CORE-005", "over-h", h + 1)
    ctx.check("a card that builds, run alone over H, is refused by K16 before it compiles, and fails",
              code != 0 and manifest["status"] == "failed" and "K16" in (manifest["failure"] or "")
              and not any(r["command"][0] == "cargo" for r in ran))
    ctx.check("the refused card writes its failing K16 record",
              stage is not None and stage["status"] == "fail"
              and any("over H" in p for p in stage["problems"]))
    code, manifest, stage = card("CORE-005", "under-h", 10)
    builds = [r for r in ran if r["command"][0] == "cargo"]
    inside = str(cfg["env_root"])
    ctx.check("below H the card compiles inside its K16 stage, in the controlled environment check.py set itself",
              stage is not None and stage.get("work") is not None and bool(builds)
              and all(r["env"].get(name, "").startswith(inside) for r in builds
                      for name in ("CARGO_TARGET_DIR", "TMPDIR", "CARGO_HOME"))
              and all(r["env"].get("YUKI_V4_LEASE") for r in builds))
    guarded = dict(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]))  # as the suite sets it
    before = lease_files(cfg["lock"])
    code, manifest, stage = card("CORE-060", "governance", h + 1, guarded)
    ctx.check("a card that does not build takes no K16 stage and no slot in check.py",
              not measured and stage is None and lease_files(cfg["lock"]) == before
              and any(str(p).endswith("worker.py") for r in ran for p in r["command"]))
    holder = budget.Lease(cfg["lock"], "core:suite", policy, cfg)
    holder.acquire(timeout=0)
    try:
        code, manifest, stage = card("CORE-005", "inherited", h + 1, dict(guarded, YUKI_V4_LEASE=holder.token))
    finally:
        holder.release()
    ctx.check("a card in a slot it inherited from the suite leaves the measuring to the suite",
              not measured and stage is None and (manifest.get("build_slot") or {}).get("slot") == "inherited")


def plan_check_tests(ctx, root, budget, policy, base):
    """B17 (second review): clean.py validates the whole plan before it takes the slot."""
    work = resolved(base / "plan-check")
    plan = work / "plan.json"
    plan.write_bytes(json.dumps({"format": 1, "dry_run": True, "actions": []}).encode())
    approved = hashlib.sha256(plan.read_bytes()).hexdigest()
    host = fixture_roots_host(work, "host")
    stale = generation_record(budget, 0)
    (host / "lock/lease.0").write_text(stale, encoding="utf-8")
    done = subprocess.run([sys.executable, str(root / "ci/v4/clean.py"), "apply", str(plan), "--approve", approved,
                           "--apply", "--host", "fixture"], capture_output=True,
                          env=dict(os.environ, YUKI_V4_ROOTS_PATH=str(host / "roots.json")))
    ctx.check("an approved plan in another format is refused before the slot is taken",
              done.returncode != 0 and (host / "controlled/tmp/leftover.bin").is_file()
              and lease_files(host / "lock") == ["lease.0"] and not (host / "lock/lease-log.jsonl").exists())


def second_review_guard_tests(ctx, root, budget, policy, base):
    """The second review's capacity-guard findings, one function per finding."""
    return {"generations": generation_tests(ctx, root, budget, policy, base),
            "groups": group_tests(ctx, root, budget, policy, base),
            "link_roots": link_root_tests(ctx, root, budget, policy, base),
            "sampling": sampling_tests(ctx, root, budget, policy, base),
            "business_build": business_build_tests(ctx, root, budget, policy, base),
            "plan_check": plan_check_tests(ctx, root, budget, policy, base),
            "driver_source": driver_source_tests(ctx, root, budget, policy, base)}


DRIVEN = """import json
def drive(S, roots=None, policy=None, measure=None):
    print("DRIVEN " + json.dumps({"roots": roots, "policy": policy}), flush=True)
    return 0
"""


def driver_source_tests(ctx, root, budget, policy, base):
    """B19 (second review): the driver verifies the snapshot, roots and policy the launcher sent with
    explicit checks that survive optimize=1, and hands exactly those roots and policy to drive()."""
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    windows = load(root, "ci/windows.py", "windows_module")
    work = resolved(base / "driver-source")
    snapshot = work / "snapshot.zip"
    snapshot.write_bytes(zipped({"ci/windows.py": DRIVEN.encode()}))
    sent = {"roots": work / "roots.json", "policy": work / "policy.json"}
    sent["roots"].write_bytes(json.dumps({"format": 1, "hosts": {"sent": {}}}).encode())
    sent["policy"].write_bytes(json.dumps({"sent": "policy"}).encode())

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()
    good = {"snapshot": str(snapshot), "runner": "", "zip_sha256": sha(snapshot), "roots_path": str(sent["roots"]),
            "roots_sha256": sha(sent["roots"]), "policy_path": str(sent["policy"]), "policy_sha256": sha(sent["policy"])}

    def run_driver(settings):
        path = work / (os.urandom(4).hex() + "-driver.py")
        path.write_text("SETTINGS = " + repr(json.dumps(settings)) + "\n" + windows.DRIVER, encoding="utf-8")
        done = subprocess.run([sys.executable, "-O", str(path)], capture_output=True, text=True)
        driven = [line for line in done.stdout.splitlines() if line.startswith("DRIVEN ")]
        return done.returncode, json.loads(driven[0][len("DRIVEN "):]) if driven else None
    code, driven = run_driver(good)
    ctx.check("the driver, run with optimize=1, hands drive() exactly the roots and policy the launcher sent",
              code == 0 and driven == {name: json.loads(path.read_bytes()) for name, path in sent.items()})
    for key, label in (("zip_sha256", "snapshot"), ("roots_sha256", "roots"), ("policy_sha256", "policy")):
        code, driven = run_driver(dict(good, **{key: "0" * 64}))
        ctx.check(f"the driver, run with optimize=1, refuses a {label} whose digest differs",
                  code not in (0, None) and driven is None)


def build_sites(root, case):
    """Where a card's own code compiles, packages or downloads, as {file: [(what, line), ...]}: each
    list literal that starts a cargo command, each call of contract.install, contract.build or
    contract.crate, and each call of a prepare step, in the card's case and in every local module or
    script it imports or names, followed transitively. The runners are left out: check.py compiles a
    card by its registry entry alone, which the caller checks against the same registry."""
    import ast
    import re
    script = re.compile(r"(?:ci|tests)/[\w./-]+\.py")
    runners = {"ci/check.py", "ci/suite.py", "ci/windows.py"}

    def local(name):
        parts = name.split(".")
        found = [root.joinpath(*parts).with_suffix(".py"), root.joinpath(*parts, "__init__.py")]
        found += [root / folder / (parts[0] + ".py") for folder in ("ci", "ci/v4", "tests/harness")]
        return [path for path in found if path.is_file()]

    def edges(tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield from local(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                yield from local(node.module)
                for alias in node.names:
                    yield from local(node.module + "." + alias.name)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield from (root / name for name in script.findall(node.value) if (root / name).is_file())

    def sites(tree):
        for node in ast.walk(tree):
            if isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant) \
                    and node.elts[0].value == "cargo":
                yield "cargo", node.lineno
            elif isinstance(node, ast.Call):
                function = node.func
                name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", None)
                owner = function.value.id if isinstance(function, ast.Attribute) and isinstance(
                    function.value, ast.Name) else None
                if name in ("prepare", "fetch_crates") or (
                        owner == "contract" and name in ("install", "build", "crate")):
                    yield (owner + "." if owner else "") + name, node.lineno

    found, seen, stack = {}, set(), [root / case]
    while stack:
        path = stack.pop().resolve()
        name = path.relative_to(root.resolve()).as_posix()
        if name in seen or name in runners:
            continue
        seen.add(name)
        tree = ast.parse(path.read_bytes())
        if hits := list(sites(tree)):
            found[name] = hits
        stack.extend(edges(tree))
    return found


def build_registry_tests(ctx, root, budget, policy, base):
    """B10 (third review): ci/checks.json says whether each card builds, derived from what the card
    runs, and check.py guards each card that does: over H, CORE-031, CORE-053 and CORE-045 compile and
    download nothing, and CORE-045 prepares its consumer inputs only inside its K16 stage."""
    import argparse
    import types
    import urllib.request
    from unittest import mock
    cards = json.loads((root / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    ctx.equal("ci/checks.json says for every card whether it builds",
              sorted(card for card, spec in cards.items() if not isinstance(spec.get("builds"), bool)), [])
    reached = {card: build_sites(root, spec["case"]) for card, spec in cards.items()}
    derived = {card for card, spec in cards.items() if reached[card] or spec.get("rust") or spec.get("consumer_matrix")}
    ctx.equal("every card whose run reaches cargo, contract.install or a prepare step is registered as building",
              sorted(card for card in derived if cards[card].get("builds") is not True), [])
    ctx.equal("every card registered as building reaches one of them",
              sorted(card for card, spec in cards.items() if spec.get("builds") and card not in derived), [])
    ctx.check("CORE-031 and CORE-053 reach contract.install, so they build",
              bool(reached["CORE-031"]) and bool(reached["CORE-053"]))
    ctx.check("the governance cards CORE-059 and CORE-060 do not build, so they run while the host is over H",
              cards["CORE-059"].get("builds") is False and cards["CORE-060"].get("builds") is False)

    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    check = load(root, "ci/check.py", "check_module")
    work = resolved(base / "build-registry")
    host = fixture_roots_host(work, "host")
    events, real_output = [], subprocess.check_output

    def named(command):
        return next((Path(str(p)).name for p in command if str(p).endswith(".py")), Path(str(command[0])).name)

    def ran(command, *args, **kwargs):
        events.append(("run", named(command)))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    def versions(command, *args, **kwargs):
        if fixture_tool(command) not in ("cargo", "rustc"):
            return real_output(command, *args, **kwargs)
        events.append(("run", fixture_tool(command)))
        return fixture_version(command)

    def download(*args, **kwargs):
        events.append(("download", "urlopen"))
        raise OSError("this test has no network")
    inputs = types.ModuleType("compat_matrix")
    inputs.prepare = lambda *args, **kwargs: events.append(("download", "prepare")) or {}

    # A shell that already points every controlled variable into the host's roots, as a suite does.
    cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
    exported = budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"])

    def card(name, out, total):
        events.clear()
        controlled = set(policy["controlled_env"]) | {"YUKI_V4_LEASE", "YUKI_V4_HOST"}
        values = {k: v for k, v in os.environ.items() if k not in controlled}
        values.update(exported, YUKI_V4_ROOTS_PATH=str(host / "roots.json"), YUKI_V4_HOST="fixture")
        with mock.patch.dict(os.environ, values, clear=True), mock.patch.dict(sys.modules, {"compat_matrix": inputs}), \
                mock.patch.object(budget, "execute", ran), mock.patch.object(subprocess, "check_output", versions), \
                mock.patch.object(urllib.request, "urlopen", download), \
                mock.patch.object(budget, "observe_host", side_effect=lambda _: events.append(("measure", total)) or total):
            code = check.run_card(argparse.Namespace(card=name, out=work / out, fault=None))
        stage = work / out / "k16-stage.json"
        return code, json.loads(stage.read_text(encoding="utf-8")) if stage.exists() else None

    outcomes = {}
    for name in ("CORE-031", "CORE-053", "CORE-045"):
        code, stage = card(name, name + "-over-h", policy["hard_limit_bytes"] + 1)
        outcomes[name] = sorted({what for kind, what in events if kind != "measure"})
        ctx.check(f"over H, {name} is refused by K16 before it compiles or downloads anything",
                  code != 0 and outcomes[name] == [] and stage is not None and stage["status"] == "fail"
                  and any("over H" in p for p in stage["problems"]))
    card("CORE-045", "CORE-045-under-h", 10)
    order = [kind for kind, _ in events]
    ctx.check("CORE-045 prepares its consumer inputs only inside its K16 stage, after the stage's first measurement",
              "download" in order and "measure" in order and order.index("measure") < order.index("download"))
    return {"over_h_calls": outcomes, "under_h_order": order[:3]}


GATED = """
import os, sys
sys.path.insert(0, sys.argv[1])
import budget
lease = budget.Lease(sys.argv[2], "dies-before-publishing", budget.load_policy())
lease.acquire(timeout=0)
budget.Lease._write_beat = lambda self: os._exit(9)  # it dies once the child exists, before recording it
lease.spawn([sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", sys.argv[3]])
"""


def gate_tests(ctx, root, budget, policy, base):
    """B11 (third review): on POSIX a stage child starts its work only once the generation record names
    its process group, and never if its holder dies first. A generation of the other platform is live
    whatever its heartbeat, since this side cannot see its job or group; only a later holder on its
    own platform may end it, once its processes are gone."""
    from unittest import mock
    work = resolved(base / "gate")
    if os.name != "nt":
        lease = budget.Lease(work / "lock", "gate", policy)
        lease.acquire(timeout=0)
        marker, seen = work / "ran", []
        real_write = budget.Lease._write_beat

        def publishing(self):
            if not seen:
                time.sleep(0.5)  # a slow publish: the child must not start meanwhile
                seen.append(marker.exists())
            return real_write(self)
        try:
            with mock.patch.object(budget.Lease, "_write_beat", publishing):
                done = budget.execute([sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", str(marker)],
                                      timeout=30)
        finally:
            lease.release()
        ctx.check("a stage child starts its work only once the generation record names its process group",
                  seen == [False] and done.returncode == 0 and marker.exists())
        script, orphan = base / "gated.py", work / "orphan-ran"
        script.write_text(GATED, encoding="utf-8")
        subprocess.run([sys.executable, str(script), str(root / "ci/v4"), str(work / "dying"), str(orphan)],
                       capture_output=True, timeout=60)
        time.sleep(1.5)
        ctx.check("a stage child whose holder dies before recording it exits without running its work",
                  not orphan.exists())

    cross = work / "cross"
    cross.mkdir()
    other = "linux" if budget.platform_name() != "linux" else "windows"
    (cross / "lease.0").write_text(generation_record(
        budget, 0, platform=other, heartbeat=0, job="Local\\yuki-v41-fixture" if other == "windows" else None),
        encoding="utf-8")
    asked = []
    with mock.patch.object(budget, "job_alive", side_effect=lambda name: asked.append(name) or False), \
            mock.patch.object(budget, "group_alive", side_effect=lambda group: asked.append(group) or False):
        verdict = budget.Lease(cross, "this-side", policy).judge(0)
    ctx.check("a generation of the other platform is live whatever its heartbeat, and this side never judges its processes",
              verdict[0] == "live" and asked == [])
    ctx.equal("a waiter on this side finds that slot busy", attempt(budget.Lease(cross, "this-side", policy), 0), "busy")
    with mock.patch.object(budget, "platform_name", return_value=other):
        theirs = budget.Lease(cross, "their-side", policy)
        taken = attempt(theirs, 0)
        if theirs.held:
            theirs.release()
    ctx.check("a later holder on that generation's own platform takes the slot once its holder and processes are gone",
              taken == "held" and any(e.get("generation") == 0 for e in theirs.recovery or []))
    return {"cross_platform_verdict": list(verdict)}


def group_end_tests(ctx, root, budget, policy, base):
    """B12 (third review): a POSIX process group is signalled only while its leader is unreaped, alive or
    a zombie, so the number cannot belong to another group; a group whose leader was reaped some other
    way is never signalled, and the lease records it. On Windows a tree is a job, named by a handle."""
    from unittest import mock
    if os.name == "nt":
        return {"skipped": "a Windows tree is a job, never a reusable number"}
    lock = resolved(base / "group-end") / "lock"
    lease = budget.Lease(lock, "group-end", policy)
    lease.acquire(timeout=0)
    signals = []
    real_killpg = os.killpg

    def watched(group, number):
        if number == signal.SIGKILL:
            signals.append((group, budget.process_start(group) is not None))
        return real_killpg(group, number)
    try:
        with mock.patch.object(budget.os, "killpg", watched):
            budget.execute([sys.executable, "-c", "print('done')"], capture_output=True, timeout=30)
            with contextlib.suppress(subprocess.TimeoutExpired):
                budget.execute([sys.executable, "-c", "import time; time.sleep(30)"], capture_output=True, timeout=0.5)
        ctx.check("a stage child's group is signalled only while its leader is unreaped, on exit and on a timeout",
                  len(signals) >= 2 and all(unreaped for _, unreaped in signals))
        signals.clear()
        child = lease.spawn([sys.executable, "-c", "pass"])
        os.waitpid(child.pid, 0)  # reaped behind the lease's back
        with mock.patch.object(budget.os, "killpg", watched):
            lease.release()
        log = [json.loads(line) for line in (lock / "lease-log.jsonl").read_text(encoding="utf-8").splitlines()]
        ctx.check("a group whose leader was reaped elsewhere is never signalled, and the lease records it",
                  not [g for g, _ in signals if g == child.pid]
                  and any(e["event"] == "group not signalled" and e.get("group") == child.pid for e in log))
    finally:
        if lease.held:
            lease.release()
    return {"signals_checked": True}


class StandInSlot:
    """A lease whose slot a newer generation takes when take() is called, or already has."""

    def __init__(self, held=True):
        self.lost = None
        if not held:
            self.take()

    def take(self):
        self.lost = "generation 9 took the slot"

    def still_held(self):
        return self.lost is None

    def open_stage(self, name):
        pass

    def close_stage(self, name):
        pass


def slot_loss_tests(ctx, budget, policy):
    """B13 (third review): stage() asks whether it still holds the slot before each destructive step;
    once the slot is lost it records that and runs neither the reclaim nor the cleanup."""
    warn = policy["warning_bytes"]
    calls = []
    record = budget.stage("lost-before", lambda: calls.append("run"), counter([warn + 1, warn + 1, warn + 1]), policy,
                          reclaim=lambda: calls.append("reclaim"), cleanup=lambda: calls.append("cleanup"), interval=0,
                          lease=StandInSlot(held=False))
    ctx.check("a stage whose slot is already lost runs neither its reclaim, its work nor its cleanup, and fails",
              calls == [] and record["status"] == "fail" and any("lost" in p for p in record["problems"]))
    slot = StandInSlot()
    calls.clear()
    work_fn, measure = lasting(counter([10, 10, 10, 0]))
    record = budget.stage("lost-during", lambda: (calls.append("run"), work_fn(), slot.take()), measure, policy,
                          cleanup=lambda: calls.append("cleanup"), interval=0, lease=slot)
    ctx.check("a stage that loses its slot while it works runs no cleanup afterwards, and fails",
              calls == ["run"] and record["status"] == "fail" and any("lost" in p for p in record["problems"]))
    return {"lost_during": record["problems"]}


def quiet_probe(paths):
    """An open-file probe that inspected every process and found nothing open."""
    return {"held": {}, "complete": True, "gaps": [], "failures": [], "method": "stand-in"}


def reclaim_probe_tests(ctx, root, budget, policy, base):
    """B13 (third review): before it empties each shared directory, the warning-line reclaim rechecks the
    generations and runs the open-file probe there, with the gaps the operator accepted in
    budget-policy.json or in the call; a directory held open, or one the probe could not fully
    check, is kept and recorded."""
    from unittest import mock
    work = resolved(base / "reclaim-probe")

    def fixture(name, lease_policy=policy):
        host = fixture_roots_host(work, name)
        cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
        env = budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"])
        files = {n: Path(env[n]) / (n.lower() + ".bin") for n in ("CARGO_TARGET_DIR", "YUKI_E2E_OUTPUT", "TMPDIR")}
        files["runs"] = cfg["controlled_root"] / "runs" / ("d" * 32) / "left.o"
        for path in files.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"r" * 16)
        lease = budget.Lease(cfg["lock"], "reclaimer", lease_policy, cfg)
        lease.acquire(timeout=0)
        return lease, files

    def reclaimed(name, lease_policy=policy, **options):
        lease, files = fixture(name, lease_policy)
        try:
            result = lease.reclaim(**options)
        except TypeError as error:  # a reclaim that takes no probe
            result = {"error": repr(error)}
        finally:
            lease.release()
        return result, files

    asked = []

    def holding(paths):
        asked.append(sorted(map(str, paths)))
        return dict(quiet_probe(paths), held={p: [str(p)] for p in paths if "cargo-target" in str(p)})
    result, files = reclaimed("held", probe=holding)
    skipped = result.get("skipped") or {}
    ctx.check("the warning-line reclaim probes each shared directory before it empties it, and keeps one held open",
              files["CARGO_TARGET_DIR"].exists() and not any(files[n].exists() for n in ("YUKI_E2E_OUTPUT", "TMPDIR", "runs"))
              and len(asked) == 4 and any("cargo-target" in d and "open" in r for d, r in skipped.items()))

    def incomplete(paths):
        return dict(quiet_probe(paths), complete=False, gaps=[{"pid": 7, "uid": 0, "executable": "/fixture/daemon"}])
    result, files = reclaimed("incomplete", probe=incomplete)
    ctx.check("a directory the probe could not fully check is kept and recorded",
              all(p.exists() for p in files.values()) and len(result.get("skipped") or {}) == 4)
    accepted = {"identities": [[0, "/fixture/daemon"]], "reason": "a fixture daemon the operator inspected"}
    result, files = reclaimed("accepted-call", probe=incomplete, accepted_gaps=accepted)
    ctx.check("gaps the call accepts let the reclaim proceed", not any(p.exists() for p in files.values()))
    in_policy = dict(policy, reclaim=dict(policy.get("reclaim") or {}, accepted_gaps=accepted))
    result, files = reclaimed("accepted-policy", in_policy, probe=incomplete)
    ctx.check("gaps budget-policy.json accepts let the reclaim proceed", not any(p.exists() for p in files.values()))

    looks = []

    def started_meanwhile(self, *args, **kwargs):  # another generation of this side starts after the first look
        looks.append(1)
        return [] if len(looks) == 1 else [(7, "e" * 32)]
    lease, files = fixture("recheck")
    try:
        with mock.patch.object(budget.Lease, "_others_running", started_meanwhile):
            result = lease.reclaim(probe=quiet_probe)
    finally:
        lease.release()
    ctx.check("a generation that starts during the reclaim keeps every shared directory not yet emptied",
              not files["CARGO_TARGET_DIR"].exists() and files["YUKI_E2E_OUTPUT"].exists() and files["TMPDIR"].exists())

    lease, files = fixture("real-probe")
    try:
        with open(files["CARGO_TARGET_DIR"], "rb"):
            result = lease.reclaim()
    finally:
        lease.release()
    ctx.check("with the real open-file probe, a build output file held open survives the reclaim, and the skip is recorded",
              files["CARGO_TARGET_DIR"].exists() and any("cargo-target" in d for d in result.get("skipped") or {}))
    return {"real_probe_skipped": sorted((result.get("skipped") or {}).values())}


def make_dir_tests(ctx, root, budget, policy, base):
    """B14 (third review): one function makes every root this guard writes under. Each existing
    component must be a real directory and each missing one is made by os.mkdir after an lstat, so
    nothing is ever created through a link; the lease, controlled_env() and clean.py use it."""
    from unittest import mock
    work = resolved(base / "make-dirs")
    real = work / "real"
    real.mkdir()
    linked = work / "linked"
    dir_link(linked, real)
    made = []
    real_mkdir = os.mkdir

    def recording(path, *args, **kwargs):
        made.append(str(path))
        return real_mkdir(path, *args, **kwargs)

    def refused(operation):
        made.clear()
        try:
            with mock.patch.object(os, "mkdir", recording):
                operation()
        except OSError:
            return made == []
        return False
    ctx.check("controlled_env refuses a root reached through a link before it creates anything",
              refused(lambda: budget.controlled_env(policy, linked / "root")) and not (real / "root").exists())
    ctx.check("the lease refuses a lock directory reached through a link before it creates anything",
              refused(lambda: budget.Lease(linked / "lock", "linked", policy).acquire(timeout=0))
              and not (real / "lock").exists())
    target = work / "new" / "deeper" / "root"
    made.clear()
    try:
        with mock.patch.object(os, "mkdir", recording):
            result = budget.make_real_dir(target)
    except AttributeError:
        result = None
    ctx.check("make_real_dir makes each missing component with os.mkdir and returns the real directory",
              result == target and made == [str(work / "new"), str(work / "new" / "deeper"), str(target)])

    def swapped(path, *args, **kwargs):  # another process puts a link where a missing component goes
        if Path(path).name == "swapped":
            dir_link(Path(path), real)
            raise FileExistsError(17, "File exists", str(path))
        return real_mkdir(path, *args, **kwargs)
    try:
        with mock.patch.object(os, "mkdir", swapped):
            budget.make_real_dir(work / "swapped" / "below")
        outcome = "made"
    except OSError:
        outcome = "refused"
    except AttributeError as error:
        outcome = repr(error)
    ctx.check("a link put where a missing component was about to be made is refused, and nothing is made through it",
              outcome == "refused" and not (real / "below").exists())
    return {"swapped": outcome}


def precheck_tests(ctx, root, budget, policy, base):
    """B15 (third review): a stage that knows the logical size it is about to create, such as DESK-005's
    sparseimage, is refused before it creates anything when the host's total plus that size exceeds
    H, and the refusal is recorded. budget.py precheck is the packaging stage's entry point."""
    work = resolved(base / "precheck")
    host = fixture_roots_host(work, "host")
    cfg = budget.host(json.loads((host / "roots.json").read_text(encoding="utf-8")), "fixture")
    created, image = [], 11 * 2 ** 30

    def package(planned, record):
        try:
            budget.precheck(cfg, planned, policy, out=record, measure=lambda: 2 ** 20)
        except Exception as error:
            return type(error).__name__
        created.append(planned)  # the stand-in image creator
        return "created"
    refused = package(image, work / "refused.json")
    record = json.loads((work / "refused.json").read_text(encoding="utf-8")) if (work / "refused.json").exists() else {}
    ctx.check("a known 11 GiB image is refused before its creator is called, and the refusal is recorded",
              refused == "Refused" and created == [] and record.get("status") == "fail"
              and record.get("planned_bytes") == image and record.get("pre_stage") == 2 ** 20)
    ctx.check("a planned image that fits under H is created once",
              package(2 ** 30, work / "fits.json") == "created" and created == [2 ** 30])
    out = work / "cli.json"
    done = subprocess.run([sys.executable, str(root / "ci/v4/budget.py"), "precheck", "--host", "fixture",
                           "--planned-bytes", str(image), "--out", str(out)], capture_output=True,
                          env=dict(os.environ, YUKI_V4_ROOTS_PATH=str(host / "roots.json")))
    ctx.check("budget.py precheck, the packaging stage's entry point, exits non-zero and writes the refused record",
              done.returncode != 0 and out.is_file()
              and json.loads(out.read_text(encoding="utf-8")).get("status") == "fail")
    return {"refused": refused}


TREE = """import subprocess, sys, time
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"], stdout=sys.stdout, stderr=sys.stderr)
print(grandchild.pid, flush=True)
time.sleep(40)
"""

ESCAPING = """import os, subprocess, sys
writer = subprocess.Popen([sys.executable, "-c", "import os, time; os.setsid(); time.sleep(40)"],
                          stdout=sys.stdout, stderr=sys.stderr)
print(writer.pid, flush=True)
"""


def ended(budget, pid, seconds=10):
    deadline = time.monotonic() + seconds
    while budget.alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def timeout_tests(ctx, root, budget, policy, base):
    """B16 (third review): a stage child that times out ends with its whole tree, its job on Windows and
    its process group on POSIX, and what is left in its pipes is read within a bound, so a process
    still holding them cannot stall the stage."""
    from unittest import mock
    work = resolved(base / "timeouts")
    tree, escaping = work / "tree.py", work / "escaping.py"
    tree.write_text(TREE, encoding="utf-8")
    escaping.write_text(ESCAPING, encoding="utf-8")
    lease = budget.Lease(work / "lock", "timeouts", policy)
    lease.acquire(timeout=0)
    outcomes, left = {}, []
    try:
        for mode in ("holder", "inherited"):
            if mode == "inherited":
                lease.release()  # this process now runs its children without holding the slot
            started, pid = time.monotonic(), None
            try:
                budget.execute([sys.executable, str(tree)], capture_output=True, timeout=3)
                outcome = "finished"
            except subprocess.TimeoutExpired as error:
                words = (error.stdout or b"").split()
                pid = int(words[0]) if words and words[0].isdigit() else None
                outcome = "timed out"
            seconds = time.monotonic() - started
            outcomes[mode] = {"outcome": outcome, "seconds": round(seconds, 1),
                              "tree_ended": pid is not None and ended(budget, pid)}
            left += [pid] if pid else []
        ctx.check("a timed-out stage child of the holder ends with its whole tree, and execute returns promptly",
                  outcomes["holder"]["outcome"] == "timed out" and outcomes["holder"]["seconds"] < 25
                  and outcomes["holder"]["tree_ended"])
        # A process that inherited the slot shares its process group with the holder's stage child on
        # POSIX: it kills its own child, and the holder ends the group when that stage child ends.
        ctx.check("in a process that inherited the slot a timed-out child returns promptly"
                  + (", its job ending its tree" if os.name == "nt" else ""),
                  outcomes["inherited"]["outcome"] == "timed out" and outcomes["inherited"]["seconds"] < 25
                  and (outcomes["inherited"]["tree_ended"] or os.name != "nt"))
        if os.name != "nt":
            lease = budget.Lease(work / "lock", "escaping", policy)
            lease.acquire(timeout=0)
            started = time.monotonic()
            try:
                with mock.patch.object(budget, "PIPE_GRACE", 2, create=True):
                    done = budget.execute([sys.executable, str(escaping)], capture_output=True, timeout=30)
                code, words = done.returncode, done.stdout.split()
            except subprocess.TimeoutExpired as error:  # the stage child had long exited
                code, words = "stalled", (error.stdout or b"").split()
            seconds = time.monotonic() - started
            left += [int(words[0])] if words and words[0].isdigit() else []
            outcomes["escaped_writer"] = {"exit": code, "seconds": round(seconds, 1)}
            ctx.check("a writer that left the child's group cannot stall it: the rest of the output is read within a bound",
                      code == 0 and seconds < 15 and bool(words))
    finally:
        if lease.held:
            lease.release()
        for pid in left:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
    return outcomes


def interrupt_tests(ctx, root, budget, policy, base):
    """B16 (third review): Ctrl-C, or any BaseException, inside a card's K16 stage still writes the
    failing stage record and runs the cleanup the slot allows; only then does it propagate."""
    import argparse
    from unittest import mock
    if str(root / "ci") not in sys.path:
        sys.path.insert(0, str(root / "ci"))
    check = load(root, "ci/check.py", "check_module")
    work = resolved(base / "interrupt")
    host = fixture_roots_host(work, "host")
    leftover = host / "controlled" / "tmp" / "leftover.bin"

    def ctrl_c(command, *args, **kwargs):
        raise KeyboardInterrupt

    def versions(command, *args, **kwargs):
        if fixture_tool(command) not in ("cargo", "rustc"):
            return real_output(command, *args, **kwargs)
        return fixture_version(command)
    real_output = subprocess.check_output
    controlled = set(policy["controlled_env"]) | {"YUKI_V4_LEASE", "YUKI_V4_HOST"}
    values = {k: v for k, v in os.environ.items() if k not in controlled}
    values.update(YUKI_V4_ROOTS_PATH=str(host / "roots.json"), YUKI_V4_HOST="fixture")
    out = work / "interrupted"
    with mock.patch.dict(os.environ, values, clear=True), mock.patch.object(budget, "execute", ctrl_c), \
            mock.patch.object(subprocess, "check_output", versions), mock.patch.object(budget, "observe_host", return_value=10):
        try:
            check.run_card(argparse.Namespace(card="CORE-005", out=out, fault=None))
            outcome = "returned"
        except KeyboardInterrupt:
            outcome = "re-raised"
    stage = json.loads((out / "k16-stage.json").read_text(encoding="utf-8")) if (out / "k16-stage.json").exists() else None
    ctx.check("Ctrl-C inside a card's K16 stage writes the failing stage record and runs the stage's cleanup, then re-raises",
              outcome == "re-raised" and stage is not None and stage["status"] == "fail" and not leftover.exists())
    lock = host / "lock"
    probe = budget.Lease(lock, "probe", policy)
    ctx.check("and the card's slot is released", probe.judge(probe.current())[0] == "ended")
    return {"outcome": outcome}


def vanishing_entry_tests(ctx, budget, base):
    """A directory being deleted while the observation walks it, which Windows reports as access denied
    until it goes, is gone, not unreadable; one that stays unreadable still fails the observation."""
    tree, outside = base / "vanishing", base / "outside"
    for name in ("going", "stuck", "flip"):
        (tree / name).mkdir(parents=True)
    (tree / "kept.bin").write_bytes(b"1" * 10)
    outside.mkdir()
    (outside / "elsewhere.bin").write_bytes(b"2" * 8192)
    real, refused = os.listdir, []
    named = {(os.lstat(tree / n).st_dev, os.lstat(tree / n).st_ino): n for n in ("going", "stuck", "flip")}

    def listdir(path):  # the walk may list a path or a descriptor it opened
        info = os.fstat(path) if isinstance(path, int) else os.lstat(path)
        name = named.get((info.st_dev, info.st_ino)) if stat.S_ISDIR(info.st_mode) else None
        if name in ("going", "flip") and name not in refused:
            refused.append(name)
            os.rmdir(tree / name)  # its delete completes right after the walk is told no
            if name == "flip" and os.name == "nt":  # and a link to elsewhere takes its name
                import _winapi
                _winapi.CreateJunction(str(outside), str(tree / name))
            elif name == "flip":
                os.symlink(outside, tree / name, target_is_directory=True)
            raise PermissionError(13, "Access is denied", str(tree / name))
        if name == "stuck":
            raise PermissionError(13, "Access is denied", str(tree / name))
        return real(path)
    with mock.patch.object(os, "listdir", listdir):
        total = budget.walk([tree])
    names = [Path(p).name for p in total["unreadable"]]
    ctx.check("a directory deleted while the walk reads it is gone, not unreadable",
              "going" in refused and "going" not in names)
    ctx.check("a directory that stays unreadable still fails the observation", "stuck" in names)
    ctx.check("a refused directory that a link replaces is never listed through the link",
              "flip" in refused and total["logical"] == 10)
    # a directory swapped for a link to elsewhere once its parent has been listed: its entries are never
    # read through the link
    nested = base / "nested"
    (nested / "a" / "b").mkdir(parents=True)
    (nested / "a" / "b" / "own.bin").write_bytes(b"3" * 10)
    (outside / "b").mkdir()
    (outside / "b" / "far.bin").write_bytes(b"4" * 8192)
    real_lstat, swapped = os.lstat, []

    def looking(path, *args, **kwargs):  # the walk reads b, by its path or by its name in a's handle
        if os.fspath(path) in ("b", os.path.join(str(nested / "a"), "b")) and not swapped:
            swapped.append(True)
            os.rename(nested / "a", base / "a-away")
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(nested / "a"))
            else:
                os.symlink(outside, nested / "a", target_is_directory=True)
        return real_lstat(path, *args, **kwargs)
    with mock.patch.object(os, "lstat", looking):
        total = budget.walk([nested])
    ctx.check("a directory swapped for a link after its parent was listed is never read through the link",
              swapped == [True] and total["logical"] <= 10 and total["unreadable"])
    return {"refused": refused, "unreadable": names}


def third_review_guard_tests(ctx, root, budget, policy, base):
    """The third review's capacity-guard findings, B10 to B16."""
    return {"timeouts": timeout_tests(ctx, root, budget, policy, base),
            "build_registry": build_registry_tests(ctx, root, budget, policy, base),
            "gate": gate_tests(ctx, root, budget, policy, base),
            "group_end": group_end_tests(ctx, root, budget, policy, base),
            "slot_loss": slot_loss_tests(ctx, budget, policy),
            "reclaim_probe": reclaim_probe_tests(ctx, root, budget, policy, base),
            "make_dirs": make_dir_tests(ctx, root, budget, policy, base),
            "precheck": precheck_tests(ctx, root, budget, policy, base),
            "interrupt": interrupt_tests(ctx, root, budget, policy, base),
            "vanishing": vanishing_entry_tests(ctx, budget, base)}


# The longest data folder a card gives an owner, which binds <folder>/operator.sock in the card's
# working directory (CORE-048's profile wires).
LONGEST_DATA_FOLDER = "profile-wire-anthropic-anthropic_messages"


def inactive_tests(ctx, budget, policy, base):
    """hjw's Windows and WSL share one slot and one H, and one platform's warm build output nearly
    fills it. A building stage therefore switches the active platform once it has measured the host:
    it empties what the host's other platforms can regenerate (taskbook K16: 先回收非活躍可重建, 再建本槽),
    reaching them as its platform does, never their cargo configuration, anything protected or this
    platform's own roots. Taking the slot alone, as clean.py does, empties nothing, and a host over H
    at the handoff stays red though the switch then empties it."""
    from unittest import mock
    names = policy["controlled_env"]
    h = policy["hard_limit_bytes"]
    mine, other = budget.platform_name(), "other-platform"
    host = base / "host"
    roots = {platform: host / platform for platform in (mine, other)}

    def fill(top):
        for name in ("CARGO_TARGET_DIR", "TMPDIR", "YUKI_E2E_OUTPUT"):
            (top / names[name] / "deep").mkdir(parents=True, exist_ok=True)
            (top / names[name] / "deep" / "file.bin").write_bytes(b"x" * 64)
        for cache in ("registry/cache", "git/db"):
            (top / names["CARGO_HOME"] / cache).mkdir(parents=True, exist_ok=True)
            (top / names["CARGO_HOME"] / cache / "crate.bin").write_bytes(b"c")
        (top / names["CARGO_HOME"] / "config.toml").write_bytes(b"[net]\n")
        (top / "runs" / ("f" * 32)).mkdir(parents=True, exist_ok=True)
        (top / "runs" / ("f" * 32) / "left.txt").write_bytes(b"r")
        (top / "keep").mkdir(exist_ok=True)
        (top / "keep" / "original.json").write_bytes(b"{}")
    for top in roots.values():
        fill(top)
    (host / "lock").mkdir()
    # The other platform's root names this slot, as the first lease its own holder took bound it: a switch
    # empties only a root of its own slot.
    slot = uuid.uuid4().hex.encode()
    for path in (host / "lock", roots[other]):
        (path / "slot-id").write_bytes(slot)

    def entry(other_root, protected=()):
        return {"format": 1, "hosts": {"fixture": {
            "platforms": {mine: {"controlled_root": str(roots[mine])}, other: other_root},
            "repos": {}, "protected": [str(p) for p in protected], "toolchains": [],
            "archive": str(host / "archive"), "lock": str(host / "lock")}}}

    def regenerable(top):
        home = top / names["CARGO_HOME"]
        return [top / names[name] / "deep" / "file.bin" for name in ("CARGO_TARGET_DIR", "TMPDIR", "YUKI_E2E_OUTPUT")] + [
            home / "registry/cache/crate.bin", home / "git/db/crate.bin", top / "runs" / ("f" * 32)]

    def staged(cfg, values=(10, 10, 10, 10, 10), owner="core:inactive"):
        """A switching stage on cfg's host measured by values: (record, whether taking the slot left
        the other platform untouched)."""
        lease = budget.Lease(cfg["lock"], owner, policy, cfg)
        untouched = None
        try:
            lease.acquire(timeout=0)
            untouched = all(p.exists() for p in regenerable(roots[other]))
            record = budget.stage("fixture:switch", lambda: None, counter(list(values)), policy, lease=lease,
                                  switch=lease.reclaim_inactive)
        except Exception as error:
            record = {"error": repr(error)}
        finally:
            if lease.held:
                lease.release()
        return record, untouched
    cfg = budget.host(entry({"controlled_root": str(roots[other])}), "fixture")
    record, untouched = staged(cfg)
    labels = [o.get("at") for o in record.get("observations", [])]
    ctx.check("taking the slot alone, as clean.py does, empties nothing on the other platform", untouched is True)
    ctx.check("a stage switches the slot once it has measured the host",
              labels[:2] == ["pre_stage", "pre_stage_after_switch"])
    ctx.check("emptying the other platform's targets, temporaries, end-to-end output, cargo downloads and runs",
              not any(p.exists() for p in regenerable(roots[other])))
    ctx.check("but never its cargo configuration or anything else under its roots",
              (roots[other] / names["CARGO_HOME"] / "config.toml").exists()
              and (roots[other] / "keep" / "original.json").read_bytes() == b"{}")
    ctx.check("while this platform's own build output stays for reuse",
              all(p.exists() for p in regenerable(roots[mine])))
    switched = record.get("switch") or {}
    ctx.check("the stage record keeps what the switch emptied",
              other in switched and switched[other].get("removed", 0) > 0 and not switched[other].get("skipped"))
    fill(roots[other])
    record, _ = staged(cfg, values=(h + 1, 10, 10, 10, 10))
    ctx.check("a host over H at the handoff stays red though the switch then empties it",
              record.get("status") == "fail" and record.get("over_h") is True
              and record.get("observations", [{}])[0].get("bytes") == h + 1)

    # Nothing protected and nothing of this platform's own is ever a target.
    for label, spec, protected in (
            ("a protected root", {"controlled_root": str(roots[other])}, [roots[other] / "runs"]),
            # A Windows drive seen from WSL keeps Windows' case-blind names: /mnt/d/a is /mnt/d/A.
            ("a protected root written in another case", {"controlled_root": str(roots[other])},
             [str(roots[other] / "runs").swapcase()]),
            ("a protected root written with a \".\" component", {"controlled_root": str(roots[other])},
             [str(roots[other]) + os.sep + "." + os.sep + "runs"]),
            # Windows drops a name's trailing dots and spaces; ".." can name another place through a link.
            ("a protected root written with a trailing dot", {"controlled_root": str(roots[other])},
             [str(roots[other] / "runs") + "."]),
            ("a protected root written through \"..\"", {"controlled_root": str(roots[other])},
             [str(roots[other]) + os.sep + "elsewhere" + os.sep + ".." + os.sep + "runs"]),
            ("this platform's own root", {"controlled_root": str(roots[other]), "env_root": str(roots[mine])}, [])):
        fill(roots[other])
        record, _ = staged(budget.host(entry(spec, protected), "fixture"))
        ctx.check(f"a switch whose targets meet {label} empties nothing there or here",
                  all(p.exists() for p in regenerable(roots[other]) + regenerable(roots[mine]))
                  and bool((record.get("switch") or {}).get(other, {}).get("skipped")))

    # A root reached through a link is refused: nothing behind it goes.
    fill(roots[other])
    outside = base / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "file.bin").write_bytes(b"o")
    linked = roots[other] / names["CARGO_TARGET_DIR"]
    budget.inventory_remove(linked)
    os.symlink(outside, linked, target_is_directory=True)
    record, _ = staged(cfg, owner="core:inactive-link")
    ctx.check("a linked directory of the other platform is skipped, never followed",
              (outside / "deep" / "file.bin").exists()
              and any(names["CARGO_TARGET_DIR"] in key for key in (record.get("switch") or {}).get(other, {}).get(
                  "skipped", {})))

    # A root only a WSL distribution can reach is emptied there, never from this side.
    # Written as the other platform writes it, so this one reaches it only through its views.
    written, views = (("/var/yuki-v41/elsewhere", {"/": "wsl://fixture-ci/"}) if os.name == "nt"
                      else ("X:/yuki-v41/elsewhere", {"X:/": "wsl://fixture-ci/var/"}))
    wsl = {"controlled_root": written, "wsl_exe": "wsl.exe", "wsl_distribution": "fixture-ci", "wsl_user": "ci"}
    data = entry(wsl)
    data["hosts"]["fixture"]["platforms"][mine]["views"] = views
    data["hosts"]["fixture"]["lock"] = {mine: str(host / "lock"), other: "/mnt/x/yuki-v41/lock"}
    cfg = budget.host(data, "fixture")
    seen = []

    def fake_wsl(cfg_, distribution, paths, *args):
        seen.append((distribution, list(paths), args))
        return {path: {"removed": 1} for path in paths}
    lease = budget.Lease(cfg["lock"], "core:inactive-wsl", policy, cfg)
    try:
        with mock.patch.object(budget, "empty_in_wsl", side_effect=fake_wsl, create=True):
            lease.acquire(timeout=0)
            lease.reclaim_inactive()
            with mock.patch.object(lease, "still_held", return_value=False):
                lost = lease.reclaim_inactive()
    except Exception as error:
        seen.append(repr(error))
        lost = None
    finally:
        if lease.held:
            lease.release()
    # Its targets, temporaries and end-to-end output, its cargo downloads, its package caches and compat inputs, and
    # its runs: all fetched or made again on its next run.
    caches = ("UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache", "ELECTRON_CACHE", "ELECTRON_BUILDER_CACHE",
              "PLAYWRIGHT_BROWSERS_PATH")
    expected = sorted(["/var/yuki-v41/elsewhere/" + names[n] for n in ("CARGO_TARGET_DIR", "TMPDIR", "YUKI_E2E_OUTPUT")]
                      + ["/var/yuki-v41/elsewhere/" + names["CARGO_HOME"] + "/" + cache for cache in ("registry", "git")]
                      + ["/var/yuki-v41/elsewhere/" + names[n] for n in caches]
                      + ["/var/yuki-v41/elsewhere/cache/compat", "/var/yuki-v41/elsewhere/runs"])
    ctx.check("a root inside a WSL distribution is emptied by a run in that distribution, told the slot to keep",
              len(seen) == 1 and isinstance(seen[0], tuple) and seen[0][0] == "fixture-ci"
              and sorted(seen[0][1]) == expected and "/mnt/x/yuki-v41/lock" in seen[0][2])
    ctx.check("a holder that lost the slot sends nothing to the distribution",
              len(seen) == 1 and isinstance(lost, dict) and bool(lost.get(other, {}).get("skipped")))
    if os.name != "nt":  # the script that runs in the distribution, here against a fixture /proc
        import pwd
        proc, lock = base / "proc", base / "lock"
        script = getattr(budget, "EMPTY_SCRIPT", "")
        script = script.replace('PROC = "/proc"', f"PROC = {str(proc)!r}")
        me = pwd.getpwuid(os.getuid()).pw_name
        target = base / "script"
        (target / "full" / "deep").mkdir(parents=True)
        (target / "full" / "deep" / "f").write_bytes(b"1")
        (target / "full" / "pointer").symlink_to(outside)
        (target / "linked").symlink_to(outside, target_is_directory=True)
        for name in ("by-cwd", "by-fd", "by-exe", "by-map", "mounted"):
            (target / name).mkdir()
            (target / name / "work.bin").write_bytes(b"w")
        (target / "home" / "registry").mkdir(parents=True)  # under a mount between the root and it
        (target / "home" / "registry" / "crate.bin").write_bytes(b"c")
        (base / "beside" / "inner").mkdir(parents=True)  # under no root the script was given
        (base / "beside" / "inner" / "f").write_bytes(b"b")
        proc.mkdir()
        lock.mkdir()
        token = "5" * 32

        def lease(n, holder=token):
            (lock / f"lease.{n}").write_text(json.dumps({"generation": n, "token": holder}), encoding="utf-8")
        lease(5)

        def process(pid, cwd="/", exe="/bin/sh", fds=(), maps=(), state="S (sleeping)"):
            folder = proc / str(pid)
            (folder / "fd").mkdir(parents=True)
            (folder / "status").write_text(f"Name:\tfixture\nState:\t{state}\n", encoding="utf-8")
            (folder / "cwd").symlink_to(cwd)
            (folder / "exe").symlink_to(exe)
            for n, held in enumerate(fds):
                (folder / "fd" / str(n)).symlink_to(held)
            (folder / "maps").write_text("".join(f"7f00-7f01 r-xp 0 08:01 9 {m}\n" for m in maps), encoding="utf-8")
        process(11, cwd=target / "by-cwd")
        process(12, fds=[target / "by-fd" / "work.bin"])
        process(13, exe=target / "by-exe" / "work.bin")
        process(14, maps=[target / "by-map" / "work.bin"])
        process(15, cwd=target / "full", state="Z (zombie)")  # a zombie holds nothing
        # The script itself, which holds each directory it empties open: /proc/self names it.
        process(17, fds=[target / "full"])
        (proc / "self").symlink_to("17")
        (proc / "17" / "mountinfo").write_text("".join(
            f"{36 + n} 35 98:0 / {str(point).replace(' ', chr(92) + '040')} rw - ext4 /dev/sdx rw\n"
            for n, point in enumerate((target / "mounted" / "inner", target / "home"))), encoding="utf-8")

        def run(user, *paths, generation=5, holder=token, lock_dir=lock):
            try:
                ran = subprocess.run([sys.executable, "-", user, str(lock_dir), str(generation), holder,
                                      json.dumps([str(target)]), *map(str, paths)],
                                     input=script.encode(), capture_output=True, timeout=60)
                return json.loads(ran.stdout.decode().strip().splitlines()[-1]) if ran.returncode == 0 else {}
            except (ValueError, IndexError, subprocess.TimeoutExpired):
                return {}

        def hooked(hook):  # the script with hook run where it begins its work
            return script.replace("\nreport = {}\n", "\n" + hook + "\nreport = {}\n")

        # A tree deeper than the script's recursion limit, lowered here so the tree stays within every
        # platform's PATH_MAX for the K16 walk that may sample it meanwhile: made and, if a script left
        # it, removed through one descriptor at a time.
        (target / "deep-tree").mkdir()
        level = os.open(target / "deep-tree", os.O_RDONLY)
        for _ in range(120):
            os.mkdir("d", dir_fd=level)
            inner = os.open("d", os.O_RDONLY, dir_fd=level)
            os.close(level)
            level = inner
        os.close(level)
        saved, script = script, hooked("sys.setrecursionlimit(60)")
        try:
            report = run(me, target / "deep-tree")
        finally:
            script = saved
        ctx.equal("it empties a tree deeper than its recursion limit", report.get(str(target / "deep-tree")),
                  {"removed": 1})
        level, depth = os.open(target / "deep-tree", os.O_RDONLY), 0
        while True:
            try:
                inner = os.open("d", os.O_RDONLY, dir_fd=level)
            except FileNotFoundError:
                break
            os.close(level)
            level, depth = inner, depth + 1
        while depth:
            up = os.open("..", os.O_RDONLY, dir_fd=level)
            os.close(level)
            level, depth = up, depth - 1
            os.rmdir("d", dir_fd=level)
        os.close(level)
        names = ["full", "linked", "by-cwd", "by-fd", "by-exe", "by-map", "mounted", "absent"]
        report = run(me, *(target / name for name in names))
        ctx.check("the distribution's emptying script empties a directory without following its links",
                  report.get(str(target / "full"), {}).get("removed") == 2 and not any((target / "full").iterdir())
                  and (outside / "deep" / "file.bin").exists())
        ctx.check("and skips a linked root, and a directory a process works in, holds, runs or maps",
                  all("skipped" in report.get(str(target / name), {}) for name in names[1:6])
                  and all((target / name / "work.bin").exists() for name in names[2:6]))
        ctx.check("and a directory something is mounted below",
                  "skipped" in report.get(str(target / "mounted"), {}) and (target / "mounted" / "work.bin").exists())
        ctx.equal("and treats a missing directory as empty", report.get(str(target / "absent")), {"removed": 0})
        report = run(me, target / "home" / "registry", base / "beside" / "inner")
        ctx.check("and one below a mount between the root it was given and itself",
                  "skipped" in report.get(str(target / "home" / "registry"), {})
                  and (target / "home" / "registry" / "crate.bin").exists())
        ctx.check("and one under no root it was given",
                  "skipped" in report.get(str(base / "beside" / "inner"), {}) and (base / "beside" / "inner" / "f").exists())


        # A newer generation takes the slot right after the script's first removal: from then on,
        # nothing the new holder reaches by its own paths goes.
        (target / "swap").mkdir()
        for name in ("a", "b", "c"):
            (target / "swap" / name).mkdir()
            (target / "swap" / name / "f").write_bytes(b"s")
        saved, script = script, hooked(
            "def _newer(real):\n"
            "    def call(*args, **kwargs):\n"
            "        result = real(*args, **kwargs)\n"
            "        with open(os.path.join(lock, 'lease.6'), 'w') as handle:\n"
            "            handle.write('{}')\n"
            "        return result\n"
            "    return call\n"
            "os.unlink, os.rmdir, os.rename = _newer(os.unlink), _newer(os.rmdir), _newer(os.rename)")
        try:
            report = run(me, target / "swap")
        finally:
            script = saved
            (lock / "lease.6").unlink(missing_ok=True)
        ctx.check("a newer generation that takes the slot mid-way finds what it reaches by name untouched",
                  sum((target / "swap" / name / "f").exists() for name in ("a", "b", "c")) >= 2
                  and "skipped" in report.get(str(target / "swap"), {}))

        # Something is mounted below the directory after the script first read the mounts.
        (target / "late" / "inner").mkdir(parents=True)
        (target / "late" / "inner" / "note.txt").write_bytes(b"n")
        saved, script = script, hooked(
            "_read, _calls = mounts, [0]\n"
            "def mounts():\n"
            "    _calls[0] += 1\n"
            "    found = _read()\n"
            f"    return found if found is None or _calls[0] == 1 else found + [{str(target / 'late' / 'inner')!r}]")
        try:
            report = run(me, target / "late")
        finally:
            script = saved
        ctx.check("a mount that appears while the script empties a directory is never entered",
                  any(path.name == "note.txt" for path in (target / "late").rglob("*"))
                  and "skipped" in report.get(str(target / "late"), {}))
        (target / "other").mkdir()
        (target / "other" / "f").write_bytes(b"1")
        stranger = next((p.pw_name for p in pwd.getpwall() if p.pw_uid != os.getuid()), None)
        report = run(stranger, target / "other")
        ctx.check("it empties only a directory the CI user owns",
                  stranger is not None and "skipped" in report.get(str(target / "other"), {})
                  and (target / "other" / "f").exists())
        lease(6, "6" * 32)
        report = run(me, target / "other")
        ctx.check("and nothing once a newer generation took the slot",
                  "skipped" in report.get(str(target / "other"), {}) and (target / "other" / "f").exists())
        (lock / "lease.5").unlink()  # pruned, as later generations prune ended ones
        (lock / "lease.6").unlink()
        lease(7, "7" * 32)
        lease(8, "8" * 32)
        report = run(me, target / "other")
        ctx.check("and nothing once its generation was pruned and later ones hold the slot",
                  "skipped" in report.get(str(target / "other"), {}) and (target / "other" / "f").exists())
        for n in (7, 8):
            (lock / f"lease.{n}").unlink()
        lease(5)
        report = run(me, target / "other", holder="4" * 32)
        ctx.check("and nothing when the generation's lease names another holder",
                  "skipped" in report.get(str(target / "other"), {}) and (target / "other" / "f").exists())
        report = run(me, target / "other", lock_dir=base / "no-lock")
        ctx.check("and nothing when the slot's lock cannot be read",
                  "skipped" in report.get(str(target / "other"), {}) and (target / "other" / "f").exists())
        if os.getuid() != 0:  # root reads every process; anyone else can be shut out of one
            process(16)
            (proc / "16" / "fd").chmod(0)
            try:
                report = run(me, target / "other")
            finally:
                (proc / "16" / "fd").chmod(0o700)
            ctx.check("and nothing while any process cannot be inspected",
                      "skipped" in report.get(str(target / "other"), {}) and (target / "other" / "f").exists())


def merge_gate_tests(ctx, budget, policy, base):
    """What the first full suites on PR #158's merge commit hit, each on a path no single card took."""
    from unittest import mock
    if str(ctx.root / "ci") not in sys.path:
        sys.path.insert(0, str(ctx.root / "ci"))
    # Windows: the suite's own `cargo fetch` failed with WinError 2. CreateProcess looks a bare
    # program up on the parent's PATH, never on the PATH the child is given, as POSIX does.
    folder = base / "bin"
    folder.mkdir(parents=True)
    if os.name == "nt":
        (folder / "yuki-probe.cmd").write_bytes(b"@echo probe-found\r\n")
    else:
        (folder / "yuki-probe").write_bytes(b"#!/bin/sh\necho probe-found\n")
        (folder / "yuki-probe").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    env["PATH"] = str(folder)
    try:
        ran = budget.execute(["yuki-probe"], env=env, capture_output=True, timeout=60)
        found = ran.returncode == 0 and b"probe-found" in ran.stdout
    except OSError:
        found = False
    ctx.check("a stage child's program is looked up on the PATH the child is given", found)

    def refused(command, env, **options):
        try:
            budget.execute(command, env=env, capture_output=True, timeout=60, **options)
        except FileNotFoundError:
            return True
        return False
    elsewhere = base / "parent-bin"
    elsewhere.mkdir()
    cwd = base / "cwd"
    cwd.mkdir()
    for folder_, name in ((elsewhere, "yuki-parent-only"), (cwd, "yuki-cwd-only")):
        if os.name == "nt":
            # A native program: CreateProcess appends only .exe to a bare name, never .cmd.
            shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe", folder_ / (name + ".exe"))
        else:
            (folder_ / name).write_bytes(b"#!/bin/sh\necho ran\n")
            (folder_ / name).chmod(0o755)
    arguments = ["/c", "echo", "ran"] if os.name == "nt" else []
    parent_path = str(elsewhere) + os.pathsep + os.environ.get("PATH", "")
    with mock.patch.dict(os.environ, {"PATH": parent_path}):
        ctx.check("a program found only on the parent's PATH is refused, never run",
                  refused(["yuki-parent-only", *arguments], env))
    here = os.getcwd()
    os.chdir(cwd)
    try:
        ctx.check("a program found only in the working directory is refused, never run",
                  refused(["yuki-cwd-only", *arguments], env, cwd=cwd))
    finally:
        os.chdir(here)
    # Linux: the unit's 2G cgroup OOM-killed clippy while cargo ran several compilers at once.
    roots = budget.load_roots()
    ctx.equal("the memory-capped Linux platform builds one crate at a time",
              roots["hosts"]["hjw"]["platforms"]["linux"].get("toolchain_env", {}).get("CARGO_BUILD_JOBS"), "1")
    # Mac: TMPDIR moved from /tmp into the controlled environment, and CORE-050's owners could not
    # bind data/operator.sock. sun_path holds 104 bytes on macOS and 108 on Linux, with the NUL.
    # A card that builds runs in the slot, so its working directory is yc-XXXXXXXX in the host's
    # controlled TMPDIR; this card does not build, so its own may lie elsewhere.
    if os.name != "nt":
        cfg = budget.host(roots)
        working = Path(cfg["env_root"]) / policy["controlled_env"]["TMPDIR"] / "yc-xxxxxxxx"
        socket_path = os.fsencode(str(working / LONGEST_DATA_FOLDER / "operator.sock"))
        ctx.check("the longest owner socket path a building card makes in the controlled TMPDIR fits sun_path",
                  len(socket_path) < (104 if sys.platform == "darwin" else 108))
        # A controlled TMPDIR that refuses writes must fail the card, not move it to /tmp.
        if os.geteuid() != 0:
            locked = base / "locked-tmp"
            locked.mkdir(mode=0o500)
            out = base / "worker-out"
            out.mkdir()
            subprocess.run([sys.executable, str(ctx.root / "tests/harness/worker.py"), "NO-SUCH-CARD", str(out)],
                           env=dict(os.environ, TMPDIR=str(locked)), capture_output=True, timeout=120)
            locked.chmod(0o700)
            failure = json.loads((out / "case-result.json").read_text(encoding="utf-8"))["failure"] or ""
            ctx.check("a card whose TMPDIR refuses writes fails instead of working elsewhere",
                      "Permission denied" in failure)
    # Astra B5: a run started on the host itself gets the platform's toolchain settings too.
    host = fixture_roots_host(base, "toolchain")
    data = json.loads((host / "roots.json").read_text(encoding="utf-8"))
    data["hosts"]["fixture"]["platforms"]["any"]["toolchain_env"] = {"CARGO_BUILD_JOBS": "1"}
    cfg = budget.host(data, "fixture")
    (cfg["controlled_root"] / "cargo-home/registry").mkdir(parents=True)
    suite = load(ctx.root, "ci/suite.py", "suite_gate_module")
    check = load(ctx.root, "ci/check.py", "check_gate_module")
    seen = {}
    work_fn, measure = lasting(counter([0, 10, 10, 0]))

    def suite_run(_):
        seen["suite"] = os.environ.get("CARGO_BUILD_JOBS")
        work_fn()
        return 0
    saved = dict(os.environ)
    try:
        os.environ.pop("CARGO_BUILD_JOBS", None)
        with mock.patch.object(budget, "host", return_value=cfg), \
                mock.patch.object(budget, "fetch_crates", lambda cwd, env: None), \
                mock.patch.object(budget, "observe_host", side_effect=lambda _: measure()), \
                mock.patch.object(budget.inventory, "default_probe", quiet_probe), \
                mock.patch.object(suite, "run", side_effect=suite_run):
            suite.guarded(host / "out", "fixture")
            os.environ.pop("YUKI_V4_LEASE", None)
            with check.build_slot("CORE-001"):
                seen["check"] = os.environ.get("CARGO_BUILD_JOBS")
    finally:
        os.environ.clear()
        os.environ.update(saved)
    ctx.equal("suite --k16 and a card that takes the slot both build with the platform's settings",
              seen, {"suite": "1", "check": "1"})
    # A direct suite run names its stage as the remote runner does, refuses an output its cleanup
    # would empty, and fails when it leaves no suite.json to bind its record to.
    direct = fixture_roots_host(base, "direct")
    data = json.loads((direct / "roots.json").read_text(encoding="utf-8"))
    data["hosts"]["fixture"]["platforms"] = {"linux": data["hosts"]["fixture"]["platforms"]["any"]}
    cfg = budget.host(data, "fixture")
    (cfg["controlled_root"] / "cargo-home/registry").mkdir(parents=True)

    def guarded(out, writes):
        work_fn, measure = lasting(counter([0, 10, 10, 0]))

        def fake_run(target):
            target.mkdir(parents=True, exist_ok=True)
            if writes:
                (target / "suite.json").write_text("{}", encoding="utf-8")
            work_fn()
            return 0
        saved = dict(os.environ)
        try:
            with mock.patch.object(budget, "host", return_value=cfg), \
                    mock.patch.object(budget, "fetch_crates", lambda cwd, env: None), \
                    mock.patch.object(budget, "observe_host", side_effect=lambda _: measure()), \
                    mock.patch.object(budget.inventory, "default_probe", quiet_probe), \
                    mock.patch.object(suite, "run", side_effect=fake_run):
                return suite.guarded(out, "fixture")
        finally:
            os.environ.clear()
            os.environ.update(saved)
    code = guarded(direct / "named", True)
    stage = json.loads((direct / "named-k16-stage.json").read_text(encoding="utf-8"))
    ctx.check("a direct suite run on a Linux host passes and names its stage linux:suite",
              code == 0 and stage["stage"] == "linux:suite" and stage.get("suite_sha256"))
    inside = Path(cfg["env_root"]) / policy["controlled_env"]["TMPDIR"] / "attempt"
    ctx.check("a suite output in the controlled TMPDIR, which cleanup empties, is refused",
              guarded(inside, True) != 0 and not inside.exists())
    ctx.check("a suite that leaves no suite.json exits non-zero", guarded(direct / "silent", False) != 0)
    # The merge gate read suite.json alone, so a suite whose K16 stage failed could still merge.
    matrix = load(ctx.root, "ci/local_matrix.py", "local_matrix_module")
    registry = json.dumps({"cards": {"CORE-001": {"artifact": "a.json"}}}).encode()
    work, measure = lasting(counter([10, 10, 10, 0]))
    passing = dict(budget.stage("win-docker:suite", work, measure, policy, cleanup=lambda: None, interval=0),
                   exit_code=0)
    over = dict(budget.stage("win-docker:suite", lambda: None, counter([10, policy["hard_limit_bytes"] + 1, 10, 0]),
                             policy, cleanup=lambda: None, interval=0), exit_code=0)

    rules = {"policy": policy, "policy_sha256": "p" * 64, "roots_sha256": "r" * 64}

    def refusal(record, beside):
        suite = base / ("suite-" + os.urandom(4).hex())
        suite.mkdir()
        (suite / "suite.json").write_text(json.dumps({"verified": False, "registered": 0, "cards": {}, "failed": [],
                                                     "not_finished": [], "seconds": 0}), encoding="utf-8")
        if record is not None:
            record = dict(record, suite_sha256=hashlib.sha256((suite / "suite.json").read_bytes()).hexdigest(),
                          policy_sha256=rules["policy_sha256"], roots_sha256=rules["roots_sha256"])
            where = suite.parent / (suite.name + "-k16-stage.json") if beside else suite / "k16-stage.json"
            where.write_text(json.dumps(record), encoding="utf-8")
        try:
            matrix.verify_suite(suite, {}, registry, rules)
        except (ValueError, KeyError, OSError) as error:
            return str(error)
        return None
    ctx.check("the merge gate refuses a suite without a K16 stage record", "K16" in (refusal(None, True) or ""))
    ctx.check("the merge gate refuses a suite whose K16 stage went over H", "K16" in (refusal(over, True) or ""))
    ctx.check("the merge gate reads the win Docker K16 record beside or inside the suite",
              "K16" not in (refusal(passing, True) or "K16") and "K16" not in (refusal(passing, False) or "K16"))
    # A record that skips its first measurement, or counts negative bytes, proves nothing.
    reclaimed = budget.stage("reclaimed", *lasting(counter([policy["warning_bytes"] + 1, 10, 10, 10, 0])), policy,
                             reclaim=lambda: None, cleanup=lambda: None, interval=0)
    ctx.equal("a reclaimed stage's full record validates", budget.validate(reclaimed, policy), [])
    first = dict(reclaimed, observations=[o for o in reclaimed["observations"] if o["at"] != "pre_stage"])
    ctx.check("a record without its measurement before the reclaim does not validate",
              budget.validate(first, policy) != [])
    negative = dict(passing, observations=[dict(o, bytes=-1) for o in passing["observations"]], pre_stage=-1,
                    post_stage=-1, post_cleanup=-1, peak_observed=-1)
    ctx.check("a record of negative bytes does not validate", budget.validate(negative, policy) != [])
    # The lookup reads neither relative PATH entries, which CreateProcess resolves against this
    # process's directory, nor a command line it would have to split.
    relative = base / "relative"
    (relative / "bin").mkdir(parents=True)
    (relative / "bin" / "yuki-relative.EXE").write_bytes(b"")
    here = os.getcwd()
    os.chdir(relative)
    try:
        try:
            budget.on_path(["yuki-relative"], {"PATH": "bin"})
            ignored = False
        except FileNotFoundError:
            ignored = True
    finally:
        os.chdir(here)
    ctx.check("a relative PATH entry is never searched", ignored)
    if os.name == "nt":  # \\folder: absolute to ntpath, yet on whatever drive is current
        drive_relative = str(relative / "bin")[len(os.path.splitdrive(str(relative))[0]):]
        os.chdir(relative)
        try:
            try:
                budget.on_path(["yuki-relative"], {"PATH": drive_relative, "PATHEXT": ".EXE"})
                ignored = False
            except FileNotFoundError:
                ignored = True
        finally:
            os.chdir(here)
        ctx.check("a PATH entry without its drive is never searched", ignored)
    ctx.equal("an absolute PATH entry gives the program's absolute path",
              budget.on_path(["yuki-relative"], {"PATH": str(relative / "bin"), "PATHEXT": ".EXE"}),
              [str(relative / "bin" / "yuki-relative.EXE")])
    try:
        budget.on_path("yuki-relative", {"PATH": str(relative / "bin")})
        split = False
    except (TypeError, ValueError):
        split = True
    ctx.check("a command line given as one string is refused", split)


def run(ctx):
    sys.path.insert(0, str(ctx.root / "ci/v4"))
    budget = load(ctx.root, "ci/v4/budget.py", "budget")
    inventory = load(ctx.root, "ci/v4/inventory.py", "inventory")
    clean = load(ctx.root, "ci/v4/clean.py", "clean")
    policy, protected = policy_tests(ctx, ctx.root, budget)
    merge_gate_tests(ctx, budget, policy, resolved(ctx.working / "merge-gate"))
    inactive_tests(ctx, budget, policy, resolved(ctx.working / "inactive"))
    environment_tests(ctx, ctx.root)
    env_root_tests(ctx, budget, policy, resolved(ctx.working / "env-roots"))
    roots_source_tests(ctx, budget, inventory)
    base = resolved(ctx.working / "fixture")  # every root under it is reached without links
    guards = guard_tests(ctx, budget, policy, base)
    guards.update(review_tests(ctx, ctx.root, budget, policy, base))
    transitions = lease_tests(ctx, ctx.root, budget, policy, base)
    slot_binding_tests(ctx, budget, policy, base)
    cleanup = cleanup_tests(ctx, ctx.root, inventory, clean, base)
    decision_tests(ctx, inventory, clean, base / "decisions")
    freed_tests(ctx, inventory, clean, base / "freed")
    archive_tests(ctx, inventory, clean, base / "archives")
    standing_tests(ctx, inventory, clean, base / "standing")
    quarantine_tests(ctx, inventory, clean, base / "quarantine")
    worktree_archive_tests(ctx, inventory, clean, base / "worktree-archives")
    second_review_cleanup_tests(ctx, ctx.root, budget, inventory, clean, base / "second-review")
    third_review_cleanup_tests(ctx, ctx.root, budget, inventory, clean, base / "third-review")
    # Fixtures live under TMPDIR, which on the Mac is in the home directory: evidence names it as {home}.
    policy, protected, transitions, cleanup, guards = (portable_tree(budget, v) for v in
                                                       (policy, protected, transitions, cleanup, guards))
    ctx.write("budget-policy.json", policy)
    ctx.write("protected-paths.json", protected)
    ctx.write("three-repo-slot-transitions.json", transitions)
    ctx.write("cleanup-before-after.json", cleanup)
    private_path_tests(ctx, budget, [policy, protected, transitions, cleanup, guards])
    return {"guards": guards, "policy_sha256": hashlib.sha256(
        json.dumps(policy, sort_keys=True).encode()).hexdigest()}
