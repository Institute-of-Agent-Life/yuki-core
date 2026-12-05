"""Phase 0 inventory: planted hazards stay protected, a dry run deletes nothing,
historical counts come from unique card IDs, and the three-repo pins are locked."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def load(root):
    spec = importlib.util.spec_from_file_location("inventory", root / "ci/v4/inventory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


def snapshot(root):
    """Every byte under root, so a dry run that deletes or rewrites anything is caught."""
    entries = {}
    for directory, names, files in os.walk(root):
        for name in names + files:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() or os.path.isjunction(path):
                entries[relative] = "link:" + os.readlink(path)
            elif path.is_file():
                entries[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return entries


def broken_link(path):
    try:
        os.symlink(path.parent / "missing-target", path, target_is_directory=True)
    except OSError:
        # Windows without symlink privilege: a junction to a missing directory is
        # the same hazard (a link whose target is gone).
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(path.parent / "missing-target")],
                       check=True, capture_output=True)


def build_fixture(base):
    repo = base / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text(".cache/\ntarget/\nartifacts/\ndocs/evidence/\n*.tmp\n", encoding="utf-8")
    (repo / "src.txt").write_text("source\n", encoding="utf-8")
    (repo / "docs/evidence").mkdir(parents=True)
    (repo / "docs/readme.md").write_text("tracked doc\n", encoding="utf-8")
    # Ignored evidence under a tracked directory must not hide inside the source unit.
    (repo / "docs/evidence/screen.mp4").write_bytes(b"\6" * 32768)
    (repo / "artifacts/CORE-900/run").mkdir(parents=True)
    tracked_receipt = repo / "artifacts/CORE-900/run/tracked.json"
    tracked_receipt.write_text('{"tracked": true}\n', encoding="utf-8")
    (repo / "artifacts/CORE-900/run/bulk.tmp").write_bytes(b"\7" * 8192)
    git(repo, "add", ".gitignore", "src.txt", "docs/readme.md")
    git(repo, "add", "-f", tracked_receipt.relative_to(repo).as_posix())
    git(repo, "commit", "-q", "-m", "base")

    worktrees = repo / ".cache/worktrees"
    worktrees.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "clean-merged"), "main")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "dirty"), "main")
    (worktrees / "dirty/src.txt").write_text("edited\n", encoding="utf-8")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "untracked"), "main")
    (worktrees / "untracked/new.txt").write_text("only copy\n", encoding="utf-8")
    git(repo, "worktree", "add", "-q", "-b", "topic", str(worktrees / "unmerged"), "main")
    (worktrees / "unmerged/src.txt").write_text("topic\n", encoding="utf-8")
    git(worktrees / "unmerged", "commit", "-q", "-am", "unmerged work")

    (repo / "target/debug").mkdir(parents=True)
    held = repo / "target/debug/held.rlib"
    held.write_bytes(b"\0" * 8192)
    (repo / ".cache/old-build/debug").mkdir(parents=True)
    (repo / ".cache/old-build/debug/stale.o").write_bytes(b"\1" * 4096)
    (repo / ".cache/old-build/.rustc_info.json").write_text("{}", encoding="utf-8")
    broken_link(repo / ".cache/dangling")

    receipt = repo / "artifacts/CORE-901/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"verified": true}\n', encoding="utf-8")
    (repo / "artifacts/CORE-901/run/bulk.zip").write_bytes(b"\2" * 16384)
    (repo / "artifacts/CORE-902").mkdir()
    (repo / "artifacts/CORE-902/note.txt").write_text("receipt was lost\n", encoding="utf-8")
    (repo / "artifacts/CORE-903").mkdir()
    (repo / "artifacts/CORE-903/bulk.bin").write_bytes(b"\3" * 16384)
    (repo / "notes-only-here.txt").write_text("untracked original\n", encoding="utf-8")
    # git lists an ignored file inside an untracked directory a second time.
    (repo / "drafts").mkdir()
    (repo / "drafts/plan.md").write_text("draft\n", encoding="utf-8")
    (repo / "drafts/scratch.tmp").write_bytes(b"\x08" * 4096)

    sha = hashlib.sha256(receipt.read_bytes()).hexdigest()
    progress = (
        f"回條 `artifacts/CORE-901/run/receipt.json` SHA-256 `{sha}`。\n"
        f"回條 [lost](../artifacts/CORE-902/run/gone.json) SHA-256 `{'0' * 64}`。\n"
        f"整批已刪：`artifacts/CORE-904/gone/receipt.json`，SHA-256 `{'1' * 64}`。\n"
        # A hash in the next sentence belongs to something else, not to this path.
        f"實測在 `artifacts/CORE-903/bulk.bin`。原 wire SHA-256 為 `{'f' * 64}`。\n"
    )
    other = base / "loose-root"
    (other / "mystery").mkdir(parents=True)
    (other / "mystery/blob").write_bytes(b"\4" * 1024)
    protected = base / "bocchi-data"
    protected.mkdir()
    (protected / "qq-login.db").write_bytes(b"\5" * 2048)
    roots = [{"path": str(repo), "kind": "git-repo", "integration_refs": ["refs/heads/main"],
              "receipts": None},
             {"path": str(other), "kind": "plain"},
             {"path": str(protected), "kind": "protected"}]
    return repo, held, tracked_receipt, progress, roots



def logical_size(root):
    total = 0
    for directory, names, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink():
                total += path.lstat().st_size
    return total


def by_path(units):
    return {Path(unit["path"]).resolve(): unit for unit in units}


def fixture(ctx, inventory, base):
    repo, held, tracked_receipt, progress, roots = build_fixture(base)
    roots[0]["receipts"] = inventory.receipt_refs(progress)
    holder = subprocess.Popen([sys.executable, "-c",
                               "import sys,time\nf=open(sys.argv[1],'rb')\nprint('open',flush=True)\ntime.sleep(120)",
                               str(held)], stdout=subprocess.PIPE, text=True)
    try:
        ctx.equal("fixture holder opened the target file", holder.stdout.readline().strip(), "open")
        before = snapshot(base)
        units = inventory.scan(roots)
        plan = inventory.plan(units)
        after = snapshot(base)
    finally:
        holder.kill()
        holder.wait()
    found = by_path(units)
    wt = repo / ".cache/worktrees"

    def unit(path):
        resolved = Path(path).resolve()
        ctx.check("inventory has a unit for " + Path(path).name, resolved in found)
        return found[resolved]

    ctx.equal("clean merged worktree is reclaimable", unit(wt / "clean-merged")["classification"], "reclaimable")
    ctx.equal("dirty worktree is kept", unit(wt / "dirty")["classification"], "keep")
    ctx.check("dirty worktree names the edit", "dirty" in unit(wt / "dirty")["reasons"])
    ctx.equal("worktree with untracked file is kept", unit(wt / "untracked")["classification"], "keep")
    ctx.equal("unmerged worktree is kept", unit(wt / "unmerged")["classification"], "keep")
    ctx.check("unmerged worktree names the branch state", "unmerged" in unit(wt / "unmerged")["reasons"])
    ctx.equal("target with an open file is kept", unit(repo / "target")["classification"], "keep")
    ctx.check("open file is reported", any(str(held.resolve()) in h or held.name in h
                                           for h in unit(repo / "target")["open_handles"]))
    ctx.equal("idle build cache is reclaimable", unit(repo / ".cache/old-build")["classification"], "reclaimable")
    ctx.equal("dangling link needs review", unit(repo / ".cache/dangling")["classification"], "needs_review")
    ctx.check("dangling link is named broken", "broken_link" in unit(repo / ".cache/dangling")["reasons"])
    receipted = unit(repo / "artifacts/CORE-901")
    ctx.equal("receipt-bearing artifacts reclaim around the receipt", receipted["classification"], "reclaimable")
    ctx.check("verified receipt is preserved",
              any(r["path"].endswith("CORE-901/run/receipt.json") and r["state"] == "verified"
                  for r in receipted["preserve"]))
    lost = unit(repo / "artifacts/CORE-902")
    ctx.equal("artifacts with a missing receipt need review", lost["classification"], "needs_review")
    ctx.check("missing receipt is reported", "missing_receipt" in lost["reasons"])
    ctx.equal("artifacts followed by an unrelated hash stay reclaimable",
              unit(repo / "artifacts/CORE-903")["classification"], "reclaimable")
    ctx.check("receipt with a missing directory is a plan blocker",
              any(b["path"].endswith(os.path.join("CORE-904", "gone", "receipt.json")) for b in plan["blockers"]))
    evidence = unit(repo / "docs/evidence")
    ctx.equal("ignored evidence under a tracked directory needs review", evidence["classification"], "needs_review")
    ctx.equal("ignored evidence is measured", evidence["logical_bytes"], 32768)
    ctx.equal("untracked original is kept", unit(repo / "notes-only-here.txt")["classification"], "keep")
    ctx.equal("untracked directory is kept whole", unit(repo / "drafts")["classification"], "keep")
    ctx.equal("unknown path needs review", unit(base / "loose-root/mystery")["classification"], "needs_review")
    ctx.equal("protected volume is kept", unit(base / "bocchi-data")["classification"], "keep")
    ctx.equal("tracked source is kept", (unit(repo)["kind"], unit(repo)["classification"]), ("source", "keep"))
    inside = [u for u in units if Path(u["path"]).resolve() == repo.resolve()
              or repo.resolve() in Path(u["path"]).resolve().parents]
    ctx.equal("every byte in the repository is counted exactly once",
              sum(u["logical_bytes"] for u in inside), logical_size(repo))
    ctx.check("dry run deleted nothing", before == after)
    ctx.equal("plan is a dry run", plan["dry_run"], True)
    ctx.equal("plan deleted zero bytes", plan["deleted_bytes"], 0)
    reclaim = {Path(a["path"]).resolve() for a in plan["actions"] if a["action"] not in ("keep", "review")}
    ctx.check("plan never reclaims a kept or unreviewed path",
              not reclaim & {Path(u["path"]).resolve() for u in units if u["classification"] != "reclaimable"})
    receipt = tracked_receipt.resolve()
    ctx.check("no deletion covers the tracked receipt",
              not any(path == receipt or path in receipt.parents for path in reclaim))
    return {"units": len(units), "classifications": {Path(u["path"]).name: u["classification"] for u in units},
            "dry_run_unchanged_entries": len(after)}


def historical_fixture(ctx, inventory):
    registry = [{"id": f"EXT-{n:03d}", "historically_completed": True} for n in
                (1, 2, 3, 5, 6, 7, 8, 9, 10, 19, 25, 26, 28, 29, 36, 43)]
    registry += [{"id": "EXT-004", "historically_completed": False}]
    progress = ("**EXT-028 整卡驗收通過。** 擴展整卡 17／68。\n"
                "**EXT-026 整卡驗收通過。** 擴展整卡 16／68。\n"
                "**EXT-028 整卡驗收通過。** 擴展整卡 15／68。\n")
    result = inventory.historical(registry, {"EXT": progress})["EXT"]
    ctx.equal("duplicate increment does not raise the unique count", result["unique_count"], 16)
    ctx.equal("summary claim is kept separately", result["summary_claim"], 17)
    ctx.equal("duplicate increment is named", result["duplicate_increments"], ["EXT-028"])
    ctx.check("no card is invented to fill the gap", "EXT-004" not in result["unique_cards"])


def real_sources(ctx, inventory, root):
    audit = root / "docs/taskbook/v4.1/audit"
    manifest = inventory.manifest_check(audit / "source")
    ctx.equal("original source bundle has 35 files", manifest["file_count"], 35)
    ctx.check("all 35 original hashes recompute", manifest["mismatched"] == [] and manifest["missing"] == [])
    registry = json.loads((audit / "card-registry.json").read_text(encoding="utf-8"))
    texts = {"CORE": (audit / "source/yuki-core-current/implementation-progress.md").read_text(encoding="utf-8"),
             "EXT": (audit / "source/yuki-extensions-current/implementation-progress.md").read_text(encoding="utf-8")}
    history = inventory.historical(registry, texts)
    ctx.equal("historical core unique cards", history["CORE"]["unique_count"], 51)
    ctx.equal("historical extension unique cards", history["EXT"]["unique_count"], 16)
    ctx.equal("extension summary claim recorded separately", history["EXT"]["summary_claim"], 17)
    lock = json.loads((root / "baseline/v4/source-lock.json").read_text(encoding="utf-8"))
    pins = json.loads((audit / "desktop-integration-lock.json").read_text(encoding="utf-8"))
    problems = inventory.check_lock(lock, pins)
    ctx.equal("source lock agrees with the taskbook pins", problems, [])
    return manifest, history, lock


def run(ctx):
    inventory = load(ctx.root)
    fixture_result = fixture(ctx, inventory, ctx.working / "fixture")
    historical_fixture(ctx, inventory)
    manifest, history, lock = real_sources(ctx, inventory, ctx.root)
    host = inventory.host_name()
    started = time.monotonic()
    units = inventory.scan(inventory.host_roots(host))
    plan = inventory.plan(units)
    ctx.check("host inventory classified every unit",
              all(u["classification"] in {"reclaimable", "keep", "needs_review"} for u in units))
    ctx.check("protected roots are never reclaimable",
              not any(u["kind"] == "protected" and u["classification"] == "reclaimable" for u in units))
    ctx.equal("host plan is a dry run", (plan["dry_run"], plan["deleted_bytes"]), (True, 0))
    ctx.write("fixture-results.json", fixture_result)
    ctx.write("manifest-check.json", manifest)
    ctx.write("historical-card-ledger.json", history)
    ctx.write("source-lock.json", lock)
    ctx.write("cleanup-plan.json", plan)
    public = inventory.summary(units, plan)
    text = json.dumps(public, ensure_ascii=False)
    ctx.check("publishable summary names no home or workspace path",
              str(Path.home()) not in text and str(ctx.root.parent) not in text)
    ctx.equal("summary totals match the plan", public["totals"], plan["totals"])
    ctx.write("inventory-summary.json", public)
    return {"host": host, "scan_seconds": round(time.monotonic() - started, 3),
            "totals": inventory.totals(units), "units": units}
