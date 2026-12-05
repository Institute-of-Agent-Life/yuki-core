"""Phase 0 read-only inventory of build output, caches, worktrees and receipts.

Nothing here deletes, moves or rewrites a file. scan() measures and classifies;
plan() turns the classification into a dry-run cleanup plan for CORE-060/EXT-071/
DESK-001 to execute after a recheck of each action's fingerprint and receipts.

Reclaimable means proven rebuildable or recoverable: a build output, a cache, a CI
snapshot of a known commit, or a checkout whose HEAD is in an integration branch.
Anything else is kept or left for review.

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
# Ignored scratch space: content is reclaimable unless it holds files someone wrote.
SCRATCH_TOPS = {".cache", ".ci-transfer"}
# Directory names that are always regenerable, wherever they sit.
REGENERABLE_NAMES = {"node_modules": "build-output", "dist": "build-output", "__pycache__": "cache",
                     ".pytest_cache": "cache", ".ruff_cache": "cache", ".mypy_cache": "cache", ".venv": "cache"}
# Files people write. In scratch space such a file may be the only copy.
AUTHORED = {".py", ".sh", ".ps1", ".bat", ".cmd", ".md", ".rs", ".ts", ".tsx", ".js", ".mjs", ".cjs",
            ".toml", ".patch", ".diff", ".sql", ".yml", ".yaml"}
# Trees of third-party or generated files, not authored here.
NOT_AUTHORED_DIRS = {"node_modules", "vendor", "target", ".venv", "site-packages", "__pycache__", ".git"}
# Loose files of these kinds are reported per directory, with every member named.
LOOSE = {"appledouble": "._*", "cache": "*"}
CI_ZIP = re.compile(r"^(CORE|EXT|DESK|CI-SUITE)-[0-9a-f]{3,12}-[0-9a-f]{8,12}(-artifacts)?\.zip$|"
                    r"^(CORE|EXT|DESK)-\d{3}-[0-9a-f]{12}-[0-9a-f]{8}(-artifacts)?\.zip$")
RECEIPT_PROBLEMS = {"missing", "mismatch", "conflict", "unreadable", "dir_unverified"}
REPORTED_STATES = RECEIPT_PROBLEMS | {"tracked_missing", "tracked_mismatch"}


def git(cwd, *args):
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True)
    return result.stdout.decode("utf-8", errors="surrogateescape") if result.returncode == 0 else None


def is_link(path):
    return path.is_symlink() or os.path.isjunction(path)


def norm(path):
    """Absolute path with its parents resolved but its last component kept, so a link stays a link."""
    path = Path(path)
    return path.parent.resolve() / path.name


def measure(paths, exclude=frozenset()):
    """Sizes over paths without following links or entering exclude.

    multi holds files with more than one name, so a later pass can count each inode once."""
    m = {"logical": 0, "allocated": 0, "files": 0, "links": 0, "unreadable": False, "allocated_known": True,
         "authored": 0, "authored_sample": [], "newest_mtime_ns": 0, "multi": {}}
    stack = [(Path(p), False) for p in paths]
    while stack:
        current, third_party = stack.pop()
        if str(current) in exclude:
            continue
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            m["unreadable"] = True
            continue
        if is_link(current):
            m["links"] += 1
            continue
        m["newest_mtime_ns"] = max(m["newest_mtime_ns"], info.st_mtime_ns)
        if stat.S_ISDIR(info.st_mode):
            inner = third_party or current.name in NOT_AUTHORED_DIRS
            try:
                stack.extend((Path(entry.path), inner) for entry in os.scandir(current))
            except OSError:
                m["unreadable"] = True
            continue
        blocks = getattr(info, "st_blocks", None)
        allocated = blocks * 512 if blocks is not None else info.st_size
        m["allocated_known"] &= blocks is not None
        if info.st_nlink > 1:
            m["multi"][(info.st_dev, info.st_ino)] = (info.st_size, allocated)
        m["files"] += 1
        m["logical"] += info.st_size
        m["allocated"] += allocated
        if not third_party and current.suffix.lower() in AUTHORED:
            m["authored"] += 1
            if len(m["authored_sample"]) < 5:
                m["authored_sample"].append(current.name)
    return m


def unit(path, kind, classification, reasons=(), paths=None, exclude=frozenset(), **extra):
    m = measure([path] if paths is None else paths, exclude)
    reasons = list(reasons)
    if m["unreadable"]:
        reasons.append("unreadable")
        classification = "needs_review" if classification == "reclaimable" else classification
    result = {"path": str(path), "kind": kind, "classification": classification, "reasons": reasons,
              "logical_bytes": m["logical"], "allocated_bytes": m["allocated"],
              "bytes": max(m["logical"], m["allocated"]), "files": m["files"], "links": m["links"],
              "newest_mtime_ns": m["newest_mtime_ns"], "open_handles": [], "preserve": [],
              "_multi": m["multi"], "_authored": (m["authored"], m["authored_sample"]), **extra}
    if not m["allocated_known"]:
        result["allocated_source"] = "logical (platform reports no allocation)"
    return result


RECEIPT_PATH = re.compile(r"(?:\.\./)?((?:artifacts|\.ci-transfer)/[^\s`)\]'\"，。、]+)")
# Only a hash introduced right after the path belongs to it, as in "`path`，SHA-256 `x`"
# or "`a-{mac,linux}` SHA-256 分別為 `x`、`y`". A hash in a later sentence describes something else.
RECEIPT_SHA = re.compile(r"[`)\]]*[，,]?\s*SHA-?256\s*(?:分別為|分別是|為)?\s*((?:`[0-9a-f]{64}`\s*[、,，和及與]?\s*)+)")


def receipt_refs(text):
    """Receipt paths a progress document names, each with every SHA-256 stated for it."""
    refs = {}
    for match in RECEIPT_PATH.finditer(text):
        raw = match.group(1).rstrip("/")
        brace = re.search(r"\{([^}]*)\}", raw)
        names = [raw[:brace.start()] + option + raw[brace.end():] for option in brace.group(1).split(",")] \
            if brace else [raw]
        follow = RECEIPT_SHA.match(text, match.end())
        shas = re.findall(r"[0-9a-f]{64}", follow.group(1)) if follow else []
        for position, name in enumerate(names):
            stated = refs.setdefault(name, [])
            if position < len(shas) and shas[position] not in stated:
                stated.append(shas[position])
    return refs


def worktrees(repo):
    """Registered linked worktrees, or None when git cannot read the repository."""
    listing = git(repo, "worktree", "list", "--porcelain", "-z")
    if listing is None:
        return None
    result, current = [], {}
    for field in listing.split("\0"):
        if not field:
            if current:
                result.append(current)
            current = {}
            continue
        key, _, value = field.partition(" ")
        current[key] = value or True
    main = Path(repo).resolve()
    return [w for w in result if "worktree" in w and Path(w["worktree"]).resolve() != main]


def status_entries(cwd, *extra):
    """(code, path) pairs from porcelain v1 -z; a rename or copy in either column carries a source field."""
    raw = git(cwd, "status", "--porcelain=v1", "-z", *extra)
    if raw is None:
        return None
    entries, fields = [], iter(raw.split("\0"))
    for field in fields:
        if not field:
            continue
        code = field[:2]
        entries.append((code, field[3:]))
        if "R" in code or "C" in code:
            next(fields, None)
    return entries


def contained(path, head, refs):
    return bool(head) and bool((git(path, "for-each-ref", "--contains", head, "--count=1",
                                    "--format=%(refname)", *refs) or "").strip())


def git_checkout_unit(path, kind, integration_refs, exclude=frozenset(), locked=False):
    entries = status_entries(path, "--untracked-files=normal")
    if entries is None:
        return unit(path, kind, "needs_review", ["git_status_failed"], exclude=exclude)
    reasons = []
    if any(code != "??" for code, _ in entries):
        reasons.append("dirty")
    if any(code == "??" for code, _ in entries):
        reasons.append("untracked")
    head = (git(path, "rev-parse", "--verify", "HEAD") or "").strip()
    if not contained(path, head, integration_refs):
        reasons.append("unmerged")
    if kind == "clone":
        # A worktree shares its repository's stash and branches; only a clone owns them.
        if (git(path, "stash", "list") or "").strip():
            reasons.append("stash")
        if (git(path, "rev-list", "--count", "--branches", "--not", "--remotes") or "0").strip() != "0":
            reasons.append("unpushed")
    if locked:
        reasons.append("locked")
    if exclude:
        reasons.append("holds_worktree")
    return unit(path, kind, "keep" if reasons else "reclaimable", reasons, exclude=exclude,
                head=head or None, status_sample=[c + " " + p for c, p in entries[:10]])


def leaf(path, rel, state):
    """One path git reported (state "ignored" or "untracked") or a child of a plain root ("plain")."""
    name = path.name
    top = rel.split("/")[0]
    if is_link(path):
        return unit(path, "link", "needs_review", ["link"] if path.exists() else ["broken_link"])
    if name.startswith("._"):
        return unit(path, "appledouble", "reclaimable")
    if state == "untracked":
        return unit(path, "untracked", "keep", ["untracked"])
    if path.is_dir() and (path / ".git").exists():
        return git_checkout_unit(path, "clone", ["refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                                                 "refs/remotes/origin/master"])
    if state == "ignored" and top == "artifacts":
        return unit(path, "artifacts", "reclaimable")
    if path.is_dir() and (name == "target" or (path / ".rustc_info.json").exists() or (path / "CACHEDIR.TAG").exists()):
        return unit(path, "target", "reclaimable")
    if name in REGENERABLE_NAMES:
        return unit(path, REGENERABLE_NAMES[name], "reclaimable")
    if path.is_dir() and (path / ".yuki-source.json").exists():
        return unit(path, "ci-run", "reclaimable")
    if path.is_file() and CI_ZIP.match(name):
        return unit(path, "ci-transfer-zip", "reclaimable")
    if state == "ignored" and top in SCRATCH_TOPS:
        result = unit(path, "cache", "reclaimable")
        count, sample = result["_authored"]
        if count:
            result.update(classification="needs_review", authored_files=count, authored_sample=sample)
            result["reasons"].append("authored_files")
        return result
    return unit(path, "unknown", "needs_review", ["unrecognized"])


def read_receipt(target):
    try:
        with open(target, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return None


def attach_receipts(units, repo, refs, tracked):
    """Check every receipt a progress document names and hang it on the units that hold it.

    tracked maps each tracked path to its blob; git keeps those, so they are reported, never blocked."""
    holders = {norm(u["path"]): u for u in units if u["kind"] not in ("source", "git-metadata")}
    source = next(u for u in units if u["kind"] == "source")
    for name, stated in sorted(refs.items()):
        target = repo / name
        record = {"repo": repo.name, "path": name, "stated_sha256": stated}
        if name in tracked:
            actual = read_receipt(target) if target.is_file() else None
            state = "tracked_missing" if actual is None else \
                "tracked_mismatch" if stated and actual not in stated else "tracked"
            record.update(state=state, sha256=actual, blob=tracked[name])
            source["preserve"].append(record)
            continue
        if target.is_file():
            actual = read_receipt(target)
            record.update(sha256=actual, bytes=target.stat().st_size)
            state = "unreadable" if actual is None else "conflict" if len(stated) > 1 else \
                "mismatch" if stated and actual not in stated else "verified" if stated else "present"
        elif target.is_dir():
            m = measure([target])
            record["bytes"] = max(m["logical"], m["allocated"])
            state = "dir_unverified" if stated else "dir"
        else:
            state = "missing"
        record["state"] = state
        resolved = norm(target)
        holder = next((holders[p] for p in [resolved, *resolved.parents] if p in holders), None)
        inside = [u for p, u in holders.items() if resolved in p.parents]
        if holder is None and not inside:
            if state in RECEIPT_PROBLEMS:
                missing = unit(target, "receipt", "needs_review", [state + "_receipt"], paths=[])
                missing["preserve"].append(record)
                units.append(missing)
            continue
        for item in ([holder] if holder else []) + inside:
            item["preserve"].append(record)
            if state in RECEIPT_PROBLEMS:
                reason = {"missing": "missing_receipt", "mismatch": "receipt_mismatch", "conflict": "receipt_conflict",
                          "unreadable": "receipt_unreadable", "dir_unverified": "receipt_dir_unverified"}[state]
                if reason not in item["reasons"]:
                    item["reasons"].append(reason)
                if item["classification"] == "reclaimable":
                    item["classification"] = "needs_review"
            elif item is not holder and item["classification"] == "reclaimable":
                # Part of a receipt directory: keeping it whole is the extraction.
                item["classification"] = "keep"
                item["reasons"].append("inside_receipt")


def scan_repo(root, all_trees):
    """all_trees: every registered worktree of every scanned repository, resolved."""
    repo = Path(root["path"])
    refs = root.get("integration_refs") or ["refs/remotes/origin/main"]
    registered = worktrees(repo)
    entries = status_entries(repo, "--ignored=traditional", "--untracked-files=normal")
    staged = git(repo, "ls-files", "-s", "-z")
    if registered is None or entries is None or staged is None:
        return [unit(repo, "git-repo", "needs_review", ["git_failed"])]
    tree_paths = {Path(w["worktree"]).resolve(): w for w in registered}
    tracked = {}
    for record in staged.split("\0"):
        if record:
            info, _, name = record.partition("\t")
            tracked.setdefault(name, info.split()[1])  # a conflicted path has several stages; count it once
    units = []

    def tree_unit(resolved):
        w = tree_paths[resolved]
        path = Path(w["worktree"])
        if not path.exists():
            return unit(path, "worktree", "needs_review",
                        ["missing_path"] + (["prunable"] if "prunable" in w else []), repo=str(repo))
        inner = frozenset(str(path / tree.relative_to(resolved)) for tree in all_trees if resolved in tree.parents)
        result = git_checkout_unit(path, "worktree", refs, inner, locked="locked" in w)
        result.update(repo=str(repo), branch=w.get("branch"))
        return result

    def holds_worktree(resolved):
        return any(resolved in tree.parents for tree in all_trees)

    def expand(path, rel, state):
        if is_link(path):
            units.append(leaf(path, rel, state))
            return
        resolved = path.resolve()
        if resolved in tree_paths:
            units.append(tree_unit(resolved))
        elif resolved in all_trees:
            return  # another repository's worktree; its own repository reports it
        elif path.is_dir() and (rel in CONTAINERS or holds_worktree(resolved)):
            for child in sorted(path.iterdir()):
                expand(child, rel + "/" + child.name, state)
        else:
            units.append(leaf(path, rel, state))

    for code, rel in entries:
        if code in ("!!", "??"):
            rel = rel.rstrip("/")
            expand(repo / rel, rel, "ignored" if code == "!!" else "untracked")
    inside = {norm(u["path"]) for u in units}
    units.extend(tree_unit(path) for path in tree_paths if path not in inside)
    units += [unit(repo / ".git", "git-metadata", "keep"),
              unit(repo, "source", "keep", paths=[repo / name for name in tracked])]
    attach_receipts(units, repo, root.get("receipts") or {}, tracked)
    return units


def scan_plain(root, other_roots):
    base = Path(root["path"])
    match, skip = root.get("match"), set(root.get("skip", ()))
    children = [c for c in sorted(base.iterdir()) if c.resolve() not in other_roots and c.name not in skip
                and (match is None or any(c.match(pattern) for pattern in match))]
    return [leaf(child, child.name, "plain") for child in children]


def outermost(units):
    """Drop a unit nested in another one: git lists an ignored file inside an untracked directory twice.
    Worktrees stay; a worktree's own measure already leaves out the worktrees inside it."""
    kept, seen = [], set()
    for item in sorted(units, key=lambda u: len(norm(u["path"]).parts)):
        path = norm(item["path"])
        if item["kind"] in ("source", "git-metadata"):
            kept.append(item)
        elif item["kind"] == "worktree" or not any(parent in seen for parent in path.parents):
            kept.append(item)
            seen.add(path)
    return kept


def count_inodes_once(units):
    """A file with several names is counted in the first unit that reaches it."""
    seen = set()
    for item in units:
        for key, (logical, allocated) in item.pop("_multi").items():
            if key in seen:
                item["logical_bytes"] -= logical
                item["allocated_bytes"] -= allocated
                item["files"] -= 1
            seen.add(key)
        item["bytes"] = max(item["logical_bytes"], item["allocated_bytes"])
        item.pop("_authored", None)


def protect(units, protected):
    """Nothing inside a protected root is reclaimed, whichever repository registered it."""
    for item in units:
        path = norm(item["path"])
        if item["kind"] != "protected" and any(root in path.parents or root == path for root in protected):
            if item["classification"] != "keep":
                item["classification"] = "keep"
            item["reasons"].append("inside_protected")


def group_loose(units):
    """Fold idle loose files (AppleDouble sidecars, cache logs) into one unit per directory.
    The unit lists its members by name, so a cleanup touches exactly those files."""
    groups, rest = {}, []
    for item in units:
        path = Path(item["path"])
        if item["kind"] in LOOSE and item["classification"] == "reclaimable" and not item["preserve"] \
                and path.is_file():
            groups.setdefault((str(path.parent), item["kind"]), []).append(item)
        else:
            rest.append(item)
    for (parent, kind), members in sorted(groups.items()):
        merged = {"path": str(Path(parent) / LOOSE[kind]), "kind": kind, "classification": "reclaimable",
                  "reasons": [], "members": sorted(Path(m["path"]).name for m in members),
                  "open_handles": [], "preserve": [], "links": 0, "open_probe": members[0].get("open_probe"),
                  "newest_mtime_ns": max(m["newest_mtime_ns"] for m in members)}
        for key in ("logical_bytes", "allocated_bytes", "bytes", "files"):
            merged[key] = sum(member[key] for member in members)
        rest.append(merged)
    return rest


def scan(roots, probe=None):
    repos = [Path(r["path"]) for r in roots if r["kind"] == "git-repo" and (Path(r["path"]) / ".git").exists()]
    all_trees = frozenset(Path(w["worktree"]).resolve() for repo in repos for w in worktrees(repo) or [])
    protected = [Path(r["path"]).resolve() for r in roots if r["kind"] == "protected"]
    root_paths = {Path(r["path"]).resolve() for r in roots}
    units = []
    for root in roots:
        path = Path(root["path"])
        kind = root["kind"]
        if not path.exists():
            units.append(unit(path, kind, "keep", ["absent"]))
        elif kind == "protected":
            parked = frozenset(str(path / t.relative_to(path.resolve())) for t in all_trees if path.resolve() in t.parents)
            units.append(unit(path, "protected", "keep", [root.get("reason", "protected")], exclude=parked))
        elif kind == "toolchain":
            units.append(unit(path, "toolchain", "keep"))
        elif kind == "ci-zips":
            units.extend(unit(child, "ci-transfer-zip", "reclaimable") for child in sorted(path.iterdir())
                         if child.is_file() and CI_ZIP.match(child.name))
        elif kind == "git-repo" and (path / ".git").exists():
            units.extend(scan_repo(root, all_trees))
        else:
            units.extend(scan_plain(root, root_paths - {path.resolve()}))
    units = outermost(units)
    count_inodes_once(units)
    protect(units, protected)
    mark_open(units, probe or default_probe)
    return [portable(item) for item in group_loose(units)]


def portable(item):
    """A path git gave as non-UTF-8 bytes is written as text with escapes, plus its exact bytes in hex."""
    raw = item["path"].encode("utf-8", errors="surrogateescape")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        item["path_hex"] = raw.hex()
        item["path"] = raw.decode("utf-8", errors="backslashreplace")
    return item


def default_probe(paths):
    if os.name == "nt":
        return windows_probe(paths)
    return posix_probe(paths)


def posix_probe(paths):
    """Files the scanning user's processes hold open: lsof on macOS, /proc fd, cwd and maps on Linux.
    Other users' processes are outside the probe's reach and its scope says so."""
    opened, gaps = set(), 0
    if sys.platform == "darwin":
        result = subprocess.run(["lsof", "-n", "-P", "-w", "-F", "n"], capture_output=True)
        for line in result.stdout.decode("utf-8", errors="surrogateescape").splitlines():
            if line.startswith("n/"):
                opened.add(line[1:])
        complete = result.returncode == 0 or bool(opened)
        method = "lsof"
    else:
        me = os.getuid()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                if os.stat(f"/proc/{pid}").st_uid != me:
                    continue
                names = ["cwd"] + [f"fd/{fd}" for fd in os.listdir(f"/proc/{pid}/fd")]
                for name in names:
                    try:
                        opened.add(os.readlink(f"/proc/{pid}/{name}"))
                    except FileNotFoundError:
                        pass
                with open(f"/proc/{pid}/maps", encoding="utf-8", errors="surrogateescape") as maps:
                    opened.update(line.split(None, 5)[5].strip() for line in maps if len(line.split(None, 5)) == 6
                                  and line.split(None, 5)[5].startswith("/"))
            except FileNotFoundError:
                continue  # the process exited
            except PermissionError:
                gaps += 1
        complete = gaps == 0
        method = "/proc fd, cwd and maps"
    index = {str(norm(p)): p for p in paths}
    held = {}
    for name in opened:
        probe_path = Path(name)
        for candidate in [probe_path, *probe_path.parents]:
            owner = index.get(str(candidate))
            if owner is not None:
                held.setdefault(owner, []).append(name)
                break
    return {"held": held, "complete": complete, "gaps": gaps, "method": method,
            "scope": "processes of the scanning user"}


def windows_probe(paths):
    """A file or directory another process holds open refuses an exclusive open."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value
    held, incomplete = {}, []

    def try_open(full, directory):
        flags = 0x02000000 if directory else 0x80  # FILE_FLAG_BACKUP_SEMANTICS for directories
        handle = kernel.CreateFileW(full, 0x80000000, 0, None, 3, flags, None)
        if handle == invalid:
            return ctypes.get_last_error()
        kernel.CloseHandle(handle)
        return 0

    for path in paths:
        if not os.path.lexists(path) or is_link(Path(path)):
            continue
        found, denied = [], 0
        walk = [(path, [], [])] if os.path.isfile(path) else os.walk(path)
        for directory, dirs, files in walk:
            dirs[:] = [d for d in dirs if not is_link(Path(directory) / d)]
            checks = [(directory, not os.path.isfile(path))] + [(os.path.join(directory, f), False) for f in files]
            for full, is_dir in checks:
                error = try_open(full, is_dir)
                if error == 32:  # ERROR_SHARING_VIOLATION
                    found.append(full)
                elif error == 5:  # ERROR_ACCESS_DENIED: cannot tell
                    denied += 1
        if found:
            held[path] = found[:20]
        if denied:
            incomplete.append(path)
    return {"held": held, "complete": not incomplete, "gaps": len(incomplete), "method": "CreateFileW share 0",
            "incomplete_paths": incomplete, "scope": "every process"}


def mark_open(units, probe):
    paths = [u["path"] for u in units if u["classification"] == "reclaimable"]
    result = probe(paths)
    incomplete = set(result.get("incomplete_paths") or ([] if result["complete"] else paths))
    for item in units:
        handles = result["held"].get(item["path"], [])
        item["open_handles"] = handles[:20]
        if item["classification"] != "reclaimable":
            continue
        if handles:
            item["classification"] = "keep"
            item["reasons"].append("in_use")
        elif item["path"] in incomplete:
            item["classification"] = "needs_review"
            item["reasons"].append("open_probe_incomplete")
    for item in units:
        item["open_probe"] = {k: result.get(k) for k in ("method", "scope")}


def plan(units):
    actions, preserved = [], 0
    for item in units:
        if item["classification"] == "keep":
            action = "keep"
        elif item["classification"] == "needs_review":
            action = "review"
        else:
            base = "git worktree remove" if item["kind"] == "worktree" else "delete"
            action = "extract-preserved-then-" + base if item["preserve"] else base
            preserved += sum(r.get("bytes", 0) for r in item["preserve"])
        entry = {"path": item["path"], "kind": item["kind"], "action": action, "bytes": item["bytes"],
                 "reasons": item["reasons"], "preserve": item["preserve"],
                 "fingerprint": {"files": item["files"], "logical_bytes": item["logical_bytes"],
                                 "newest_mtime_ns": item["newest_mtime_ns"]}}
        if item.get("members"):
            entry["members"] = item["members"]
        actions.append(entry)
    sums = totals(units)
    probes = {json.dumps(u.get("open_probe"), sort_keys=True) for u in units}
    return {"format": 2, "dry_run": True, "deleted_bytes": 0, "h_bytes": H_BYTES,
            "precondition": "immediately before acting, re-measure each action and compare its fingerprint, "
                            "re-hash every preserved receipt, re-probe open files; skip the action on any change",
            "open_probe": {"complete": not any("open_probe_incomplete" in u["reasons"] for u in units),
                           "probes": sorted(probes)},
            "allocated_measured": not any("allocated_source" in u for u in units),
            "totals": sums, "projected_after_bytes": sums["keep"] + sums["needs_review"] + preserved,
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
    receipts = {(r["repo"], r["path"], r["state"]): r.get("blob") for item in units for r in item["preserve"]
                if r["state"] in REPORTED_STATES}
    return {"format": 2, "host": host_name(), "dry_run": plan["dry_run"], "deleted_bytes": plan["deleted_bytes"],
            "h_bytes": plan["h_bytes"], "totals": plan["totals"],
            "projected_after_bytes": plan["projected_after_bytes"],
            "over_h_now": plan["totals"]["all"] > plan["h_bytes"],
            "open_probe": plan["open_probe"], "allocated_measured": plan["allocated_measured"],
            "held_by_reason": dict(sorted(held.items())),
            "receipt_problems": [{"repo": repo, "path": path, "state": state, **({"blob": blob} if blob else {})}
                                 for (repo, path, state), blob in sorted(receipts.items())]}


def manifest_check(source_dir):
    manifest = json.loads((source_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    missing, mismatched = [], []
    for entry in manifest["files"]:
        path = source_dir / entry["path"]
        if not path.is_file():
            missing.append(entry["path"])
        elif read_receipt(path) != entry["sha256"]:
            mismatched.append(entry["path"])
    return {"file_count": len(manifest["files"]), "declared_count": manifest["file_count"],
            "missing": missing, "mismatched": mismatched, "repos": manifest["repos"]}


HEADING = re.compile(r"^\*\*((?:CORE|EXT)-\d{3})\b")
RUNNING = {"CORE": re.compile(r"(\d+)\s*[／/]\s*58(?!\d)"), "EXT": re.compile(r"(\d+)\s*[／/]\s*68(?!\d)")}


def increments(text, prefix):
    """Each rise of the running "N／total" count, credited to the entry it appears in.

    Entries are newest first and start with a bold card heading; continuation lines belong to it."""
    lines, heading = [], None
    for line in text.split("\n"):
        match = HEADING.match(line)
        if match:
            heading = match.group(1)
        counts = [int(n) for n in RUNNING[prefix].findall(line)]
        if counts:
            lines.append((heading, max(counts)))
    events, previous = [], None
    for heading, count in reversed(lines):
        if previous is not None and count > previous:
            events.append({"card": heading, "from": previous, "to": count})
        previous = count if previous is None else max(previous, count)
    return events


def historical(registry, texts):
    result = {}
    for prefix, text in texts.items():
        unique = sorted({row["id"] for row in registry
                         if row["historically_completed"] and row["id"].startswith(prefix + "-")})
        events = increments(text, prefix)
        credited = [e["card"] for e in events if e["card"] and e["to"] - e["from"] == 1]
        claims = [int(n) for n in RUNNING[prefix].findall(text)]
        claim = max(claims) if claims else None
        result[prefix] = {
            "unique_cards": unique, "unique_count": len(unique), "summary_claim": claim,
            "summary_minus_unique": None if claim is None else claim - len(unique),
            "increments": events,
            "duplicate_increments": sorted({c for c in credited if credited.count(c) > 1}),
            "uncredited_increments": [e for e in events if not e["card"] or e["to"] - e["from"] != 1],
            "increments_not_in_registry": sorted(set(credited) - set(unique)),
            "source": "card-registry.json historically_completed; running counts in implementation-progress.md",
        }
    return result


def check_lock(lock, pins):
    problems = []
    for name, pin in pins["repositories"].items():
        entry = lock["repositories"].get(name, {})
        if entry.get("repository") != pin["repository"] or entry.get("commit") != pin["commit"]:
            problems.append(name + " differs from desktop-integration-lock.json")
    for key in ("repository", "desktop_contract_commit", "current_reference_commit", "intervening_commits"):
        if key in pins["oracle"] and lock["oracle"].get(key) != pins["oracle"][key]:
            problems.append("oracle " + key + " differs")
    commits = [e.get("commit") for e in lock["repositories"].values()]
    commits += [lock["oracle"].get("desktop_contract_commit"), lock["oracle"].get("current_reference_commit")]
    if not all(isinstance(c, str) and SHA40.match(c) for c in commits):
        problems.append("every pin must be a full 40-hex SHA")
    if not all(e.get("verified") for e in lock["repositories"].values()) or not lock["oracle"].get("verified"):
        problems.append("every pin needs a live verification record")
    bundle = lock.get("source_bundle", {})
    if bundle.get("mismatched") or bundle.get("missing"):
        problems.append("source bundle did not verify")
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
            {"path": "D:/yuki-v41", "kind": "plain"},
            {"path": "D:/yuki-v41/wsl", "kind": "toolchain"},
            {"path": "D:/yuki-core-validation-20261104", "kind": "plain"},
            {"path": "D:/Yuki-Desktop", "kind": "plain"},
            {"path": "D:/Yuki-Bocchi", "kind": "protected", "reason": "Yuki-Bocchi data volume and QQ login"},
            {"path": "D:/bocchi", "kind": "protected", "reason": "unidentified Bocchi data; never cleaned by v4.1"},
            {"path": "D:/HJW-Archive", "kind": "protected", "reason": "user archive; not a v4.1 root"},
            {"path": str(home / "yuki-core-tooling"), "kind": "toolchain"},
            {"path": str(home), "kind": "ci-zips"},
            {"path": str(home), "kind": "plain", "match": ["yuki-*"], "skip": ["yuki-core-tooling"]},
        ]
    return [{"path": str(ROOT), "kind": "git-repo", "receipts": progress_receipts(ROOT)}]


def write_lock():
    pins = json.loads((ROOT / "docs/taskbook/v4.1/audit/desktop-integration-lock.json").read_text(encoding="utf-8"))
    manifest = manifest_check(ROOT / "docs/taskbook/v4.1/audit/source")
    if manifest["mismatched"] or manifest["missing"]:
        raise SystemExit("source bundle does not verify; the lock is left unchanged")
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
    lock = {"format": 1, "generated_at": datetime.date.today().isoformat(),
            "repositories": repositories, "oracle": oracle,
            "local_heads": {name: (git(path, "rev-parse", "HEAD") or "").strip() or None
                            for name, path in local.items()},
            "source_bundle": {"files": manifest["file_count"], "mismatched": manifest["mismatched"],
                              "missing": manifest["missing"]}}
    problems = check_lock(lock, pins)
    if problems:
        raise SystemExit("; ".join(problems))
    out = ROOT / "baseline/v4/source-lock.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(out)


if __name__ == "__main__":
    if sys.argv[1:] != ["lock"]:
        raise SystemExit(__doc__)
    write_lock()
