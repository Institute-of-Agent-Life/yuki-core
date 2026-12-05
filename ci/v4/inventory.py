"""Phase 0 read-only inventory of build output, caches, worktrees and receipts.

Nothing here deletes, moves or rewrites a file. scan() measures and classifies;
plan() turns the classification into a dry-run cleanup plan for CORE-060/EXT-071/
DESK-001 to execute after a hash recheck.

python ci/v4/inventory.py lock     # rewrite baseline/v4/source-lock.json from live pins
"""

import datetime
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
H_BYTES = 3 * 1024 ** 3
SHA40 = re.compile(r"^[0-9a-f]{40}$")
# Ignored directories that hold many independent units; each child is judged alone.
CONTAINERS = {"artifacts", "artifacts/ci", "artifacts/ci/local-pr", ".cache", ".cache/worktrees",
              ".cache/local-ci-checkouts", ".ci-transfer"}
REGENERABLE_TOPS = {".cache", ".ci-transfer", "target", "release"}
# Directory names that are always regenerable, wherever they sit.
REGENERABLE_NAMES = {"node_modules": "build-output", "dist": "build-output", "__pycache__": "cache",
                     ".pytest_cache": "cache", ".ruff_cache": "cache", ".mypy_cache": "cache", ".venv": "cache"}
# Loose files of these kinds are reported per directory, not one by one.
LOOSE = {"appledouble": "._*", "cache": "*"}
CI_ZIP = re.compile(r"^(CORE|EXT|DESK)-\d{3}-[0-9a-f]{12}-[0-9a-f]{8}(-artifacts)?\.zip$")


def git(cwd, *args):
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True)
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else None


def is_link(path):
    return path.is_symlink() or os.path.isjunction(path)


def measure(paths):
    """(logical, allocated, files, unreadable) over paths, without following links."""
    logical = allocated = files = 0
    unreadable = False
    stack = list(paths)
    while stack:
        current = stack.pop()
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            unreadable = True
            continue
        if is_link(current):
            continue
        if stat.S_ISDIR(info.st_mode):
            try:
                stack.extend(Path(entry.path) for entry in os.scandir(current))
            except OSError:
                unreadable = True
            continue
        files += 1
        logical += info.st_size
        blocks = getattr(info, "st_blocks", None)
        allocated += blocks * 512 if blocks is not None else -(-info.st_size // 4096) * 4096
    return logical, allocated, files, unreadable


def unit(path, kind, classification, reasons=(), paths=None, **extra):
    logical, allocated, files, unreadable = measure([path] if paths is None else paths)
    reasons = list(reasons)
    if unreadable:
        reasons.append("unreadable")
        classification = "needs_review" if classification == "reclaimable" else classification
    return {"path": str(path), "kind": kind, "classification": classification, "reasons": reasons,
            "logical_bytes": logical, "allocated_bytes": allocated, "bytes": max(logical, allocated),
            "files": files, "open_handles": [], "preserve": [], **extra}


RECEIPT_PATH = re.compile(r"(?:\.\./)?(artifacts/[^\s`)\]'\"，。、]+)")
# Only a hash introduced right after the path belongs to it, as in "`path`，SHA-256 `x`"
# or "`a-{mac,linux}` SHA-256 分別為 `x`、`y`". A hash in a later sentence describes something else.
RECEIPT_SHA = re.compile(r"[`)\]]*[，,]?\s*SHA-?256\s*(?:分別為|分別是|為)?\s*((?:`[0-9a-f]{64}`\s*[、,，和及與]?\s*)+)")


def receipt_refs(text):
    """artifacts/... paths named in a progress document, with the SHA-256 stated for each, if any."""
    refs = {}
    for match in RECEIPT_PATH.finditer(text):
        raw = match.group(1).rstrip("/")
        brace = re.search(r"\{([^}]*)\}", raw)
        names = [raw[:brace.start()] + option + raw[brace.end():] for option in brace.group(1).split(",")] \
            if brace else [raw]
        follow = RECEIPT_SHA.match(text, match.end())
        shas = re.findall(r"[0-9a-f]{64}", follow.group(1)) if follow else []
        for position, name in enumerate(names):
            if refs.get(name) is None:
                refs[name] = shas[position] if position < len(shas) else None
    return refs


def worktrees(repo):
    listing = git(repo, "worktree", "list", "--porcelain") or ""
    result, current = [], {}
    for line in listing.splitlines() + [""]:
        if not line:
            if current:
                result.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value or True
    main = Path(repo).resolve()
    return [w for w in result if Path(w["worktree"]).resolve() != main]


def git_checkout_unit(path, kind, integration_refs):
    status = git(path, "status", "--porcelain", "--untracked-files=normal")
    if status is None:
        return unit(path, kind, "needs_review", ["git_status_failed"])
    lines = status.splitlines()
    reasons = []
    if any(not line.startswith("??") for line in lines):
        reasons.append("dirty")
    if any(line.startswith("??") for line in lines):
        reasons.append("untracked")
    head = (git(path, "rev-parse", "--verify", "HEAD") or "").strip()
    contained = git(path, "for-each-ref", "--contains", head, "--count=1", "--format=%(refname)",
                    *integration_refs) if head else None
    if not (contained or "").strip():
        reasons.append("unmerged")
    # A worktree shares its repository's stash; only an independent clone owns one.
    if kind == "clone" and (git(path, "stash", "list") or "").strip():
        reasons.append("stash")
    return unit(path, kind, "keep" if reasons else "reclaimable", reasons,
                head=head or None, status_sample=lines[:10])


def leaf(path, rel, in_repo):
    name = path.name
    top = rel.split("/")[0]
    if is_link(path):
        return unit(path, "link", "needs_review", ["link"] if path.exists() else ["broken_link"])
    if name.startswith("._"):
        return unit(path, "appledouble", "reclaimable")
    if path.is_dir() and (path / ".git").exists():
        return git_checkout_unit(path, "clone", ["refs/remotes/"])
    if in_repo and top == "artifacts":
        return unit(path, "artifacts", "reclaimable")
    if path.is_dir() and (name == "target" or (path / ".rustc_info.json").exists() or (path / "CACHEDIR.TAG").exists()):
        return unit(path, "target", "reclaimable")
    if name in REGENERABLE_NAMES:
        return unit(path, REGENERABLE_NAMES[name], "reclaimable")
    if path.is_dir() and (path / ".yuki-source.json").exists():
        return unit(path, "ci-run", "reclaimable")
    if in_repo and top in REGENERABLE_TOPS:
        return unit(path, "cache", "reclaimable")
    return unit(path, "unknown", "needs_review", ["unrecognized"])


def attach_receipts(units, repo, refs, tracked):
    """Check every receipt a progress document names, and hang it on the unit that holds it."""
    holders = {Path(u["path"]).resolve(): u for u in units if u["kind"] not in ("source", "git-metadata")}
    tracked_dirs = {name.rsplit("/", 1)[0] for name in tracked if "/" in name}
    for name, sha in sorted(refs.items()):
        target = repo / name
        if name in tracked or name in tracked_dirs:
            continue  # git holds it
        if target.is_file():
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
            record = {"repo": repo.name, "path": name, "state": "verified" if sha in (None, actual) else "mismatch",
                      "sha256": actual, "stated_sha256": sha}
        elif target.is_dir():
            record = {"repo": repo.name, "path": name, "state": "present_dir"}
        else:
            record = {"repo": repo.name, "path": name, "state": "missing", "stated_sha256": sha}
        problem = {"missing": "missing_receipt", "mismatch": "receipt_mismatch"}.get(record["state"])
        holder = next((holders[p] for p in [target.resolve(), *target.resolve().parents] if p in holders), None)
        if holder is None:
            if problem:
                missing = unit(target, "receipt", "needs_review", [problem], paths=[])
                missing["preserve"].append(record)
                units.append(missing)
            continue
        holder["preserve"].append(record)
        if problem:
            if problem not in holder["reasons"]:
                holder["reasons"].append(problem)
            if holder["classification"] == "reclaimable":
                holder["classification"] = "needs_review"


def outermost(units):
    """Drop units nested inside another unit; git lists ignored files inside untracked directories twice."""
    kept, seen = [], []
    for item in sorted(units, key=lambda u: len(Path(u["path"]).resolve().parts)):
        path = Path(item["path"]).resolve()
        if not any(parent in seen for parent in path.parents):
            kept.append(item)
            seen.append(path)
    return kept


def scan_repo(root):
    repo = Path(root["path"])
    refs = root.get("integration_refs") or ["refs/remotes/origin/"]
    tree_paths = {Path(w["worktree"]).resolve(): w for w in worktrees(repo)}
    tracked = [name for name in (git(repo, "ls-files", "-z") or "").split("\0") if name]
    units = []

    def tree_unit(path):
        w = tree_paths[path.resolve()]
        if not path.exists():
            return unit(path, "worktree", "reclaimable", ["prunable"], repo=str(repo))
        result = git_checkout_unit(path, "worktree", refs)
        result.update(repo=str(repo), branch=w.get("branch"))
        return result

    def holds_worktree(resolved):
        return any(resolved in tree.parents for tree in tree_paths)

    def expand(path, rel):
        resolved = path.resolve()
        if resolved in tree_paths:
            units.append(tree_unit(path))
        elif not is_link(path) and path.is_dir() and (rel in CONTAINERS or holds_worktree(resolved)):
            for child in sorted(path.iterdir()):
                expand(child, rel + "/" + child.name)
        else:
            units.append(leaf(path, rel, True))

    entries = iter((git(repo, "status", "--porcelain=v1", "-z", "--ignored=traditional",
                        "--untracked-files=normal") or "").split("\0"))
    for entry in entries:
        if not entry:
            continue
        code, rel = entry[:2], entry[3:].rstrip("/")
        if code[0] in "RC":
            next(entries, None)  # -z puts a rename's source path in its own field
        path = repo / rel
        if code == "!!" or (code == "??" and (path.resolve() in tree_paths or holds_worktree(path.resolve()))):
            expand(path, rel)
        elif code == "??":
            units.append(unit(path, "appledouble", "reclaimable") if path.name.startswith("._")
                         else unit(path, "untracked", "keep", ["untracked"]))
    inside = {Path(u["path"]).resolve() for u in units}
    units.extend(tree_unit(Path(w["worktree"])) for path, w in tree_paths.items() if path not in inside)
    units = outermost(units)
    units += [unit(repo / ".git", "git-metadata", "keep"),
              unit(repo, "source", "keep", paths=[repo / name for name in tracked])]
    attach_receipts(units, repo, root.get("receipts") or {}, set(tracked))
    return units


def scan_plain(root):
    base = Path(root["path"])
    return [leaf(child, child.name, False) for child in sorted(base.iterdir())]


def group_loose(units):
    """Fold idle loose files (AppleDouble sidecars, cache logs) into one unit per directory."""
    groups, rest = {}, []
    for item in units:
        path = Path(item["path"])
        if item["kind"] in LOOSE and item["classification"] == "reclaimable" and path.is_file():
            groups.setdefault((str(path.parent), item["kind"]), []).append(item)
        else:
            rest.append(item)
    for (parent, kind), members in sorted(groups.items()):
        merged = unit(Path(parent) / LOOSE[kind], kind, "reclaimable", paths=[], loose_files=len(members))
        for key in ("logical_bytes", "allocated_bytes", "bytes", "files"):
            merged[key] = sum(member[key] for member in members)
        rest.append(merged)
    return rest


def scan(roots):
    units = []
    for root in roots:
        path = Path(root["path"])
        kind = root["kind"]
        if not path.exists():
            units.append(unit(path, kind, "keep", ["absent"]))
        elif kind == "protected":
            units.append(unit(path, "protected", "keep", [root.get("reason", "protected")]))
        elif kind == "toolchain":
            units.append(unit(path, "toolchain", "keep"))
        elif kind == "ci-zips":
            units.extend(unit(child, "ci-transfer-zip", "reclaimable") for child in sorted(path.iterdir())
                         if child.is_file() and CI_ZIP.match(child.name))
        elif kind == "git-repo" and (path / ".git").exists():
            units.extend(scan_repo(root))
        else:
            units.extend(scan_plain(root))
    mark_open(units)
    return group_loose(units)


def open_paths_posix(roots):
    paths = set()
    if sys.platform == "darwin":
        output = subprocess.run(["lsof", "-n", "-P", "-w", "-F", "n"], capture_output=True).stdout
        for line in output.decode("utf-8", errors="replace").splitlines():
            if line.startswith("n/"):
                paths.add(line[1:])
        return paths
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        for name in ["cwd"] + [f"fd/{fd}" for fd in _listdir(f"/proc/{pid}/fd")]:
            try:
                paths.add(os.readlink(f"/proc/{pid}/{name}"))
            except OSError:
                pass
    return paths


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def windows_in_use(path):
    """Files under path that another process holds open: an exclusive open fails with a sharing violation."""
    import ctypes
    from ctypes import wintypes
    create = ctypes.windll.kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    close = ctypes.windll.kernel32.CloseHandle
    invalid = wintypes.HANDLE(-1).value
    held = []
    for directory, _, files in os.walk(path):
        for name in files:
            full = os.path.join(directory, name)
            handle = create(full, 0x80000000, 0, None, 3, 0x80, None)  # GENERIC_READ, no sharing, OPEN_EXISTING
            if handle == invalid:
                if ctypes.GetLastError() == 32:  # ERROR_SHARING_VIOLATION
                    held.append(full)
            else:
                close(handle)
    return held


def mark_open(units):
    if os.name == "nt":
        for item in units:
            if item["classification"] == "reclaimable" and Path(item["path"]).exists():
                item["open_handles"] = windows_in_use(item["path"])[:20]
    else:
        index = {str(Path(item["path"]).resolve()): item for item in units}
        for opened in open_paths_posix(index):
            probe = Path(opened)
            for candidate in [probe, *probe.parents]:
                item = index.get(str(candidate))
                if item is not None:
                    if len(item["open_handles"]) < 20:
                        item["open_handles"].append(opened)
                    break
    for item in units:
        if item["open_handles"] and item["classification"] == "reclaimable":
            item["classification"] = "keep"
            item["reasons"].append("in_use")


def plan(units):
    actions = []
    for item in units:
        if item["classification"] == "keep":
            action = "keep"
        elif item["classification"] == "needs_review":
            action = "review"
        elif item["kind"] == "worktree":
            action = "git worktree prune" if "prunable" in item["reasons"] else "git worktree remove"
        elif item["preserve"]:
            action = "extract-preserved-then-delete"
        else:
            action = "delete"
        actions.append({"path": item["path"], "kind": item["kind"], "action": action, "bytes": item["bytes"],
                        "reasons": item["reasons"], "preserve": item["preserve"]})
    sums = totals(units)
    return {"format": 1, "dry_run": True, "deleted_bytes": 0, "h_bytes": H_BYTES,
            "precondition": "re-hash each path and preserved receipt immediately before acting; skip on any change",
            "totals": sums, "projected_after_bytes": sums["keep"] + sums["needs_review"],
            "blockers": [a for a in actions if a["action"] == "review"], "actions": actions}


def totals(units):
    result = {"reclaimable": 0, "keep": 0, "needs_review": 0, "by_kind": {}, "units": len(units)}
    for item in units:
        result[item["classification"]] += item["bytes"]
        result["by_kind"][item["kind"]] = result["by_kind"].get(item["kind"], 0) + item["bytes"]
    result["all"] = result["reclaimable"] + result["keep"] + result["needs_review"]
    return result


def summary(units, plan):
    """Totals and blocker counts safe to publish: no host paths, only repository-relative receipt names."""
    held = {}
    for item in units:
        if item["classification"] == "reclaimable":
            continue
        for reason in item["reasons"] or ["-"]:
            entry = held.setdefault(item["classification"] + ":" + reason, {"units": 0, "bytes": 0})
            entry["units"] += 1
            entry["bytes"] += item["bytes"]
    receipts = sorted({(record["repo"], record["path"], record["state"]) for item in units
                       for record in item["preserve"] if record["state"] in ("missing", "mismatch")})
    return {"format": 1, "host": host_name(), "dry_run": plan["dry_run"], "deleted_bytes": plan["deleted_bytes"],
            "h_bytes": plan["h_bytes"], "totals": plan["totals"],
            "projected_after_bytes": plan["projected_after_bytes"],
            "over_h_now": plan["totals"]["all"] > plan["h_bytes"],
            "held_by_reason": dict(sorted(held.items())),
            "receipt_problems": [{"repo": repo, "path": path, "state": state} for repo, path, state in receipts]}


def manifest_check(source_dir):
    manifest = json.loads((source_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    missing, mismatched = [], []
    for entry in manifest["files"]:
        path = source_dir / entry["path"]
        if not path.is_file():
            missing.append(entry["path"])
        elif hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            mismatched.append(entry["path"])
    return {"file_count": len(manifest["files"]), "declared_count": manifest["file_count"],
            "missing": missing, "mismatched": mismatched, "repos": manifest["repos"]}


COMPLETION = re.compile(r"\*\*((?:CORE|EXT)-\d{3}) (?:整卡驗收通過|已完成)。")
CLAIMS = {"CORE": [re.compile(r"核心 ?(\d+)／58"), re.compile(r"正式總數維持 ?(\d+)／58")],
          "EXT": [re.compile(r"擴展整卡 ?(\d+)／68"), re.compile(r"擴展 ?(\d+)／68"),
                  re.compile(r"正式(?:總數|完成數)(?:維持)? ?(\d+)／68")]}


def historical(registry, texts):
    result = {}
    for prefix, text in texts.items():
        unique = sorted(row["id"] for row in registry
                        if row["historically_completed"] and row["id"].startswith(prefix + "-"))
        increments = [card for card in COMPLETION.findall(text) if card.startswith(prefix + "-")]
        claims = [int(n) for pattern in CLAIMS[prefix] for n in pattern.findall(text)]
        claim = max(claims) if claims else None
        result[prefix] = {
            "unique_cards": unique, "unique_count": len(unique), "summary_claim": claim,
            "summary_minus_unique": None if claim is None else claim - len(unique),
            "duplicate_increments": sorted({c for c in increments if increments.count(c) > 1}),
            "increments_not_in_registry": sorted(set(increments) - set(unique)),
            "source": "card-registry.json historically_completed; claim parsed from implementation-progress.md",
        }
    return result


def check_lock(lock, pins):
    problems = []
    for name, pin in pins["repositories"].items():
        entry = lock["repositories"].get(name, {})
        if entry.get("repository") != pin["repository"] or entry.get("commit") != pin["commit"]:
            problems.append(name + " differs from desktop-integration-lock.json")
    for key in ("desktop_contract_commit", "current_reference_commit"):
        if lock["oracle"].get(key) != pins["oracle"][key]:
            problems.append("oracle " + key + " differs")
    commits = [e.get("commit") for e in lock["repositories"].values()]
    commits += [lock["oracle"].get("desktop_contract_commit"), lock["oracle"].get("current_reference_commit")]
    if not all(isinstance(c, str) and SHA40.match(c) for c in commits):
        problems.append("every pin must be a full 40-hex SHA")
    if not all(e.get("verified") for e in lock["repositories"].values()) or not lock["oracle"].get("verified"):
        problems.append("every pin needs a live verification record")
    return problems


def host_name():
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def progress_receipts(repo):
    text = git(repo, "show", "origin/main:docs/implementation-progress.md")
    return receipt_refs(text) if text else {}


def host_roots(host):
    if host == "macos":
        base = Path("/Volumes/huawei/項目實戰")
        repos = [{"path": str(base / name), "kind": "git-repo", "receipts": progress_receipts(base / name)}
                 for name in ("yuki-core", "yuki-extensions", "Yuki-Desktop")]
        return repos + [
            {"path": str(base / "Yuki"), "kind": "protected",
             "reason": "independent Yuki-QQbot fork with uncommitted user work; not a v4.1 repository"},
            {"path": str(Path.home() / ".cargo"), "kind": "toolchain"},
            {"path": str(Path.home() / ".rustup"), "kind": "toolchain"},
        ]
    if host == "windows":
        home = Path.home()
        return [
            {"path": "D:/yuki-core-validation-20261104", "kind": "plain"},
            {"path": "D:/Yuki-Desktop", "kind": "git-repo"},
            {"path": "D:/Yuki-Bocchi", "kind": "protected", "reason": "Yuki-Bocchi data volume and QQ login"},
            {"path": "D:/bocchi", "kind": "protected", "reason": "unidentified Bocchi data; never cleaned by v4.1"},
            {"path": str(home / "yuki-core-tooling"), "kind": "toolchain"},
            {"path": str(home), "kind": "ci-zips"},
        ]
    return [{"path": str(ROOT.parent), "kind": "plain"}]


def write_lock():
    pins = json.loads((ROOT / "docs/taskbook/v4.1/audit/desktop-integration-lock.json").read_text(encoding="utf-8"))
    base = ROOT.parent
    local = {"core": ROOT, "extensions": base / "yuki-extensions", "desktop": base / "Yuki-Desktop"}
    repositories = {}
    for name, pin in pins["repositories"].items():
        live = (git(local[name], "rev-parse", "origin/" + pin.get("branch", "main")) or "").strip()
        if live != pin["commit"]:
            raise SystemExit(f"{name}: origin/main is {live or 'unknown'}, pin is {pin['commit']}")
        repositories[name] = {"repository": pin["repository"], "commit": pin["commit"],
                              "verified": "git rev-parse origin/main after fetch"}
    oracle = {"repository": pins["oracle"]["repository"]}
    for key in ("desktop_contract_commit", "current_reference_commit"):
        sha = pins["oracle"][key]
        found = subprocess.run(["gh", "api", f"repos/{oracle['repository']}/commits/{sha}", "--jq", ".sha"],
                               capture_output=True, text=True).stdout.strip()
        if found != sha:
            raise SystemExit("oracle commit not found: " + sha)
        oracle[key] = sha
    compare = subprocess.run(["gh", "api", f"repos/{oracle['repository']}/compare/"
                              f"{oracle['desktop_contract_commit']}...{oracle['current_reference_commit']}",
                              "--jq", ".ahead_by"], capture_output=True, text=True).stdout.strip()
    oracle.update(intervening_commits=int(compare), verified="GitHub commits and compare API")
    manifest = manifest_check(ROOT / "docs/taskbook/v4.1/audit/source")
    lock = {"format": 1, "generated_at": datetime.date.today().isoformat(),
            "repositories": repositories, "oracle": oracle,
            "local_heads": {name: (git(path, "rev-parse", "HEAD") or "").strip() or None
                            for name, path in local.items()},
            "source_bundle": {"files": manifest["file_count"], "mismatched": manifest["mismatched"],
                              "missing": manifest["missing"]}}
    out = ROOT / "baseline/v4/source-lock.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(out)


if __name__ == "__main__":
    if sys.argv[1:] != ["lock"]:
        raise SystemExit(__doc__)
    write_lock()
