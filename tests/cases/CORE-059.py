"""Phase 0 inventory: planted hazards stay protected, a dry run deletes nothing,
historical counts come from unique card IDs, and the three-repo pins are locked."""

import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def load(root, relative="ci/v4/inventory.py", name="inventory"):
    spec = importlib.util.spec_from_file_location(name, root / relative)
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


def dir_link(path, target):
    try:
        os.symlink(target, path, target_is_directory=True)
    except OSError:
        # Windows without symlink privilege: a junction is the same hazard.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)], check=True, capture_output=True)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build_fixture(base):
    repo = base / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text(".cache/\n.ci-transfer/\ntarget/\nartifacts/\ndocs/evidence/\n*.tmp\n",
                                     encoding="utf-8")
    (repo / "src.txt").write_text("source\n", encoding="utf-8")
    (repo / "docs/evidence").mkdir(parents=True)
    (repo / "docs/readme.md").write_text("tracked doc\n", encoding="utf-8")
    # Ignored evidence under a tracked directory must not hide inside the source unit.
    (repo / "docs/evidence/screen.mp4").write_bytes(b"\6" * 32768)
    (repo / "artifacts/CORE-900/run").mkdir(parents=True)
    tracked_receipt = repo / "artifacts/CORE-900/run/tracked.json"
    tracked_receipt.write_text('{"tracked": true}\n', encoding="utf-8")
    (repo / "artifacts/CORE-900/run/bulk.tmp").write_bytes(b"\7" * 8192)
    (repo / "artifacts/CORE-908").mkdir(parents=True)
    (repo / "artifacts/CORE-908/gone.json").write_text('{"tracked": "then lost"}\n', encoding="utf-8")
    # A tracked file named like a status code: once renamed in the worktree, a parser that
    # skips rename sources only for an index-side R reads this name as an ignored entry.
    (repo / "!! renamed-away.txt").write_text("rename me\n", encoding="utf-8")
    git(repo, "add", ".gitignore", "src.txt", "docs/readme.md", "!! renamed-away.txt")
    git(repo, "add", "-f", "artifacts/CORE-900/run/tracked.json", "artifacts/CORE-908/gone.json")
    git(repo, "commit", "-q", "-m", "base")
    # Only origin/main counts as integrated; origin/feature is pushed but not merged.
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    (repo / "artifacts/CORE-908/gone.json").unlink()
    (repo / "!! renamed-away.txt").rename(repo / "renamed.txt")
    git(repo, "add", "-N", "renamed.txt")

    worktrees = repo / ".cache/worktrees"
    worktrees.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "clean-merged"), "main")
    # Clean and merged, but `git worktree remove` would also take an ignored note nobody can rebuild.
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "merged-with-note"), "main")
    (worktrees / "merged-with-note/.cache").mkdir()
    (worktrees / "merged-with-note/.cache/plan.txt").write_text("only copy\n", encoding="utf-8")
    (worktrees / "merged-with-note/target").mkdir()
    (worktrees / "merged-with-note/target/app.o").write_bytes(b"\x0f" * 64)
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "dirty"), "main")
    (worktrees / "dirty/src.txt").write_text("edited\n", encoding="utf-8")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "untracked"), "main")
    (worktrees / "untracked/new.txt").write_text("only copy\n", encoding="utf-8")
    git(repo, "worktree", "add", "-q", "-b", "topic", str(worktrees / "unmerged"), "main")
    (worktrees / "unmerged/src.txt").write_text("topic\n", encoding="utf-8")
    git(worktrees / "unmerged", "commit", "-q", "-am", "unmerged work")
    git(repo, "worktree", "add", "-q", "-b", "feature", str(worktrees / "pushed-feature"), "main")
    (worktrees / "pushed-feature/src.txt").write_text("feature\n", encoding="utf-8")
    git(worktrees / "pushed-feature", "commit", "-q", "-am", "pushed, not merged")
    git(repo, "update-ref", "refs/remotes/origin/feature", "feature")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "locked"), "main")
    git(repo, "worktree", "lock", "--reason", "fixture", str(worktrees / "locked"))
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "vanished"), "main")
    shutil.rmtree(worktrees / "vanished")
    # A clean worktree whose ignored .cache/ holds a dirty worktree: removing the outer one
    # would delete the inner one's only copy of its edit.
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "outer"), "main")
    git(repo, "worktree", "add", "-q", "--detach", str(worktrees / "outer/.cache/inner"), "main")
    (worktrees / "outer/.cache/inner/src.txt").write_text("inner edit\n", encoding="utf-8")
    # A link to a worktree is not a second worktree.
    dir_link(repo / ".cache/alias-to-clean", worktrees / "clean-merged")
    # A clean worktree holding an ignored receipt that a progress document names.
    transfer = repo / ".ci-transfer"
    transfer.mkdir()
    git(repo, "worktree", "add", "-q", "--detach", str(transfer / "wt-receipt"), "main")
    (transfer / "wt-receipt/artifacts").mkdir(exist_ok=True)
    (transfer / "wt-receipt/artifacts/out.json").write_text('{"wt": 1}\n', encoding="utf-8")
    (transfer / "run-1").mkdir()
    (transfer / "run-1/receipt.json").write_text('{"transfer": 1}\n', encoding="utf-8")
    (transfer / "run-1/input.zip").write_bytes(b"\x09" * 8192)
    # An untracked (not ignored) directory parked around a worktree: its other children
    # are untracked originals, whatever their names.
    git(repo, "worktree", "add", "-q", "--detach", str(repo / "parking/tree"), "main")
    (repo / "parking/dist").mkdir()
    (repo / "parking/dist/bundle.js").write_text("hand edited\n", encoding="utf-8")

    other = base / "other-repo"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    (other / "file.txt").write_text("other\n", encoding="utf-8")
    (other / ".gitignore").write_text("kept.json\n", encoding="utf-8")
    git(other, "add", "file.txt", ".gitignore")
    git(other, "commit", "-q", "-m", "other")
    git(other, "update-ref", "refs/remotes/origin/main", "main")
    # Another repository's worktree parked inside this repository's ignored cache.
    (repo / ".cache/parked").mkdir(parents=True)
    git(other, "worktree", "add", "-q", "--detach", str(repo / ".cache/parked/foreign"), "main")
    (repo / ".cache/parked/foreign/file.txt").write_text("foreign edit\n", encoding="utf-8")
    # A clean worktree of the other repository, parked here, holding a receipt this repository names.
    git(other, "worktree", "add", "-q", "--detach", str(repo / ".ci-transfer/foreign-clean"), "main")
    (repo / ".ci-transfer/foreign-clean/kept.json").write_text('{"foreign": 1}\n', encoding="utf-8")
    loose = base / "loose-root"
    (loose / "mystery").mkdir(parents=True)
    (loose / "mystery/blob").write_bytes(b"\4" * 1024)
    # An independent clone at origin/main whose other local branch was never pushed.
    git(loose, "clone", "-q", str(other), "clone")
    git(loose / "clone", "checkout", "-q", "-b", "side")
    (loose / "clone/file.txt").write_text("side\n", encoding="utf-8")
    git(loose / "clone", "commit", "-q", "-am", "unpushed")
    git(loose / "clone", "checkout", "-q", "main")
    # A clean, merged clone that another worktree still needs: its detached commit lives only here.
    git(loose, "clone", "-q", str(other), "clone-linked")
    git(loose / "clone-linked", "worktree", "add", "-q", "--detach", str(base / "linked-out"), "HEAD")
    (base / "linked-out/file.txt").write_text("linked work\n", encoding="utf-8")
    git(base / "linked-out", "commit", "-q", "-am", "only in the clone's object store")
    # A clean clone whose only local-only commit sits under a non-branch ref.
    git(loose, "clone", "-q", str(other), "clone-archived")
    git(loose / "clone-archived", "checkout", "-q", "--detach")
    (loose / "clone-archived/file.txt").write_text("archived\n", encoding="utf-8")
    git(loose / "clone-archived", "commit", "-q", "-am", "archived only")
    git(loose / "clone-archived", "update-ref", "refs/archive/v41/kept", "HEAD")
    git(loose / "clone-archived", "checkout", "-q", "main")
    # A merge conflict leaves three index stages for one path.
    git(other, "checkout", "-q", "-b", "left")
    (other / "file.txt").write_text("left\n", encoding="utf-8")
    git(other, "commit", "-q", "-am", "left")
    git(other, "checkout", "-q", "main")
    (other / "file.txt").write_text("right\n", encoding="utf-8")
    git(other, "commit", "-q", "-am", "right")
    subprocess.run(["git", "-c", "user.name=f", "-c", "user.email=f@example.invalid", "merge", "-q", "left"],
                   cwd=other, capture_output=True)

    (repo / "target/debug").mkdir(parents=True)
    held = repo / "target/debug/held.rlib"
    held.write_bytes(b"\0" * 8192)
    (repo / ".cache/old-build/debug").mkdir(parents=True)
    (repo / ".cache/old-build/debug/stale.o").write_bytes(b"\1" * 4096)
    (repo / ".cache/old-build/.rustc_info.json").write_text("{}", encoding="utf-8")
    # One file under two names is one set of bytes.
    os.link(repo / ".cache/old-build/debug/stale.o", repo / "target/debug/hard.o")
    dir_link(repo / ".cache/dangling", repo / ".cache/missing-target")
    # Loose cache files: two idle logs and one held open beside them.
    (repo / ".cache/a.log").write_bytes(b"a" * 100)
    (repo / ".cache/b.log").write_bytes(b"b" * 100)
    held_log = repo / ".cache/held.log"
    held_log.write_bytes(b"h" * 100)
    # A hand-written script in scratch space has no rebuild source.
    (repo / ".cache/agent-scratch").mkdir()
    (repo / ".cache/agent-scratch/tool.py").write_text("print('only copy')\n", encoding="utf-8")
    (repo / ".cache/agent-scratch/run.log").write_text("log\n", encoding="utf-8")
    # Scratch holding only a data file nobody can rebuild: only known build output is reclaimable.
    (repo / ".cache/decisions").mkdir()
    (repo / ".cache/decisions/decisions.tsv").write_text("when\twhat\n", encoding="utf-8")
    (repo / ".cache/decisions/run.log").write_text("log\n", encoding="utf-8")
    # Build output whose only other entry is a link to a directory that is gone.
    (repo / ".cache/linked-build").mkdir()
    (repo / ".cache/linked-build/CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n",
                                                          encoding="utf-8")
    dir_link(repo / ".cache/linked-build/mounted", base / "offline-volume")
    # Build output a byte at a time: an extensionless executable and AppleDouble sidecars.
    (repo / ".cache/bin-only").mkdir()
    (repo / ".cache/bin-only/yuki-core").write_bytes(b"\x7fELF" + b"\x00" * 60)
    (repo / ".cache/bin-only/._yuki-core").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 60)
    (repo / ".cache/bin-only/._notes.rs").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 60)
    (repo / ".cache/bin-only/run.log").write_text("log\n", encoding="utf-8")
    # An extensionless file that is not an executable is not build output.
    (repo / ".cache/bare-text").mkdir()
    (repo / ".cache/bare-text/TODO").write_text("only copy\n", encoding="utf-8")
    # Tagged build output that also holds a private repository.
    (repo / ".cache/pkg/private/.git").mkdir(parents=True)
    (repo / ".cache/pkg/CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8")
    (repo / ".cache/pkg/private/.git/HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
    (repo / ".cache/pkg/private/only.tsv").write_text("only\n", encoding="utf-8")
    # A lone archive nobody recorded a second copy of.
    (repo / ".cache/only-backup").mkdir()
    (repo / ".cache/only-backup/only-backup.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    # A hand-written file that shares an inode with a build file, listed in both orders.
    for order, names in (("ab", ("a-build.o", "b-only.tsv")), ("ba", ("b-build.o", "a-only.tsv"))):
        (repo / f".cache/linked-scratch-{order}").mkdir()
        build = [n for n in names if n.endswith(".o")][0]
        (repo / f".cache/linked-scratch-{order}" / build).write_bytes(b"\x10" * 32)
        os.link(repo / f".cache/linked-scratch-{order}" / build,
                repo / f".cache/linked-scratch-{order}" / [n for n in names if n != build][0])
    # A tracked directory registered as its own protected root.
    (repo / "vault").mkdir()
    (repo / "vault/r.txt").write_text("12345678", encoding="utf-8")
    git(repo, "add", "vault/r.txt")
    git(repo, "commit", "-q", "-m", "vault")
    # Two names for one file inside one unit.
    (repo / ".cache/twin-build/.rustc_info.json").parent.mkdir(parents=True)
    (repo / ".cache/twin-build/.rustc_info.json").write_text("{}", encoding="utf-8")
    (repo / ".cache/twin-build/a.o").write_bytes(b"\x0b" * 4096)
    os.link(repo / ".cache/twin-build/a.o", repo / ".cache/twin-build/b.o")
    # An untracked file that only looks like an AppleDouble sidecar.
    (repo / "._only-original").write_text("not an AppleDouble header\n", encoding="utf-8")
    # A receipt whose path contains a space.
    (repo / "artifacts/run one").mkdir(parents=True)
    (repo / "artifacts/run one/receipt.json").write_text('{"space": 1}\n', encoding="utf-8")
    (repo / "artifacts/CORE-909").mkdir()
    (repo / "artifacts/CORE-909/r.json").write_text('{"two": 1}\n', encoding="utf-8")
    (repo / "artifacts/run").mkdir()
    (repo / "artifacts/run/other.bin").write_bytes(b"\x0c" * 256)

    receipt = repo / "artifacts/CORE-901/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"verified": true}\n', encoding="utf-8")
    (repo / "artifacts/CORE-901/run/bulk.zip").write_bytes(b"\2" * 16384)
    (repo / "artifacts/CORE-902").mkdir()
    (repo / "artifacts/CORE-902/note.txt").write_text("receipt was lost\n", encoding="utf-8")
    (repo / "artifacts/CORE-903").mkdir()
    (repo / "artifacts/CORE-903/bulk.bin").write_bytes(b"\3" * 16384)
    (repo / "artifacts/CORE-905/run").mkdir(parents=True)
    (repo / "artifacts/CORE-905/run/data.bin").write_bytes(b"\x0a" * 512)
    (repo / "artifacts/CORE-906").mkdir()
    (repo / "artifacts/CORE-906/r.json").write_text('{"conflict": 1}\n', encoding="utf-8")
    (repo / "artifacts/CORE-907").mkdir()
    (repo / "artifacts/CORE-907/r.json").write_text('{"unstated": 1}\n', encoding="utf-8")
    (repo / "notes-only-here.txt").write_text("untracked original\n", encoding="utf-8")
    # git lists an ignored file inside an untracked directory a second time.
    (repo / "drafts").mkdir()
    (repo / "drafts/plan.md").write_text("draft\n", encoding="utf-8")
    (repo / "drafts/scratch.tmp").write_bytes(b"\x08" * 4096)

    progress = (
        f"回條 `artifacts/CORE-901/run/receipt.json` SHA-256 `{sha(receipt)}`。\n"
        f"回條 [lost](../artifacts/CORE-902/run/gone.json) SHA-256 `{'0' * 64}`。\n"
        f"整批已刪：`artifacts/CORE-904/gone/receipt.json`，SHA-256 `{'1' * 64}`。\n"
        # A hash in the next sentence belongs to something else, not to this path.
        f"實測在 `artifacts/CORE-903/bulk.bin`。原 wire SHA-256 為 `{'f' * 64}`。\n"
        f"目錄回條 `artifacts/CORE-905/run/` SHA-256 `{'2' * 64}`。\n"
        f"第一次 `artifacts/CORE-906/r.json` SHA-256 `{sha(repo / 'artifacts/CORE-906/r.json')}`。\n"
        f"第二次 `artifacts/CORE-906/r.json` SHA-256 `{'3' * 64}`。\n"
        "未附摘要 `artifacts/CORE-907/r.json`。\n"
        f"追蹤回條 `artifacts/CORE-908/gone.json` SHA-256 "
        f"`{hashlib.sha256(b'{\"tracked\": \"then lost\"}\n').hexdigest()}`。\n"
        f"追蹤回條 `artifacts/CORE-900/run/tracked.json` SHA-256 `{sha(tracked_receipt)}` `{'7' * 64}`。\n"
        f"轉運回條 `.ci-transfer/run-1/receipt.json` SHA-256 `{sha(transfer / 'run-1/receipt.json')}`。\n"
        f"worktree 回條 `.ci-transfer/wt-receipt/artifacts/out.json` SHA-256 "
        f"`{sha(transfer / 'wt-receipt/artifacts/out.json')}`。\n"
        f"空格回條 `artifacts/run one/receipt.json` SHA-256 `{sha(repo / 'artifacts/run one/receipt.json')}`。\n"
        f"兩個摘要 `artifacts/CORE-909/r.json` SHA-256 `{'5' * 64}` `{'6' * 64}`。\n"
        f"別倉 worktree 回條 `.ci-transfer/foreign-clean/kept.json` SHA-256 "
        f"`{sha(repo / '.ci-transfer/foreign-clean/kept.json')}`。\n"
    )
    protected = base / "bocchi-data"
    protected.mkdir()
    (protected / "qq-login.db").write_bytes(b"\5" * 2048)
    # A repository worktree registered inside a protected root.
    git(repo, "worktree", "add", "-q", "--detach", str(protected / "parked-wt"), "main")
    broken = base / "broken-repo"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: " + str(base / "no-such-gitdir") + "\n", encoding="utf-8")
    (broken / "work.txt").write_text("unknown state\n", encoding="utf-8")
    (repo / "artifacts/attempt/candidate").mkdir(parents=True)
    (repo / "artifacts/attempt/bulk.bin").write_bytes(b"\x0d" * 1024)
    (repo / "artifacts/attempt/candidate/signed.pkg").write_bytes(b"\x0e" * 512)
    roots = [{"path": str(repo), "kind": "git-repo", "receipts": None},
             {"path": str(repo / "artifacts/attempt/candidate"), "kind": "protected"},
             {"path": str(repo / "vault"), "kind": "protected"},
             {"path": str(other), "kind": "git-repo"},
             {"path": str(loose), "kind": "plain"},
             {"path": str(protected), "kind": "protected"},
             {"path": str(broken), "kind": "git-repo"}]
    return repo, [held, held_log], tracked_receipt, progress, roots


def logical_size(root, skip=()):
    """Bytes under root, one count per inode, not entering skip."""
    total, seen = 0, set()
    for directory, names, files in os.walk(root):
        names[:] = [n for n in names if (Path(directory) / n).resolve() not in skip]
        for name in files:
            path = Path(directory) / name
            info = path.lstat()
            if not path.is_symlink() and (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                total += info.st_size
    return total


def targets(action):
    """Paths an action would touch: its exact members when it names them."""
    members = action.get("members")
    if members:
        return [norm(Path(action["path"]).parent / m) for m in members]
    return [norm(action["path"])]


def norm(path):
    """Parents resolved, last component kept: a link is its own path, not its target's."""
    path = Path(path)
    return path.parent.resolve() / path.name


def by_path(units):
    return {norm(unit["path"]): unit for unit in units}


def fixture(ctx, inventory, base):
    repo, held, tracked_receipt, progress, roots = build_fixture(base)
    roots[0]["receipts"] = inventory.receipt_refs(progress)
    holder = subprocess.Popen([sys.executable, "-c",
                               "import sys,time\nfs=[open(a,'rb') for a in sys.argv[1:]]\nprint('open',flush=True)\n"
                               "time.sleep(300)", *map(str, held)], stdout=subprocess.PIPE, text=True)
    try:
        ctx.equal("fixture holder opened the files", holder.stdout.readline().strip(), "open")
        before = snapshot(base)
        # The fixture checks what the scanning user's processes hold; other users' processes are
        # accepted as uninspectable here, as an operator would for this test tree.
        units = inventory.scan(roots, probe=lambda paths: dict(inventory.default_probe(paths), complete=True, gaps=[]))
        plan = inventory.plan(units)
        after = snapshot(base)
    finally:
        holder.kill()
        holder.wait()
    found = by_path(units)
    wt = repo / ".cache/worktrees"

    def unit(path):
        resolved = norm(path)
        ctx.check("inventory has a unit for " + Path(path).name, resolved in found)
        return found.get(resolved, {"classification": None, "reasons": [], "kind": None, "preserve": [],
                                    "open_handles": [], "logical_bytes": None})

    def reasons(path):
        return unit(path)["reasons"]

    actions = {}
    for action in plan["actions"]:
        for target in targets(action):
            actions.setdefault(target, []).append(action["action"])

    ctx.equal("clean merged worktree is reclaimable", unit(wt / "clean-merged")["classification"], "reclaimable")
    ctx.check("a merged worktree holding an ignored hand-written file needs review",
              unit(wt / "merged-with-note")["classification"] == "needs_review"
              and "ignored_unrecognized_files" in reasons(wt / "merged-with-note"))
    ctx.equal("dirty worktree is kept", unit(wt / "dirty")["classification"], "keep")
    ctx.check("dirty worktree names the edit", "dirty" in reasons(wt / "dirty"))
    ctx.equal("worktree with untracked file is kept", unit(wt / "untracked")["classification"], "keep")
    ctx.equal("unmerged worktree is kept", unit(wt / "unmerged")["classification"], "keep")
    ctx.check("unmerged worktree names the branch state", "unmerged" in reasons(wt / "unmerged"))
    ctx.equal("worktree on a pushed but unmerged branch is kept",
              unit(wt / "pushed-feature")["classification"], "keep")
    ctx.check("locked worktree is kept as locked", "locked" in reasons(wt / "locked")
              and unit(wt / "locked")["classification"] == "keep")
    ctx.equal("worktree whose directory vanished needs review",
              unit(wt / "vanished")["classification"], "needs_review")
    ctx.equal("worktree holding another worktree is kept", unit(wt / "outer")["classification"], "keep")
    ctx.equal("nested dirty worktree is kept", unit(wt / "outer/.cache/inner")["classification"], "keep")
    foreign = unit(repo / ".cache/parked/foreign")
    ctx.equal("another repository's parked worktree is kept",
              (foreign["kind"], foreign["classification"]), ("worktree", "keep"))
    ctx.equal("worktree inside a protected root is kept",
              unit(base / "bocchi-data/parked-wt")["classification"], "keep")
    ctx.equal("link to a worktree is a link, not a worktree",
              (unit(repo / ".cache/alias-to-clean")["kind"], unit(repo / ".cache/alias-to-clean")["classification"]),
              ("link", "needs_review"))
    ctx.check("no path receives two actions", all(len(v) == 1 for v in actions.values()))
    ctx.equal("clone with an unpushed local branch is kept",
              unit(base / "loose-root/clone")["classification"], "keep")
    ctx.check("clone names the unpushed branch", "unpushed" in reasons(base / "loose-root/clone"))

    ctx.equal("target with an open file is kept", unit(repo / "target")["classification"], "keep")
    ctx.check("open file is reported", any(held[0].name in h for h in unit(repo / "target")["open_handles"]))
    held_log = norm(held[1])
    ctx.check("open loose cache file is in no reclaim action",
              not any(a not in ("keep", "review") for a in actions.get(held_log, [])))
    ctx.check("idle loose cache files are reclaimed by name",
              actions.get(norm(repo / ".cache/a.log")) == ["delete"]
              and actions.get(norm(repo / ".cache/b.log")) == ["delete"])
    ctx.equal("idle build cache is reclaimable", unit(repo / ".cache/old-build")["classification"], "reclaimable")
    ctx.equal("hand-written script in scratch space needs review",
              unit(repo / ".cache/agent-scratch")["classification"], "needs_review")
    ctx.equal("untracked sibling of a parked worktree is kept whatever its name",
              unit(repo / "parking/dist")["classification"], "keep")
    ctx.equal("dangling link needs review", unit(repo / ".cache/dangling")["classification"], "needs_review")
    ctx.check("dangling link is named broken", "broken_link" in reasons(repo / ".cache/dangling"))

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
    ctx.equal("directory receipt with an unverifiable digest needs review",
              unit(repo / "artifacts/CORE-905")["classification"], "needs_review")
    ctx.check("receipt stated with two digests is a conflict",
              "receipt_conflict" in reasons(repo / "artifacts/CORE-906"))
    ctx.check("receipt without a stated digest is not called verified",
              [r["state"] for r in unit(repo / "artifacts/CORE-907")["preserve"]] == ["present"])
    ctx.check("a tracked receipt stated with two digests is a conflict even when one matches",
              any(r["path"] == "artifacts/CORE-900/run/tracked.json" and r["state"] == "tracked_conflict"
                  for r in unit(repo)["preserve"]))
    ctx.check("missing tracked receipt is reported with its blob",
              any(r["path"] == "artifacts/CORE-908/gone.json" and r["state"] == "tracked_missing" and r.get("blob")
                  for r in inventory.summary(units, plan)["receipt_problems"]))
    transfer = unit(repo / ".ci-transfer/run-1")
    ctx.check("transfer-directory receipt is preserved",
              any(r["path"] == ".ci-transfer/run-1/receipt.json" and r["state"] == "verified"
                  for r in transfer["preserve"]))
    ctx.equal("worktree holding a receipt is extracted before removal",
              actions.get(norm(repo / ".ci-transfer/wt-receipt")),
              ["extract-preserved-then-git worktree remove"])
    ctx.equal("scratch holding a file nobody can rebuild needs review",
              unit(repo / ".cache/decisions")["classification"], "needs_review")
    ctx.equal("an extensionless executable and AppleDouble sidecars are build output",
              unit(repo / ".cache/bin-only")["classification"], "reclaimable")
    ctx.equal("an extensionless text file is not build output",
              unit(repo / ".cache/bare-text")["classification"], "needs_review")
    ctx.equal("tagged build output that holds a private repository needs review",
              unit(repo / ".cache/pkg")["classification"], "needs_review")
    ctx.equal("a lone archive is not build output", unit(repo / ".cache/only-backup")["classification"], "needs_review")
    ctx.equal("a hand-written name sharing a build file's inode needs review, whatever the walk order",
              [unit(repo / f".cache/linked-scratch-{o}")["classification"] for o in ("ab", "ba")],
              ["needs_review", "needs_review"])
    loose = base / "loose-root"
    ctx.check("a clean clone another worktree depends on is kept",
              unit(loose / "clone-linked")["classification"] == "keep"
              and "linked_worktrees" in reasons(loose / "clone-linked"))
    ctx.check("a clean clone with a local-only commit under any ref is kept",
              unit(loose / "clone-archived")["classification"] == "keep" and "unpushed" in reasons(loose / "clone-archived"))
    ctx.equal("build output holding a link to a missing volume needs review",
              unit(repo / ".cache/linked-build")["classification"], "needs_review")
    ctx.equal("two names for one file inside one unit count once",
              unit(repo / ".cache/twin-build")["logical_bytes"], 4096 + 2)
    ctx.equal("an untracked file that only looks like AppleDouble is kept",
              unit(repo / "._only-original")["classification"], "keep")
    ctx.check("a receipt path with a space is preserved whole",
              any(r["path"] == "artifacts/run one/receipt.json" and r["state"] == "verified"
                  for r in unit(repo / "artifacts/run one")["preserve"])
              and unit(repo / "artifacts/run")["classification"] == "reclaimable")
    ctx.check("two digests stated at once are a conflict", "receipt_conflict" in reasons(repo / "artifacts/CORE-909"))
    ctx.equal("a receipt in another repository's parked worktree is extracted before removal",
              actions.get(norm(repo / ".ci-transfer/foreign-clean")), ["extract-preserved-then-git worktree remove"])
    ctx.check("a directory holding a protected root is split around it",
              norm(repo / "artifacts/attempt") not in found
              and unit(repo / "artifacts/attempt/bulk.bin")["classification"] == "reclaimable")
    ctx.equal("a protected root inside a scanned repository keeps its own unit",
              unit(repo / "artifacts/attempt/candidate")["kind"], "protected")
    broken = unit(base / "broken-repo")
    ctx.equal("repository git cannot read needs review", broken["classification"], "needs_review")
    ctx.check("unreadable repository is a plan blocker",
              any(norm(b["path"]) == norm(base / "broken-repo") for b in plan["blockers"]))

    evidence = unit(repo / "docs/evidence")
    ctx.equal("ignored evidence under a tracked directory needs review", evidence["classification"], "needs_review")
    ctx.equal("ignored evidence is measured", evidence["logical_bytes"], 32768)
    ctx.equal("untracked original is kept", unit(repo / "notes-only-here.txt")["classification"], "keep")
    ctx.equal("untracked directory is kept whole", unit(repo / "drafts")["classification"], "keep")
    ctx.equal("unknown path needs review", unit(base / "loose-root/mystery")["classification"], "needs_review")
    ctx.equal("protected volume is kept", unit(base / "bocchi-data")["classification"], "keep")
    ctx.equal("tracked source is kept", (unit(repo)["kind"], unit(repo)["classification"]), ("source", "keep"))
    ctx.check("every unit names a path that exists, except missing receipts and vanished worktrees",
              all(Path(u["path"]).exists() or os.path.islink(u["path"]) or u["kind"] == "receipt"
                  or "missing_path" in u["reasons"] or u.get("members") for u in units))

    def inside(root):
        root = root.resolve()
        return [u for u in units if not u.get("members")
                and (Path(u["path"]).resolve() == root or root in Path(u["path"]).resolve().parents)] + \
               [u for u in units if u.get("members") and root in Path(u["path"]).resolve().parents]

    ctx.equal("every byte in the repository is counted exactly once",
              sum(u["logical_bytes"] for u in inside(repo)), logical_size(repo))
    ctx.equal("a conflicted index counts each path once",
              sum(u["logical_bytes"] for u in inside(base / "other-repo")), logical_size(base / "other-repo"))
    ctx.equal("a worktree inside a protected root is not counted twice",
              sum(u["logical_bytes"] for u in inside(base / "bocchi-data")), logical_size(base / "bocchi-data"))
    ctx.check("dry run deleted nothing", before == after)
    ctx.equal("plan is a dry run", plan["dry_run"], True)
    ctx.equal("plan deleted zero bytes", plan["deleted_bytes"], 0)
    held_paths = {norm(u["path"]) for u in units if u["classification"] != "reclaimable"}
    held_paths |= {norm(Path(r["path"])) for r in roots if r["kind"] == "protected"}
    covering = held_paths | {parent for path in held_paths for parent in path.parents}
    reclaim = {t for a in plan["actions"] if a["action"] not in ("keep", "review") for t in targets(a)}
    ctx.check("no reclaim action covers a kept or unreviewed path", not reclaim & covering)
    receipt = tracked_receipt.resolve()
    ctx.check("no deletion covers the tracked receipt",
              not any(path == receipt or path in receipt.parents for path in reclaim))
    preserved = sum(r.get("bytes", 0) for a in plan["actions"] if a["action"].startswith("extract")
                    for r in a["preserve"])
    ctx.check("projection keeps preserved receipts", preserved > 0 and plan["projected_after_bytes"]
              >= plan["totals"]["keep"] + plan["totals"]["needs_review"] + preserved)

    # Another repository's parked worktree takes this repository's protections by where it is.
    tool = repo / ".ci-transfer/foreign-clean/target/tools"
    tool.mkdir(parents=True)
    (tool / "sdk").write_bytes(b"tool")
    hardened = [dict(r) for r in roots] + [{"path": str(tool), "kind": "toolchain"}]
    hardened[0]["receipts_failed"] = True
    moved = {norm(Path(u["path"])): u for u in inventory.scan(hardened, probe=lambda paths: {"held": {}, "complete": True})}
    ctx.check("a foreign worktree inside unreadable receipts is not removed",
              moved[norm(repo / ".ci-transfer/foreign-clean")]["classification"] != "reclaimable")
    ctx.check("a toolchain root inside a foreign worktree survives the merge",
              moved.get(norm(tool), {}).get("kind") == "toolchain")
    parked = norm(repo / ".ci-transfer/foreign-clean")
    ctx.equal("a toolchain root inside a worktree is counted once",
              sum(u["logical_bytes"] for p, u in moved.items() if p == parked or parked in p.parents),
              logical_size(parked))
    (tool / "sdk").unlink()
    tool.rmdir()
    (tool.parent).rmdir()

    blind = inventory.scan(roots, probe=lambda paths: {"held": {}, "complete": False, "gaps": 1, "method": "stub"})
    blind_plan = inventory.plan(blind)
    ctx.equal("an incomplete open-file probe is recorded", blind_plan["open_probe"]["complete"], False)
    busy = inventory.scan(roots, probe=lambda paths: {"held": {p: ["stub"] for p in paths}, "complete": False,
                                                      "gaps": 1, "method": "stub"})
    ctx.equal("an incomplete probe stays incomplete even when every unit looks held",
              inventory.plan(busy)["open_probe"]["complete"], False)
    ctx.check("an incomplete open-file probe blocks the plan",
              any("open_probe_incomplete" in b["reasons"] for b in blind_plan["blockers"]))
    return {"units": len(units), "classifications": {Path(u["path"]).name: u["classification"] for u in units},
            "dry_run_unchanged_entries": len(after)}


def source_identity_readonly(ctx, root, base):
    """The card runner hashes the real checkout before and after the case; it must not rewrite .git/index."""
    source = load(root, "ci/source.py", "source")
    repo = base / "index-probe"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "a")
    stamp = time.time() + 5
    os.utime(repo / "a.txt", (stamp, stamp))
    index = (repo / ".git/index").read_bytes()
    source.source_identity(repo)
    ctx.check("source identity leaves the index untouched", (repo / ".git/index").read_bytes() == index)


def historical_fixture(ctx, inventory):
    registry = [{"id": f"EXT-{n:03d}", "historically_completed": True} for n in
                (1, 2, 3, 5, 6, 7, 8, 9, 10, 19, 25, 26, 28, 29, 36, 43)]
    registry += [{"id": "EXT-004", "historically_completed": False},
                 {"id": "EXT-028", "historically_completed": True}]
    # Newest first, as the progress documents are written. EXT-028 raises the running
    # count twice under two different headings.
    progress = ("**EXT-028 整卡驗收通過。** 擴展整卡 17／68。\n"
                "**EXT-026 整卡驗收通過。** 擴展整卡 16／68。\n"
                "**EXT-006 原話題定位三端通過。** 正式 15/68。\n"
                "**EXT-028 公開基底網路驗收通過。** 正式 15/68。\n"
                "**EXT-005 公開基底入站驗收通過。** 正式 14/68。\n")
    result = inventory.historical(registry, {"EXT": progress})["EXT"]
    ctx.equal("duplicate registry rows do not raise the unique count", result["unique_count"], 16)
    ctx.equal("summary claim is kept separately", result["summary_claim"], 17)
    ctx.equal("duplicate increment is named", result["duplicate_increments"], ["EXT-028"])
    ctx.check("no card is invented to fill the gap", "EXT-004" not in result["unique_cards"])


def utf8(value):
    """value serializes as JSON text that encodes to UTF-8."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def pure_fixture(ctx, inventory, base):
    """Counterexamples that need no repository."""
    sha = "a" * 64
    ctx.equal("a Markdown link destination keeps its balanced parentheses",
              list(inventory.receipt_refs("[r](artifacts/run(2)/r.json)")), ["artifacts/run(2)/r.json"])
    ctx.equal("a digest without backticks still belongs to the path before it",
              inventory.receipt_refs(f"`artifacts/x/r.json` SHA-256 {sha}"), {"artifacts/x/r.json": [sha]})
    target = base / "rewrite.bin"
    target.write_bytes(b"one")
    before = inventory.fingerprint(inventory.measure([target]))
    info = target.stat()
    time.sleep(0.05)  # past one tick of Windows' ~15.6 ms file clock: a plan and its apply are minutes apart
    with open(target, "r+b") as handle:
        handle.write(b"two")
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
    ctx.check("an equal-length rewrite that restores mtime changes the fingerprint",
              inventory.fingerprint(inventory.measure([target])) != before)
    gaps = inventory.probe_gaps([(10, 200, "/usr/bin/tee"), (11, 501, "/bin/zsh")], inspected={11})
    ctx.equal("a process the probe cannot inspect is a gap whatever its uid",
              [(g["uid"], g["executable"]) for g in gaps], [(200, "/usr/bin/tee")])
    with mock.patch.object(inventory.subprocess, "run", side_effect=PermissionError(1, "denied", "ps")), \
            mock.patch.object(inventory.os, "listdir", side_effect=PermissionError(1, "denied", "/proc")):
        denied = inventory.posix_probe([str(target)]) if os.name != "nt" else {"complete": False}
    ctx.equal("a process listing the sandbox refuses leaves the probe incomplete", denied["complete"], False)
    # A name that is not valid UTF-8: one raw byte 0xFF on POSIX, a lone surrogate on Windows.
    escaped = inventory.portable({"path": "a", "unrecognized_sample": ["x\udcff"], "reasons": []})
    ctx.check("every name a unit shows is written as valid UTF-8",
              json.dumps(escaped, ensure_ascii=False).encode("utf-8") is not None)
    odd = inventory.portable({"path": str(base / "x\udcff"), "reasons": []})
    ctx.equal("a path that is not valid UTF-8 comes back exactly from its hex",
              os.fsdecode(bytes.fromhex(odd.get("path_hex", ""))), str(base / "x\udcff"))
    home = Path.home() / "x\udcff"
    shown = inventory.published(inventory.portable({"path": str(home), "reasons": [str(home)]}),
                                [("{home}", Path.home())])
    ctx.check("published evidence writes a path under home relative to it, its hex included",
              shown["path"].startswith("{home}") and shown["reasons"][0].startswith("{home}")
              and bytes.fromhex(shown["path_hex"]) == b"{home}" + os.fsencode(str(home))[len(os.fsencode(str(Path.home()))):])
    tree = inventory.portable({"path": "a", "kind": "worktree", "branch": "refs/heads/x\udcff",
                               "repo": str(base / "x\udcff"), "reasons": [], "git": {"repo": str(base / "x\udcff")},
                               "preserve": [{"repo": "r", "path": "artifacts/x\udcff", "source": str(base / "x\udcff")}]})
    ctx.check("a worktree's branch and every other name it carries are written as valid UTF-8", utf8(tree))
    if os.name != "nt":
        locked = base / "locked-repo"
        locked.mkdir()
        subprocess.run(["git", "init", "-q", str(locked)], check=True)
        (locked / ".gitignore").write_text(".cache/\n", encoding="utf-8")
        (locked / ".cache/sealed").mkdir(parents=True)
        (locked / ".cache/sealed/x.log").write_text("x\n", encoding="utf-8")
        (locked / ".cache/sealed").chmod(0)
        try:
            sealed = {norm(Path(u["path"])): u for u in inventory.scan([{"path": str(locked), "kind": "git-repo"}],
                                                                        probe=lambda p: {"held": {}, "complete": True})}
            ctx.equal("an ignored directory nobody can list needs review instead of stopping the scan",
                      sealed.get(norm(locked / ".cache/sealed"), {}).get("classification"), "needs_review")
        finally:
            (locked / ".cache/sealed").chmod(0o755)


def latest_tests(ctx, inventory, base):
    """Only the newest candidate index's packages stay in place; older candidates are reclaimable."""
    repo = base / "latest"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("artifacts/\n", encoding="utf-8")
    (repo / "src.txt").write_text("source\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    packages = {}
    for run in ("old", "new"):
        package = repo / f"artifacts/ci/local-pr/{run}/macos/signed-candidate/host-{run}.zip"
        package.parent.mkdir(parents=True)
        package.write_bytes(run.encode() * 1000)
        (package.parent / "build.log").write_text("log\n", encoding="utf-8")
        index = repo / f"artifacts/CORE-039/{run}/verified-candidates.json"
        index.parent.mkdir(parents=True)
        index.write_text(json.dumps({"candidates": [{"path": str(package),
                                                     "sha256": hashlib.sha256(package.read_bytes()).hexdigest()}]}),
                         encoding="utf-8")
        packages[run] = package
    text = (f"最新 `artifacts/CORE-039/new/verified-candidates.json` SHA-256 "
            f"`{sha(repo / 'artifacts/CORE-039/new/verified-candidates.json')}`。\n"
            f"較早 `artifacts/CORE-039/old/verified-candidates.json` SHA-256 "
            f"`{sha(repo / 'artifacts/CORE-039/old/verified-candidates.json')}`。\n")
    latest = inventory.latest_candidates(repo, text)
    ctx.equal("the newest candidate index names the single latest package",
              [str(p) for p in latest or []], [str(packages["new"])])
    ctx.equal("an index that cannot be read stops the latest selection",
              inventory.latest_candidates(repo, f"最新 `artifacts/CORE-039/gone/verified-candidates.json` SHA-256 "
                                                f"`{'0' * 64}`。"), None)
    roots = [{"path": str(repo), "kind": "git-repo", "receipts": inventory.receipt_refs(text)}]
    roots += inventory.latest_roots(repo, text) or []
    plan = inventory.plan(inventory.scan(roots, probe=lambda paths: {"held": {}, "complete": True}))
    doomed = {Path(a["path"]).resolve() for a in plan["actions"] if a["action"] not in ("keep", "review")}
    ctx.check("the latest package stays in place",
              not any(p == packages["new"].resolve() or p in packages["new"].resolve().parents for p in doomed))
    ctx.check("an older candidate package is reclaimable",
              any(p == packages["old"].resolve() or p in packages["old"].resolve().parents for p in doomed))
    newest = (repo / "artifacts/CORE-039/new/verified-candidates.json").resolve()
    ctx.check("the newest candidate index stays, so the next plan still knows the latest",
              not any(p == newest or p in newest.parents for p in doomed))
    ctx.check("the latest package's build log beside it is reclaimable",
              (packages["new"].parent / "build.log").resolve() in doomed)


def latest_index_tests(ctx, inventory, base):
    """The latest candidates count only when the newest index's bytes match the digest the progress
    document declares for it and parse as a candidates list naming each package's path and digest.
    Anything else leaves the latest unknown, so the repository stands whole."""
    repo = small_repo(base / "latest-index")
    package = repo / "artifacts/ci/local-pr/run one/host.zip"
    package.parent.mkdir(parents=True)
    package.write_bytes(b"package" * 100)
    index = repo / "artifacts/CORE-039/run one/verified-candidates.json"
    index.parent.mkdir(parents=True)
    good = json.dumps({"status": "verified", "candidates": [
        {"path": str(package), "sha256": hashlib.sha256(package.read_bytes()).hexdigest()}]}).encode()

    def latest(body, declared="its own"):
        index.write_bytes(body)
        digest = hashlib.sha256(body).hexdigest() if declared == "its own" else declared
        mark = f" SHA-256 `{digest}`" if digest else ""
        return inventory.latest_candidates(repo, f"候選索引 `artifacts/CORE-039/run one/verified-candidates.json`{mark}。\n")
    ctx.equal("an index whose bytes match the declared digest names the latest package, its path holding spaces",
              latest(good), [package])
    ctx.equal("an index that no longer matches its declared digest leaves the latest unknown, even as valid JSON",
              latest(b'{"candidates": []}', hashlib.sha256(good).hexdigest()), None)
    ctx.equal("an index the progress document states no digest for leaves the latest unknown",
              latest(good, None), None)
    for label, body in (("a candidate without a digest", {"candidates": [{"path": str(package)}]}),
                        ("candidates that are not a list", {"candidates": {"path": str(package)}}),
                        ("no candidates list", {"status": "verified"})):
        ctx.equal(f"an index matching its digest but holding {label} leaves the latest unknown",
                  latest(json.dumps(body).encode()), None)
    (repo / "docs").mkdir()
    (repo / "docs/implementation-progress.md").write_text(
        "候選索引 `artifacts/CORE-039/run one/verified-candidates.json` SHA-256 `" + "0" * 64 + "`。\n", encoding="utf-8")
    git(repo, "add", "docs")
    git(repo, "commit", "-q", "-m", "progress")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    index.write_bytes(good)
    ctx.check("a repository whose latest index does not match its declared digest holds its receipts whole",
              inventory.repo_root(repo)[0].get("receipts_failed") is True)


def evidence_plan_tests(ctx, inventory, base):
    """The plan CORE-059 publishes names host paths through {workspace} and {home}: it is evidence, marked
    as such in its own field, and never a plan to apply."""
    repo = small_repo(base / "evidence-plan")
    (repo / ".cache/build").mkdir(parents=True)
    (repo / ".cache/build/.rustc_info.json").write_text("{}", encoding="utf-8")
    plan = inventory.plan(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))
    shown = inventory.evidence_plan(plan, [("{workspace}", base)])
    ctx.check("the published plan is marked as evidence in its own field and names paths by placeholder",
              shown.get("evidence_only") is True and all(a["path"].startswith("{workspace}") for a in shown["actions"])
              and "evidence_only" not in plan)


def quiet(paths):
    """An open-file probe that sees every process and finds nothing open."""
    return {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}


def small_repo(path, ignore=".cache/\nartifacts/\n"):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / ".gitignore").write_text(ignore, encoding="utf-8")
    git(path, "add", ".gitignore")
    git(path, "commit", "-q", "-m", "base")
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    return path


def digest_tests(ctx, inventory, base):
    """A stated digest is read in either case; a SHA-256 marker without a valid digest is a receipt problem."""
    upper = "AB" * 32
    ctx.equal("an upper-case digest is read, in lower case",
              inventory.receipt_refs(f"`artifacts/run/proof.json` SHA-256 {upper}"),
              {"artifacts/run/proof.json": [upper.lower()]})
    repo = small_repo(base / "digests")
    body = b'{"u": 1}\n'
    for name in ("upper", "short"):
        (repo / "artifacts" / name).mkdir(parents=True)
        (repo / "artifacts" / name / "r.json").write_bytes(body)
    text = (f"`artifacts/upper/r.json` SHA-256 `{hashlib.sha256(body).hexdigest().upper()}`。\n"
            f"`artifacts/short/r.json` SHA-256 `{'a' * 63}`。\n")
    units = by_path(inventory.scan([{"path": str(repo), "kind": "git-repo", "receipts": inventory.receipt_refs(text)}],
                                   probe=quiet))
    ctx.equal("a receipt stated with an upper-case digest verifies",
              [r["state"] for r in units.get(norm(repo / "artifacts/upper"), {}).get("preserve", [])], ["verified"])
    short = units.get(norm(repo / "artifacts/short"), {})
    ctx.equal("a SHA-256 marker followed by an invalid digest is a receipt problem, not a receipt without one",
              (short.get("classification"), [r["state"] for r in short.get("preserve", [])]),
              ("needs_review", ["invalid_digest"]))


def receipt_parser_tests(ctx, inventory, base):
    """A Markdown link destination in <...> is one path, spaces included. Once a SHA-256 marker is
    recognized, in any spelling the parser accepts, what follows it is a digest only when it is exactly
    64 hex digits; anything else states an invalid one."""
    sha = "ab" * 32
    ctx.equal("a link destination in angle brackets is one receipt path, spaces included",
              inventory.receipt_refs("[proof](<artifacts/CI run/r.json>)"), {"artifacts/CI run/r.json": []})
    ctx.equal("a digest after a link destination in angle brackets belongs to it",
              inventory.receipt_refs(f"[proof](<artifacts/CI run/r.json>) SHA-256 `{sha}`"),
              {"artifacts/CI run/r.json": [sha]})
    for label, follow, stated in (("CJK and 63 hex digits", "SHA-256為" + "A" * 63 + "。", [None]),
                                  ("CJK and 64 hex digits", "SHA-256為" + "A" * 64 + "。", ["a" * 64]),
                                  ("65 hex digits", "SHA-256 " + "a" * 65, [None]),
                                  ("64 hex digits run into a letter", "SHA-256 " + "a" * 64 + "g", [None]),
                                  ("a word", "SHA256 pending", [None])):
        ctx.equal(f"a SHA-256 marker followed by {label} states {'that digest' if stated[0] else 'an invalid one'}",
                  inventory.receipt_refs("`artifacts/x/r.json` " + follow), {"artifacts/x/r.json": stated})
    repo = small_repo(base / "bracketed")
    (repo / "artifacts/CI run").mkdir(parents=True)
    (repo / "artifacts/CI run/r.json").write_bytes(b'{"run": 1}\n')
    (repo / "artifacts/CI run/bulk.bin").write_bytes(b"\1" * 64)
    text = f"[proof](<artifacts/CI run/r.json>) SHA-256 `{hashlib.sha256(b'{\"run\": 1}\n').hexdigest()}`\n"
    units = by_path(inventory.scan([{"path": str(repo), "kind": "git-repo", "receipts": inventory.receipt_refs(text)}],
                                   probe=quiet))
    ctx.equal("a receipt named by an angle-bracket link is verified and kept",
              [(r["path"], r["state"]) for r in units.get(norm(repo / "artifacts/CI run"), {}).get("preserve", [])],
              [("artifacts/CI run/r.json", "verified")])


def probe_tests(ctx, inventory, base):
    """Every process the probe lists is inspected or reported as a gap, as root too, and a gap whose
    executable is unknown is never accepted."""
    repo = small_repo(base / "accepted")
    (repo / ".cache/run").mkdir(parents=True)
    (repo / ".cache/run/a.log").write_text("log\n", encoding="utf-8")
    twins = [{"pid": 7, "uid": 200, "executable": "/usr/bin/tee"}, {"pid": 8, "uid": 200, "executable": "/usr/bin/tee"}]
    units = inventory.scan([{"path": str(repo), "kind": "git-repo"}], accepted_gaps={
        "identities": [[200, "/usr/bin/tee"]], "reason": "fixture"}, probe=lambda paths: {
        "held": {}, "complete": False, "gaps": twins, "failures": [], "method": "stub", "scope": "fixture"})
    ctx.equal("the summary counts accepted identities and the live processes that matched them",
              inventory.summary(units, inventory.plan(units))["open_probe"]["accepted_gaps"],
              {"identities": 1, "matched_pids": 2, "reason": "fixture"})
    if os.name == "nt":
        return  # os.kill(pid, 0) terminates a process on Windows; the POSIX probe never runs there
    target = base / "held.bin"
    target.write_bytes(b"held")
    parent = os.getppid()

    def listing(command, **kwargs):
        if command[0] == "ps":
            return subprocess.CompletedProcess(command, 0, f"{parent} 200 Ss /usr/bin/tee\n1 0 Ss /sbin/launchd\n", "")
        return subprocess.CompletedProcess(command, 0, b"p1\nn/dev/null\n", b"")
    with mock.patch.object(inventory.sys, "platform", "darwin"), \
            mock.patch.object(inventory.os, "getuid", return_value=0), \
            mock.patch.object(inventory.subprocess, "run", listing):
        rooted = inventory.posix_probe([str(target)])
    ctx.check("as root, a listed process lsof never reported is a gap",
              not rooted["complete"] and [(g["pid"], g["uid"], g["executable"]) for g in rooted["gaps"]]
              == [(parent, 200, "/usr/bin/tee")])

    proc, me = base / "proc", os.getuid()

    def process(pid, exe=True, state="S (sleeping)", sealed=()):
        folder = proc / str(pid)
        (folder / "fd").mkdir(parents=True)
        (folder / "status").write_text(f"Name:\tx\nState:\t{state}\nUid:\t{me}\t{me}\t{me}\t{me}\n", encoding="utf-8")
        (folder / "maps").write_text("", encoding="utf-8")
        os.symlink(str(base), folder / "cwd")
        if exe:
            os.symlink(f"/usr/bin/fixture-{pid}", folder / "exe")
        for name in sealed:
            (folder / name).chmod(0)
    process(1)  # init: a probe that cannot see it is incomplete whatever else it reads
    process(100)
    os.symlink(os.path.realpath(target), proc / "100/fd/3")
    process(101, sealed=("status",))
    process(102, exe=False, sealed=("fd",))
    process(103, sealed=("maps",))
    process(104, exe=False, state="Z (zombie)")
    (proc / "self").mkdir()
    try:
        with mock.patch.object(inventory.sys, "platform", "linux"):
            found = inventory.posix_probe([str(target)], proc=proc)
    finally:
        for pid, name in ((101, "status"), (102, "fd"), (103, "maps")):
            (proc / str(pid) / name).chmod(0o755)
    ctx.equal("a process holding the target is reported", list(found["held"]), [str(target)])
    ctx.equal("every listed process whose status, fd or maps cannot be read is a gap",
              sorted((g["pid"], g["uid"], g["executable"]) for g in found["gaps"]),
              [(101, me, "/usr/bin/fixture-101"), (102, me, None), (103, me, "/usr/bin/fixture-103")])
    accepted = {"identities": [[me, "/usr/bin/fixture-101"], [me, "/usr/bin/fixture-103"], [me, None]]}
    ctx.equal("a gap whose executable is unknown is never accepted",
              [g["pid"] for g in inventory.unaccepted(found, accepted)], [102])


def probe_evidence_tests(ctx, inventory, base):
    """A handle the probe saw stays seen when a later read of the same process fails, which is a gap of
    its own. lsof that exits non-zero or stops mid-record leaves the probe incomplete, and so does a
    non-root Linux probe that cannot see pid 1. The accepted-gap summary counts processes it matched."""
    units = inventory.scan([{"path": str(small_repo(base / "evidence")), "kind": "git-repo"}],
                           accepted_gaps={"identities": [[200, "/usr/bin/tee"]], "reason": "fixture"},
                           probe=lambda paths: {"held": {}, "complete": False, "gaps": [], "failures": ["backend"],
                                                "method": "stub", "scope": "fixture"})
    ctx.equal("a failed probe with no gap matched no accepted process",
              inventory.summary(units, inventory.plan(units))["open_probe"]["accepted_gaps"]["matched_pids"], 0)
    if os.name == "nt":
        return  # the POSIX probe never runs on Windows
    target = base / "evidence-held.bin"
    target.write_bytes(b"held")
    proc, me = base / "evidence-proc", os.getuid()
    for pid in (1, 300):
        folder = proc / str(pid)
        (folder / "fd").mkdir(parents=True)
        (folder / "status").write_text(f"Name:\tx\nState:\tS (sleeping)\nUid:\t{me}\n", encoding="utf-8")
        (folder / "maps").write_text("", encoding="utf-8")
        os.symlink(str(base), folder / "cwd")
        os.symlink(f"/usr/bin/fixture-{pid}", folder / "exe")
    os.symlink(os.path.realpath(target), proc / "300/fd/3")
    (proc / "300/maps").chmod(0)
    try:
        with mock.patch.object(inventory.sys, "platform", "linux"):
            found = inventory.posix_probe([str(target)], proc=proc)
    finally:
        (proc / "300/maps").chmod(0o644)
    ctx.check("a file a process holds stays held when a later read of that process fails, which is a gap",
              list(found["held"]) == [str(target)] and [g["pid"] for g in found["gaps"]] == [300])
    (proc / "1").rename(proc / "hidden-1")
    with mock.patch.object(inventory.sys, "platform", "linux"), mock.patch.object(inventory.os, "getuid",
                                                                                     return_value=1000):
        hidden = inventory.posix_probe([str(target)], proc=proc)
    ctx.equal("a non-root Linux probe that cannot see pid 1 is incomplete", hidden["complete"], False)
    parent = os.getppid()
    for label, out, code in (("exits non-zero", f"p{parent}\n", 1), ("stops mid-record", f"p{parent}\nfcwd\n", 0),
                             ("ends without a newline", f"p{parent}\nfcwd\nn/", 0)):
        def listing(command, **kwargs):
            if command[0] == "ps":
                return subprocess.CompletedProcess(command, 0, f"{parent} {me} Ss /usr/bin/tee\n", "")
            return subprocess.CompletedProcess(command, code, out.encode(), b"")
        with mock.patch.object(inventory.sys, "platform", "darwin"), \
                mock.patch.object(inventory.subprocess, "run", listing):
            ctx.equal(f"lsof output that {label} leaves the probe incomplete",
                      inventory.posix_probe([str(target)])["complete"], False)


def output_tests(ctx, inventory, base):
    """A checkout below a unit's top holds the unit back wherever it sits, and an extensionless file is
    an executable only by its full header."""
    repo = small_repo(base / "output")
    tag = "Signature: 8a477f597d28d172789f06886806bc55\n"
    for name, inner in (("vendored", "vendor/private"), ("built", "target/private")):
        folder = repo / ".cache" / name
        (folder / inner / ".git").mkdir(parents=True)
        (folder / "CACHEDIR.TAG").write_text(tag, encoding="utf-8")
        (folder / inner / ".git/HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
    (repo / ".cache/tagged-archive").mkdir()
    (repo / ".cache/tagged-archive/CACHEDIR.TAG").write_text(tag, encoding="utf-8")
    (repo / ".cache/tagged-archive/only-backup.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    (repo / ".cache/memo").mkdir()
    (repo / ".cache/memo/NOTES").write_bytes(b"MZ notes: call the vendor back\n")
    pe = bytearray(b"MZ" + b"\x00" * 62)
    pe[0x3C:0x40] = (64).to_bytes(4, "little")
    (repo / ".cache/pe").mkdir()
    (repo / ".cache/pe/tool").write_bytes(bytes(pe) + b"PE\x00\x00" + b"\x00" * 20)
    units = by_path(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))

    def found(name):
        return units.get(norm(repo / ".cache" / name), {"classification": None, "reasons": []})
    for name in ("vendored", "built"):
        ctx.check(f"a repository under a tagged tree's third-party directory holds it back ({name})",
                  found(name)["classification"] == "needs_review" and "nested_checkout" in found(name)["reasons"])
    ctx.equal("an extensionless file that starts with MZ but has no PE header is not build output",
              found("memo")["classification"], "needs_review")
    ctx.equal("an extensionless PE executable is build output", found("pe")["classification"], "reclaimable")
    # Not adopted from review: CACHEDIR.TAG is the writing tool's own statement that the tree is regenerable.
    ctx.equal("a lone archive inside a CACHEDIR.TAG tree stays build output",
              found("tagged-archive")["classification"], "reclaimable")


def nested_root_tests(ctx, inventory, base):
    """Each registered root is measured without every other registered root inside it, whatever their
    kinds, and without a worktree parked there, so no byte counts twice."""
    top = base / "nested-roots"
    (top / "kept/tool").mkdir(parents=True)
    (top / "kept/own.bin").write_bytes(b"\1" * 1000)
    (top / "kept/tool/t.bin").write_bytes(b"\2" * 528)
    (top / "kept/cargo_target.py").write_bytes(b"\3" * 100)
    (top / "chain/inner").mkdir(parents=True)
    (top / "chain/c.bin").write_bytes(b"\4" * 300)
    (top / "chain/inner/p.bin").write_bytes(b"\5" * 200)
    repo = small_repo(top / "repo")
    git(repo, "worktree", "add", "-q", "-b", "parked", str(top / "chain/parked"))
    roots = [{"path": str(top / "kept"), "kind": "protected"}, {"path": str(top / "kept/tool"), "kind": "toolchain"},
             {"path": str(top / "kept/cargo_target.py"), "kind": "toolchain"},
             {"path": str(top / "chain"), "kind": "toolchain"}, {"path": str(top / "chain/inner"), "kind": "protected"},
             {"path": str(repo), "kind": "git-repo"}]
    units = by_path(inventory.scan(roots, probe=quiet))
    ctx.equal("each registered root counts only its own bytes, none of another root inside it",
              {name: units[norm(top / name)]["logical_bytes"]
               for name in ("kept", "kept/tool", "kept/cargo_target.py", "chain", "chain/inner")},
              {"kept": 1000, "kept/tool": 528, "kept/cargo_target.py": 100, "chain": 300, "chain/inner": 200})
    ctx.check("a worktree parked in a toolchain root is its own unit",
              units.get(norm(top / "chain/parked"), {}).get("kind") == "worktree")


def cache_tag_tests(ctx, inventory, base):
    """CACHEDIR.TAG counts only as a regular file that starts with the specification's 43-byte signature,
    for the scan and for the walk a cleanup archives from alike."""
    repo = small_repo(base / "cache-tags")
    signature = b"Signature: 8a477f597d28d172789f06886806bc55"
    for name, make in (("valid", lambda tag: tag.write_bytes(signature + b"\n# a cache\n")),
                       ("empty", lambda tag: tag.write_bytes(b"")),
                       ("half-written", lambda tag: tag.write_bytes(signature[:20])),
                       ("a-directory", lambda tag: tag.mkdir())):
        folder = repo / ".cache" / name
        folder.mkdir(parents=True)
        make(folder / "CACHEDIR.TAG")
        (folder / "only-backup.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    units = by_path(inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=quiet))
    for name, tagged in (("valid", True), ("empty", False), ("half-written", False), ("a-directory", False)):
        folder = repo / ".cache" / name
        walked = [p.name for p in inventory.unrecognized_files(folder)]
        ctx.equal(f"a CACHEDIR.TAG that is {name.replace('-', ' ')} "
                  f"{'marks' if tagged else 'does not mark'} its tree as build output",
                  (units.get(norm(folder), {}).get("classification"), "only-backup.zip" in walked),
                  ("reclaimable", False) if tagged else ("needs_review", True))


def special_file_tests(ctx, inventory, base):
    """A FIFO, socket or device is unrecognized and never opened, and a directory a walk cannot read
    makes its unit need review instead of stopping the scan."""
    if os.name == "nt":
        return
    repo = small_repo(base / "special")
    for name in ("feed", "run.log"):
        (repo / ".cache" / name).mkdir(parents=True)
        os.mkfifo(repo / ".cache" / name / name)
        (repo / ".cache" / name / "build.log").write_text("log\n", encoding="utf-8")  # git lists no FIFO alone
    # A writer that never writes: a reader that opens the FIFO waits for data that never comes.
    reader = os.open(repo / ".cache/feed/feed", os.O_RDONLY | os.O_NONBLOCK)
    writer = os.open(repo / ".cache/feed/feed", os.O_WRONLY)
    os.close(reader)
    found = {}
    worker = threading.Thread(target=lambda: found.update(by_path(inventory.scan(
        [{"path": str(repo), "kind": "git-repo"}], probe=quiet))), daemon=True)
    try:
        worker.start()
        worker.join(timeout=15)
        ctx.check("a FIFO with a silent writer does not stall the scan", not worker.is_alive())
    finally:
        os.close(writer)
        worker.join(timeout=15)
    for name in ("feed", "run.log"):
        unit = found.get(norm(repo / ".cache" / name), {"classification": None, "reasons": []})
        ctx.check(f"a FIFO counts as unrecognized whatever its name ({name})",
                  unit["classification"] == "needs_review" and "unrecognized_files" in unit["reasons"])

    clone = small_repo(base / "sealed-clone")
    (clone / ".cache/sealed").mkdir(parents=True)
    (clone / ".cache/sealed/plan.txt").write_text("only copy\n", encoding="utf-8")
    listed = Path.iterdir

    def refuse(path):
        if path.name == "sealed":  # git listed .cache whole; the walk below it is refused
            raise PermissionError(13, "Permission denied", str(path))
        return listed(path)
    with mock.patch.object(Path, "iterdir", refuse):
        try:
            checkout = inventory.git_checkout_unit(clone, "clone", ["refs/remotes/origin/main"])
        except OSError as error:
            checkout = {"classification": "raised " + type(error).__name__, "reasons": []}
    plain = base / "sealed-plain"
    plain.mkdir()
    (plain / "notes.txt").write_text("only copy\n", encoding="utf-8")
    plain.chmod(0)
    try:
        try:
            units = inventory.scan([{"path": str(plain), "kind": "plain"}], probe=quiet)
        except OSError:
            units = []
    finally:
        plain.chmod(0o755)
    ctx.check("a checkout whose ignored directory cannot be read needs review",
              checkout["classification"] == "needs_review" and "unreadable" in checkout["reasons"])
    ctx.check("a plain root nobody can list is one unreadable unit that needs review",
              any(norm(u["path"]) == norm(plain) and u["classification"] == "needs_review"
                  and "unreadable" in u["reasons"] for u in units))

def held_identity_tests(ctx, inventory, base):
    """The open-file probe matches what a process holds to a target by device and inode, never by the name a
    tool prints. A file held open below a directory named in CJK is held whatever the caller's locale; a
    descriptor or mapping that names the file by another path is held too; and a held file whose device or
    inode the probe cannot read leaves the probe incomplete. macOS's lsof prints a FIFO with its inode and
    no device: such a FIFO is held when its name or its inode is that of an entry below a target, and a
    user's app holding one elsewhere leaves the probe complete."""
    top = base / "探針"
    folder = top / "開著的目錄"
    folder.mkdir(parents=True)
    target = folder / "檔案.txt"
    target.write_bytes(b"held open\n")
    with open(target, "rb"), mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C", "LC_CTYPE": "C"}):
        found = inventory.default_probe([str(top)])
    ctx.check("a file held open below a directory named in CJK is held, under the C locale too",
              str(top) in found["held"])
    if os.name == "nt":
        return  # the POSIX probe never runs on Windows
    info = os.stat(target)
    dir_link(base / "alias", folder)
    proc, me = base / "identity-proc", os.getuid()
    for pid in (1, 500, 501):
        process = proc / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "status").write_text(f"Name:\tx\nState:\tS (sleeping)\nUid:\t{me}\n", encoding="utf-8")
        (process / "maps").write_text("", encoding="utf-8")
        os.symlink(str(base), process / "cwd")
        os.symlink(f"/usr/bin/fixture-{pid}", process / "exe")
    os.symlink(str(base / "alias" / target.name), proc / "500/fd/3")  # the same file through another path
    (proc / "501/maps").write_text(  # a mapping whose printed name is not the file's path
        f"7f0000000000-7f0000001000 r--p 00000000 {os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x} "
        f"{info.st_ino}    /renamed/elsewhere.txt\n", encoding="utf-8")
    with mock.patch.object(inventory.sys, "platform", "linux"):
        linux = inventory.posix_probe([str(top)], proc=proc)
    ctx.equal("on Linux a descriptor and a mapping naming the file by another path are both held",
              sorted(linux["held"].get(str(top), [])), sorted([str(base / "alias" / target.name),
                                                                 "/renamed/elsewhere.txt"]))
    escaped = str(target).encode("utf-8").decode("ascii", "backslashreplace")
    parent = os.getppid()
    unused = 1 + max(os.lstat(os.path.join(at, name)).st_ino
                     for at, dirs, files in os.walk(top) for name in [".", *dirs, *files])
    pipe = folder / "build.pipe"  # named only: the record says what lsof printed, no FIFO is made
    for label, record, verdict, held, complete in (
            ("a name the C locale escaped, by its device and inode",
             f"f3\ntREG\nD{info.st_dev:#x}\ni{info.st_ino}\nn{escaped}\n", "held", True, True),
            ("a regular file with no device or inode", f"f3\ntREG\nn{target}\n", "a gap", False, False),
            ("a FIFO it prints with an inode and no device, outside every target",
             f"f3\ntFIFO\ni{unused}\nn{base / 'elsewhere.pipe'}\n", "not held, and the probe complete",
             False, True),
            ("a FIFO it prints with no device, named below the target",
             f"f3\ntFIFO\ni{unused}\nn{pipe}\n", "held", True, True),
            ("a FIFO it prints with no device under another name, whose inode is an entry below the target",
             f"f3\ntFIFO\ni{info.st_ino}\nn/renamed/elsewhere.pipe\n", "held", True, True),
            ("a FIFO with neither device nor inode", f"f3\ntFIFO\nn{pipe}\n", "a gap", False, False)):
        def listing(command, **kwargs):
            if command[0] == "ps":
                return subprocess.CompletedProcess(command, 0, f"{parent} {me} Ss /usr/bin/tee\n", "")
            return subprocess.CompletedProcess(command, 0, f"p{parent}\n{record}".encode(), b"")
        with mock.patch.object(inventory.sys, "platform", "darwin"), \
                mock.patch.object(inventory.subprocess, "run", listing):
            darwin = inventory.posix_probe([str(top)])
        ctx.equal(f"on the Mac lsof's record of {label} is {verdict}",
                  (str(top) in darwin["held"], darwin["complete"]), (held, complete))


def unseen_record_tests(ctx, inventory, base):
    """What the Mac's probe cannot see stays a gap or leaves it incomplete. lsof names a descriptor whose
    vnode it could not query, "no more information" on EPERM and "vnode: <error>" otherwise: its file is
    unknown, so that process is a gap, and what else it holds is still held. A revoked vnode, or a
    descriptor or process gone since lsof listed it, holds nothing. A record lsof types FIFO must carry a
    readable inode, and a readable device when it prints one, whatever its name. An entry that moves
    between directories while the probe walks a target can be in neither when each is listed, so a target
    whose listings changed during the walk leaves the probe incomplete."""
    if os.name == "nt":
        return  # the POSIX probe never runs on Windows
    top = base / "probe-unseen"
    for name in ("a", "b"):
        (top / name).mkdir(parents=True)
    moving = top / "a" / "held.bin"
    moving.write_bytes(b"held open under another name\n")
    info = os.stat(moving)
    me, parent = os.getuid(), os.getppid()
    held = f"f3\ntREG\nD{info.st_dev:#x}\ni{info.st_ino}\nn/renamed/elsewhere.bin\n"

    def probe(record, listdir=None):  # (held, complete, the process is a gap)
        def run(command, **kwargs):
            if command[0] == "ps":
                return subprocess.CompletedProcess(command, 0, f"{parent} {me} Ss /usr/bin/tee\n", "")
            return subprocess.CompletedProcess(command, 0, f"p{parent}\n{record}".encode(), b"")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(inventory.sys, "platform", "darwin"))
            stack.enter_context(mock.patch.object(inventory.subprocess, "run", run))
            if listdir:
                stack.enter_context(mock.patch.object(inventory.os, "listdir", listdir))
            found = inventory.posix_probe([str(top)])
        return str(top) in found["held"], found["complete"], parent in {g["pid"] for g in found["gaps"]}
    for label, record, expected in (
            ("a file held under another name, by its device and inode", held, (True, True, False)),
            ("a vnode lsof could not query for want of permission",
             "f11\nnno more information\n", (False, False, True)),
            ("a vnode lsof could not query for another error",
             "f11\nnvnode: Input/output error\n", (False, False, True)),
            ("a held file beside a vnode lsof could not query",
             held + "f11\nnno more information\n", (True, False, True)),
            ("a revoked vnode", "f11\nn(revoked)\n", (False, True, False)),
            ("a descriptor closed since lsof listed it", "f11\nnvnode: FD unavailable\n", (False, True, False)),
            ("a process gone since lsof listed it", "f11\nnvnode: process unavailable\n", (False, True, False)),
            ("a FIFO with no name line before the next descriptor, by its inode",
             f"f3\ntFIFO\ni{info.st_ino}\nf4\ntCHR\nD0x2\ni9\nn/dev/null\n", (True, True, False)),
            ("a FIFO with a relative name and no inode", "f3\ntFIFO\nnpipe\n", (False, False, False)),
            ("a FIFO with an empty device", f"f3\ntFIFO\nD\ni{info.st_ino}\nnpipe\n", (False, False, False))):
        ctx.equal(f"on the Mac lsof's record of {label} leaves the probe "
                  f"{'holding' if expected[0] else 'not holding'} the target, "
                  f"{'complete' if expected[1] else 'incomplete'}"
                  f"{', the process a gap' if expected[2] else ''}", probe(record), expected)

    real, where, seen = os.listdir, [moving.parent], set()

    def chasing(path):  # the first time each directory of the target is listed, the held file moves into it
        names = real(path)
        listed = Path(path)
        if listed not in seen and listed != where[0] and (listed == top or top in listed.parents):
            seen.add(listed)
            os.rename(where[0] / moving.name, listed / moving.name)
            where[0] = listed
        return names
    ctx.equal("a file that moves between directories while the probe walks the target leaves it incomplete",
              probe(held, chasing)[:2], (False, False))


def probe_error_and_swap_tests(ctx, inventory, base):
    """Apple's lsof reports a table or region it could not read as a record of its own: "FD info error",
    "FILEPORT info error", "cwd|rtd info error", "region info error" and "thread info error", or a
    descriptor of a type it does not know. What that process holds is then unknown, so it is a gap,
    unless the error is that the process is gone. A process lsof reports on that started after ps listed
    every process is a gap too when lsof could not query it. A walk sees every entry under the name it
    had when listed; two entries swapped under their names after one was read make the second read the
    first's identity, so the walk checks each name's identity again. A target that cannot be walked, or
    that changed, is incomplete on its own: the other targets of the same probe stay as they are."""
    if os.name == "nt":
        return  # the POSIX probe never runs on Windows
    top = base / "probe-errors"
    (top / "a").mkdir(parents=True)
    (top / "a" / "x.bin").write_bytes(b"x\n")
    me, parent = os.getuid(), os.getppid()
    benign = "f3\ntCHR\nD0x2\ni9\nn/dev/null\n"

    def probe(records, paths, listed=None, listdir=None, lstat=None):
        listed = listed if listed is not None else f"{parent} {me} Ss /usr/bin/tee\n"

        def run(command, **kwargs):
            if command[0] == "ps":
                return subprocess.CompletedProcess(command, 0, listed, "")
            return subprocess.CompletedProcess(command, 0, records.encode(), b"")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(inventory.sys, "platform", "darwin"))
            stack.enter_context(mock.patch.object(inventory.subprocess, "run", run))
            for name, replacement in (("listdir", listdir), ("lstat", lstat)):
                if replacement:
                    stack.enter_context(mock.patch.object(inventory.os, name, replacement))
            return inventory.posix_probe([str(p) for p in paths])

    for label, record, gap in (
            ("its descriptor table", "ferr\nnFD info error: Operation not permitted\n", True),
            ("its fileport table", "ferr\nnFILEPORT info error: Operation not permitted\n", True),
            ("its working directory", "fcwd\nncwd|rtd info error: Permission denied\n", True),
            ("its mapped regions", "ftxt\nnregion info error: Operation not permitted\n", True),
            ("its threads' directories", "ftwd\nnthread info error: Operation not permitted\n", True),
            ("a descriptor of a type lsof does not know", "f5\nnunknown file type: 99\n", True),
            ("its descriptor table, the process gone", "ferr\nnFD info error: No such process\n", False)):
        found = probe(f"p{parent}\n{benign}{record}", [top])
        ctx.equal(f"when lsof could not read {label}, the process is {'a gap' if gap else 'no gap'}",
                  (parent in {g["pid"] for g in found["gaps"]}, found["complete"]), (gap, not gap))

    late = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        found = probe(f"p{parent}\n{benign}p{late.pid}\nf3\nnno more information\n", [top])
    finally:
        late.kill()
        late.wait()
    ctx.equal("a process that started after ps, whose vnode lsof could not query, is a gap",
              (late.pid in {g["pid"] for g in found["gaps"]}, found["complete"]), (True, False))

    swap = base / "probe-swap"
    for name in ("a", "b"):
        (swap / name).mkdir(parents=True, exist_ok=True)
    first, second = swap / "a" / "one.bin", swap / "a" / "two.bin"
    first.write_bytes(b"one\n")
    second.write_bytes(b"two\n")
    info = os.stat(first)
    real_lstat, swapped = os.lstat, []

    def swapping(path, *args, **kwargs):  # once the first of the two is read, they trade names
        result = real_lstat(path, *args, **kwargs)
        if not swapped and Path(path) in (first, second):
            swapped.append(path)
            os.rename(first, swap / "trading.bin")
            os.rename(second, first)
            os.rename(swap / "trading.bin", second)
        return result
    found = probe(f"p{parent}\nf3\ntREG\nD{info.st_dev:#x}\ni{info.st_ino}\nn/renamed/one.bin\n",
                  [swap], lstat=swapping)
    ctx.equal("two entries that trade names while the probe walks the target leave it incomplete",
              found["complete"], False)

    changing, still = base / "probe-changing", base / "probe-still"
    for directory in (changing, still):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "kept.bin").write_bytes(b"kept\n")
    real_listdir, touched = os.listdir, []

    def appearing(path):  # once the changing target is listed, a .DS_Store appears in it
        names = real_listdir(path)
        if Path(path) == changing and not touched:
            touched.append(path)
            (changing / ".DS_Store").write_bytes(b"\0")
        return names
    units = [{"path": str(path), "classification": "reclaimable", "reasons": []} for path in (changing, still)]
    seen = []
    inventory.mark_open(units, lambda paths: seen.append(probe(f"p{parent}\n{benign}", paths, listdir=appearing))
                        or seen[-1])
    ctx.equal("a target that changed during the walk needs review, and the other target of the probe does not",
              [u["classification"] for u in units], ["needs_review", "reclaimable"])
    ctx.equal("the probe names the target that changed, and why, and fails nothing else",
              (seen[0].get("incomplete_paths"), seen[0]["failures"], seen[0].get("incomplete_reasons")),
              ([str(changing)], [], {str(changing): f"entries below {changing} changed while the probe walked it"}))

    unreadable = base / "probe-unreadable"
    (unreadable / "locked").mkdir(parents=True, exist_ok=True)

    def refusing(path):
        if Path(path) == unreadable / "locked":
            raise PermissionError(13, "Permission denied", str(path))
        return real_listdir(path)
    units = [{"path": str(path), "classification": "reclaimable", "reasons": []} for path in (unreadable, still)]
    inventory.mark_open(units, lambda paths: probe(f"p{parent}\n{benign}", paths, listdir=refusing))
    ctx.equal("a target the probe cannot walk needs review, and the other target of the probe does not",
              [u["classification"] for u in units], ["needs_review", "reclaimable"])
    found = probe(f"p{parent}\n{benign}", [unreadable, still], listdir=refusing)
    ctx.equal("the probe names the target it could not walk, and why, and fails nothing else",
              (found.get("incomplete_paths"), found["failures"], found.get("incomplete_reasons")),
              ([str(unreadable)], [], {str(unreadable): f"cannot read every entry below {unreadable}"}))


def cross_target_and_stub_tests(ctx, inventory, base):
    """A held file that moves from one target into another while the probe runs must not leave the first
    target looking free, so every target is walked before any is checked again. Incompleteness only stops
    one target when the probe names it: a result that is incomplete for no stated reason, or whose
    Windows count disagrees with the paths it names, stops every target. An empty file on a volume that
    makes up its inode number is the same file under a new number, not a change, and lsof's number for it
    still finds it. ps listing a late process as a zombie, or failing to run again, never costs the probe
    what it already saw. Paths compare as text, whether a caller gives str or Path."""
    if os.name == "nt":
        return  # the POSIX probe never runs on Windows
    me, parent = os.getuid(), os.getppid()
    benign = "f3\ntCHR\nD0x2\ni9\nn/dev/null\n"

    def probe(records, paths, listdir=None, lstat=None, again=None):
        def run(command, **kwargs):
            if command[0] == "ps" and "-p" in command:
                if isinstance(again, BaseException):
                    raise again
                return subprocess.CompletedProcess(command, 0, again or "", "")
            if command[0] == "ps":
                return subprocess.CompletedProcess(command, 0, f"{parent} {me} Ss /usr/bin/tee\n", "")
            return subprocess.CompletedProcess(command, 0, records.encode(), b"")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(inventory.sys, "platform", "darwin"))
            stack.enter_context(mock.patch.object(inventory.subprocess, "run", run))
            for name, replacement in (("listdir", listdir), ("lstat", lstat)):
                if replacement:
                    stack.enter_context(mock.patch.object(inventory.os, name, replacement))
            return inventory.posix_probe([str(path) for path in paths])

    real_listdir, real_lstat = os.listdir, os.lstat
    for when in ("after", "before"):
        first, second = base / f"probe-cross-{when}" / "first", base / f"probe-cross-{when}" / "second"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        held = second / "held.bin"
        held.write_bytes(b"held\n")
        info = os.stat(held)
        moved = []

        def move():
            if not moved:
                moved.append(True)
                os.rename(held, first / held.name)

        def listing(path, second=second, move=move, when=when):
            names = real_listdir(path)
            if Path(path) == second and when == "after":
                move()
            return names

        def reading(path, *args, second=second, move=move, when=when, **kwargs):
            if Path(path) == second and when == "before":
                move()
            return real_lstat(path, *args, **kwargs)
        record = f"p{parent}\nf3\ntREG\nD{info.st_dev:#x}\ni{info.st_ino}\nn/elsewhere/held.bin\n"
        units = [{"path": str(path), "classification": "reclaimable", "reasons": []} for path in (first, second)]
        inventory.mark_open(units, lambda paths, record=record, listing=listing, reading=reading:
                            probe(record, paths, listdir=listing, lstat=reading))
        ctx.check(f"a held file moved into the first target {when} the second target's listing never leaves "
                  "the first target free", units[0]["classification"] != "reclaimable")

    target = base / "probe-stub"
    target.mkdir(parents=True, exist_ok=True)
    for label, result, stopped in (
            ("incomplete with no reason", {"held": {}, "complete": False, "gaps": []}, True),
            ("a Windows count that disagrees with the paths named",
             {"held": {}, "complete": False, "gaps": 1, "incomplete_paths": []}, True),
            ("a Windows count that matches the paths named",
             {"held": {}, "complete": False, "gaps": 1, "incomplete_paths": [str(target)]}, False),
            ("a POSIX result naming the path",
             {"held": {}, "complete": False, "gaps": [], "failures": [], "incomplete_paths": [str(target)]}, False)):
        units = [{"path": str(target), "classification": "reclaimable", "reasons": []}]
        inventory.mark_open(units, lambda paths, result=result: result)
        ctx.equal(f"a probe result {label} {'stops every target' if stopped else 'stops the named target alone'}",
                  (bool(inventory.unaccepted(result, None)), units[0]["classification"]), (stopped, "needs_review"))

    empty_top = base / "probe-empty"
    empty_top.mkdir(parents=True, exist_ok=True)
    empty = empty_top / "empty.bin"
    empty.write_bytes(b"")
    reads = []

    def renumbering(path, *args, **kwargs):  # exFAT gives an empty file a new number on a later read
        info = real_lstat(path, *args, **kwargs)
        if Path(path) != empty:
            return info
        reads.append(path)
        fields = list(info[:10])
        fields[1] = info.st_ino + len(reads) - 1
        return os.stat_result(fields)
    with mock.patch.object(inventory, "made_up_inodes", lambda device, path: True):
        renumbered = os.stat(empty).st_ino + 1
        found = probe(f"p{parent}\nf3\ntREG\nD{os.stat(empty).st_dev:#x}\ni{renumbered}\nn/elsewhere/empty.bin\n",
                      [empty_top], lstat=renumbering)
    ctx.equal("an empty file renumbered by its volume is no change, and lsof's later number still holds it",
              (found["complete"], str(empty_top) in found["held"]), (True, True))

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    for _ in range(100):  # until it has exited, unreaped: a zombie
        time.sleep(0.05)
        if subprocess.run(["ps", "-o", "stat=", "-p", str(child.pid)], capture_output=True, text=True).stdout.startswith("Z"):
            break
    try:
        late = f"p{parent}\n{benign}p{child.pid}\nf5\nnno more information\n"
        zombie = probe(late, [target], again=f"{child.pid} {me} Z /usr/bin/child\n")
        failed = probe(f"p{parent}\nf3\ntREG\nD{os.stat(target).st_dev:#x}\ni{os.stat(target).st_ino}\n"
                       f"n/elsewhere/target\np{child.pid}\nf5\nnno more information\n",
                       [target], again=BlockingIOError(35, "Resource temporarily unavailable"))
    finally:
        child.wait()
    ctx.equal("a late process ps now lists as a zombie is no gap",
              ([g["pid"] for g in zombie["gaps"]], zombie["complete"]), ([], True))
    ctx.equal("a second ps that cannot run keeps what the probe saw, and the late process is a gap",
              (str(target) in failed["held"], [(g["pid"], g["uid"]) for g in failed["gaps"]], failed["failures"]),
              (True, [(child.pid, None)], []))

    locked = base / "probe-path-types"
    (locked / "inner").mkdir(parents=True, exist_ok=True)

    def refusing(path):
        if Path(path) == locked / "inner":
            raise PermissionError(13, "Permission denied", str(path))
        return real_listdir(path)
    units = [{"path": locked, "classification": "reclaimable", "reasons": []}]
    inventory.mark_open(units, lambda paths: probe(f"p{parent}\n{benign}", paths, listdir=refusing))
    ctx.equal("a unit whose path is a Path is stopped by the probe's text path", units[0]["classification"],
              "needs_review")


def reclassified_group_tests(ctx, inventory, base):
    """A loose group is built from its members as they were classified: a member that changed by the time
    the group is measured is classified again, and the group goes to review."""
    repo = small_repo(base / "regroup")
    for name in ("._note", "._other"):
        (repo / ".cache").mkdir(exist_ok=True)
        (repo / ".cache" / name).write_bytes(inventory.APPLEDOUBLE_MAGIC + b"\0" * 60)

    def swapping(paths):  # runs after classification and before grouping: ._note becomes a hand-written note
        if any(Path(p).name == "._note" for p in paths):
            (repo / ".cache/._note.new").write_bytes(b"a note somebody wrote by hand\n")
            os.replace(repo / ".cache/._note.new", repo / ".cache/._note")
        return quiet(paths)

    def group(probe):
        units = inventory.scan([{"path": str(repo), "kind": "git-repo"}], probe=probe)
        return next(u for u in units if u.get("members"))
    ctx.equal("a loose group nobody changed stays reclaimable", group(quiet)["classification"], "reclaimable")
    changed = group(swapping)
    ctx.check("a loose group whose member changed after it was classified goes to review, the member named",
              changed["classification"] == "needs_review" and "changed_since_classified" in changed["reasons"]
              and changed.get("changed_members") == ["._note"])


def latest_package_tests(ctx, inventory, base):
    """Each latest candidate must lie inside its repository and hold the bytes its index states; otherwise
    the latest is unknown and the repository stands whole."""
    repo = small_repo(base / "latest-packages")
    package = repo / "artifacts/ci/local-pr/run/host.zip"
    package.parent.mkdir(parents=True)
    package.write_bytes(b"package" * 100)
    index = repo / "artifacts/CORE-039/run/verified-candidates.json"
    index.parent.mkdir(parents=True)
    digest = hashlib.sha256(package.read_bytes()).hexdigest()

    def latest(path, stated):
        body = json.dumps({"candidates": [{"path": str(path), "sha256": stated}]}).encode()
        index.write_bytes(body)
        return inventory.latest_candidates(repo, f"候選 `artifacts/CORE-039/run/verified-candidates.json` "
                                                 f"SHA-256 `{hashlib.sha256(body).hexdigest()}`。\n")
    ctx.equal("a candidate inside its repository holding the stated bytes is the latest", latest(package, digest),
              [package])
    ctx.equal("a candidate named by an old checkout's absolute path leaves the latest unknown",
              latest(base / "old-checkout/artifacts/ci/local-pr/run/host.zip", digest), None)
    ctx.equal("a candidate whose bytes differ from its stated digest leaves the latest unknown",
              latest(package, hashlib.sha256(b"another package").hexdigest()), None)
    ctx.equal("a candidate that is gone leaves the latest unknown",
              latest(repo / "artifacts/ci/local-pr/run/gone.zip", digest), None)


def ledger_fixture(ctx, root, base):
    path = base / "ledger.json"

    def ledger(*args):
        return subprocess.run([sys.executable, str(root / "ci/v4/ledger.py"), "--file", str(path), *args],
                              capture_output=True, text=True, timeout=120)

    ctx.equal("ledger initialises", ledger("init").returncode, 0)
    ctx.check("ledger refuses a credential-named key", ledger("set", "environment", "api_key=DEMO").returncode != 0)
    ctx.check("ledger refuses a bare digest in free text", ledger("set", "CORE-059", "notes=" + "a" * 64).returncode != 0)
    ctx.check("ledger refuses an unknown card field", ledger("set", "CORE-059", "colour=blue").returncode != 0)
    ctx.check("ledger refuses a URI carrying a password",
              ledger("set", "CORE-059", "notes=postgresql://fixture:DEMO_ONLY@db.invalid/test").returncode != 0)
    ctx.check("ledger refuses a URI with a password and an empty user name",
              ledger("set", "CORE-059", "notes=redis://:DEMO_ONLY@localhost/0").returncode != 0)
    ctx.check("ledger refuses a commit that is not a SHA", ledger("set", "CORE-059", "commit=not-a-commit").returncode != 0)
    ctx.check("ledger refuses an unknown status", ledger("set", "CORE-059", "status=finished").returncode != 0)
    ctx.equal("ledger accepts an ordinary long name",
              ledger("set", "CORE-059", "notes=implementation-progress-candidate-receipt-manifest").returncode, 0)
    ctx.equal("ledger accepts a commit digest",
              ledger("set", "CORE-059", "commit=" + "b" * 40).returncode, 0)
    cards = ["CORE-060", "CORE-061", "CORE-062", "EXT-071", "DESK-001", "CORE-063"]
    with ThreadPoolExecutor(len(cards)) as pool:
        codes = list(pool.map(lambda card: ledger("set", card, "notes=concurrent").returncode, cards))
    data = json.loads(path.read_text(encoding="utf-8"))
    ctx.check("concurrent ledger writers all land",
              codes == [0] * len(cards) and all("concurrent" in data["cards"][c]["notes"] for c in cards))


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
    problems = inventory.check_lock(lock, pins, manifest)
    ctx.equal("source lock agrees with the taskbook pins", problems, [])
    ctx.equal("real extension history names its duplicate increment", history["EXT"]["duplicate_increments"],
              ["EXT-028"])
    ctx.equal("real core history has no duplicate increment", history["CORE"]["duplicate_increments"], [])
    for name, change in (("without a source bundle", lambda l: l.pop("source_bundle")),
                         ("with an empty source bundle",
                          lambda l: l.update(source_bundle={"files": 0, "missing": [], "mismatched": []}))):
        tampered = json.loads(json.dumps(lock))
        change(tampered)
        ctx.check("source lock is refused " + name, inventory.check_lock(tampered, pins, manifest) != [])
    for key, wrong in (("repository", "other/project"), ("intervening_commits", 999)):
        tampered = json.loads(json.dumps(lock))
        tampered["oracle"][key] = wrong
        ctx.check("source lock rejects a wrong oracle " + key, inventory.check_lock(tampered, pins, manifest) != [])
    return manifest, history, lock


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


def empty_inode_tests(ctx, inventory, base):
    """A fingerprint counts an empty file without the inode number a volume makes up for it, as macOS's
    exFAT does, and with its inode everywhere else; a file with bytes always counts with it."""
    tree = base / "empty-inode"
    tree.mkdir(parents=True)
    (tree / "empty.log").write_bytes(b"")
    (tree / "full.log").write_bytes(b"bytes")
    for made_up, says in ((True, "on a volume that makes up an empty file's inode number, a new number leaves "
                                 "the fingerprint as it was"),
                          (False, "on a volume with real inode numbers, an empty file under another number is "
                                  "another file")):
        with recycled_empty_inodes(inventory, made_up=made_up, recycled=False):
            planned = inventory.fingerprint(inventory.measure([tree]))
        with recycled_empty_inodes(inventory, made_up=made_up):
            recycled = inventory.fingerprint(inventory.measure([tree]))
        ctx.check(says, (recycled == planned) is made_up)
    before = inventory.fingerprint(inventory.measure([tree]))
    ctx.check("this host reads its own temporary volume's inode numbers as real",
              not inventory.made_up_inodes(os.lstat(tree).st_dev, tree) or sys.platform == "darwin")
    full, spare = tree / "full.log", tree / "full.tmp"
    info = full.stat()
    spare.write_bytes(b"bytes")
    os.replace(spare, full)
    os.utime(full, ns=(info.st_atime_ns, info.st_mtime_ns))
    ctx.check("a file with bytes saved over by another of the same size and mtime still changes the fingerprint",
              inventory.fingerprint(inventory.measure([tree])) != before)


def probe_name_tests(ctx, inventory, base):
    """A process whose open file lies at or below a target by the name the probe reads holds that target even
    when the device and inode it reports are no longer the file's, as when exFAT made up another number
    after the writer reopened it. A name can only add a hold, never clear one."""
    if os.name == "nt":
        return  # the Windows probe tries an exclusive open of each file and reads no names
    target = base / "probe-name"
    target.mkdir(parents=True)
    (target / "out.log").write_bytes(b"")
    stale = (os.lstat(target).st_dev, 1)
    opened = {(str(target / "out.log"), stale)}
    source = "darwin_processes" if sys.platform == "darwin" else "linux_processes"
    with mock.patch.object(inventory, source, lambda *a: ([], set(), opened, [])):
        found = inventory.posix_probe([target])
    ctx.check("a file a process holds by a name below the target holds it, whatever inode the probe read",
              target in found["held"] or str(target) in found["held"])
    with mock.patch.object(inventory, source, lambda *a: ([], set(), {(str(base / "elsewhere.log"), stale)}, [])):
        found = inventory.posix_probe([target])
    ctx.check("a name outside every target holds nothing", not found["held"])
    # two names of one file, each under its own target: the file open by either name holds both targets
    first, second = base / "probe-link-a", base / "probe-link-b"
    first.mkdir()
    second.mkdir()
    (first / "a.log").write_bytes(b"x")
    os.link(first / "a.log", second / "b.log")
    info = os.lstat(second / "b.log")
    with mock.patch.object(inventory, source,
                           lambda *a: ([], set(), {(str(second / "b.log"), (info.st_dev, info.st_ino))}, [])):
        found = inventory.posix_probe([first, second])
    held = {Path(p).name for p in found["held"]}
    ctx.check("a file open under one of its names holds every target that names it", held == {first.name, second.name})


def lsof_name_tests(ctx, inventory, base):
    """A file a process holds under a target counts by the name lsof prints for it, however lsof spells
    the target: raw under a UTF-8 locale, its non-ASCII bytes as \\xNN under C, a backslash doubled, a
    control byte as ^X or \\n, a caret of the name itself left as it is. A name ends only at a newline."""
    if os.name == "nt":
        return  # the Windows probe reads no names
    cases = [("line\u2028sep", "line\u2028sep", "a line separator lsof prints raw"),
             ("line\u2028sep", "line\\xe2\\x80\\xa8sep", "a line separator lsof escaped under C"),
             ("^A\x7f", "^A\\x7f", "a literal caret beside a DEL lsof escaped"),
             ("p\\q", "p\\\\q", "a backslash lsof doubled"),
             ("c\x01d", "c^Ad", "a control byte lsof printed as ^A")]
    listing = "1 501 S python3\n"
    for index, (real, printed, label) in enumerate(cases):
        target = base / "lsof-name" / str(index) / real
        target.mkdir(parents=True)
        printed_name = str(target.parent / printed) + "/out.log"
        output = f"p1\nf3\ntREG\nD0x1\ni2\nn{printed_name}\n".encode("utf-8", errors="surrogateescape")

        def run(command, **kwargs):  # ps answers in text, lsof in bytes
            return subprocess.CompletedProcess(command, 0, stdout=output if command[0] == "lsof" else listing)
        with mock.patch.object(inventory.subprocess, "run", run):
            processes, inspected, opened, failures = inventory.darwin_processes()
        ctx.check(f"lsof's name with {label} reaches the probe whole", printed_name in {n for n, _ in opened})
        with mock.patch.object(inventory, "darwin_processes", lambda *a: (processes, inspected, opened, failures)), \
                mock.patch.object(inventory.sys, "platform", "darwin"):
            found = inventory.posix_probe([target])
        ctx.check(f"a file below a target named with {label} holds it, whatever inode lsof read", bool(found["held"]))
    if sys.platform != "darwin":
        return
    # the real lsof on this Mac, with every inode match taken away as when exFAT made up new numbers
    odd = base / "lsof-real" / "項目 a\u2028b ^A\x7f p\\q z\u0085w"
    odd.mkdir(parents=True)
    with open(odd / "out.log", "wb") as held_open:
        held_open.write(b"x")
        held_open.flush()
        with mock.patch.object(inventory, "identities", lambda paths: ({}, {})):
            found = inventory.posix_probe([odd])
    ctx.check("this Mac's lsof name for a file below a target with odd characters holds it by name alone",
              bool(found["held"]))


def volume_cache_tests(ctx, inventory, base):
    """A volume type that could not be read is never remembered for the device: once a later path on it
    reads, the device counts as what it is."""
    device = -424242  # no real device has it
    inventory.VOLUME_TYPES.pop(device, None)
    answers = {"missing": None, "present": b"exfat"}
    with mock.patch.object(inventory, "volume_type", lambda path, *rest: answers[Path(path).name]), \
            mock.patch.object(inventory.sys, "platform", "darwin"):
        first = inventory.made_up_inodes(device, base / "missing")
        second = inventory.made_up_inodes(device, base / "present")
    inventory.VOLUME_TYPES.pop(device, None)
    ctx.check("a vanished path's unread volume type leaves the device to the next path that reads",
              first is False and second is True)


def run(ctx):
    sys.path.insert(0, str(ctx.root / "ci"))
    try:
        from v4 import intake_main
        intake_main.verify_book(ctx.root / "docs/taskbook/main")
        ctx.equal("main intake uses the approved upstream revision",
                  intake_main.PINS["Yuki"], "704dd0bb48d25cd2997aa7cb1deb61aa456221d8")
    finally:
        sys.path.pop(0)
    inventory = load(ctx.root)
    fixture_result = fixture(ctx, inventory, ctx.working / "fixture")
    source_identity_readonly(ctx, ctx.root, ctx.working / "fixture")
    historical_fixture(ctx, inventory)
    pure_fixture(ctx, inventory, ctx.working / "fixture")
    latest_tests(ctx, inventory, ctx.working / "fixture")
    latest_index_tests(ctx, inventory, ctx.working / "fixture")
    evidence_plan_tests(ctx, inventory, ctx.working / "fixture")
    digest_tests(ctx, inventory, ctx.working / "fixture")
    receipt_parser_tests(ctx, inventory, ctx.working / "fixture")
    probe_tests(ctx, inventory, ctx.working / "fixture")
    probe_evidence_tests(ctx, inventory, ctx.working / "fixture")
    output_tests(ctx, inventory, ctx.working / "fixture")
    cache_tag_tests(ctx, inventory, ctx.working / "fixture")
    nested_root_tests(ctx, inventory, ctx.working / "fixture")
    special_file_tests(ctx, inventory, ctx.working / "fixture")
    held_identity_tests(ctx, inventory, ctx.working / "fixture")
    unseen_record_tests(ctx, inventory, ctx.working / "fixture")
    probe_error_and_swap_tests(ctx, inventory, ctx.working / "fixture")
    cross_target_and_stub_tests(ctx, inventory, ctx.working / "fixture")
    reclassified_group_tests(ctx, inventory, ctx.working / "fixture")
    latest_package_tests(ctx, inventory, ctx.working / "fixture")
    empty_inode_tests(ctx, inventory, ctx.working / "fixture")
    probe_name_tests(ctx, inventory, ctx.working / "fixture")
    lsof_name_tests(ctx, inventory, ctx.working / "fixture")
    volume_cache_tests(ctx, inventory, ctx.working / "fixture")
    ledger_fixture(ctx, ctx.root, ctx.working / "fixture")
    manifest, history, lock = real_sources(ctx, inventory, ctx.root)
    host = inventory.host_name()
    started = time.monotonic()
    roots = inventory.host_roots(host)
    if host == "macos":
        repos = [r for r in roots if r["kind"] == "git-repo"]
        ctx.check("the Mac roots are this workspace's three repositories, also from a worktree",
                  len(repos) == 3 and all((Path(r["path"]) / ".git").exists() for r in repos))
    units = inventory.scan(roots)
    plan = inventory.plan(units)
    ctx.check("host inventory classified every unit",
              all(u["classification"] in {"reclaimable", "keep", "needs_review"} for u in units))
    ctx.check("protected roots are never reclaimable",
              not any(u["kind"] == "protected" and u["classification"] == "reclaimable" for u in units))
    ctx.equal("host plan is a dry run", (plan["dry_run"], plan["deleted_bytes"]), (True, 0))
    held = {norm(u["path"]) for u in units if u["classification"] != "reclaimable"}
    held |= {norm(Path(r["path"])) for r in roots if r["kind"] in ("protected", "toolchain")}
    covering = held | {parent for path in held for parent in path.parents}
    reclaim = {t for a in plan["actions"] if a["action"] not in ("keep", "review") for t in targets(a)}
    ctx.check("host plan reclaims no kept or unreviewed path, nor a directory holding one",
              not reclaim & covering)
    public = inventory.summary(units, plan)
    ctx.equal("summary totals match the plan", public["totals"], plan["totals"])
    # The evidence is published: every host path is written relative to the workspace or home.
    places = [("{workspace}", inventory.workspace()), ("{home}", Path.home())]
    evidence = {"fixture-results.json": fixture_result, "manifest-check.json": manifest,
                "historical-card-ledger.json": history, "source-lock.json": lock,
                "cleanup-plan.json": inventory.evidence_plan(plan, places), "inventory-summary.json": public,
                "inventory-before.json": inventory.published(
                    {"host": host, "scan_seconds": round(time.monotonic() - started, 3),
                     "totals": inventory.totals(units), "units": units}, places)}
    private = {form for _, place in places for form in (str(place), place.as_posix())}
    for name, value in evidence.items():
        ctx.check(name + " names no home or workspace path",
                  not any(place in text for text in strings(value) for place in private))
        if name != "inventory-before.json":  # the runner writes the case's result under that name
            ctx.write(name, value)
    return evidence["inventory-before.json"]


def strings(value):
    """Every string in a JSON value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
