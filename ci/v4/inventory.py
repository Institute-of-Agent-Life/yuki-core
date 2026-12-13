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
import functools
import hashlib
import itertools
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
# File kinds a build or test run writes and can write again. In scratch space only these are
# reclaimable; any other file may be the only copy and sends its unit to review.
# Archives are absent on purpose: a lone archive may be the only copy of what it holds.
REGENERABLE_SUFFIXES = {".log", ".out", ".err", ".stderr", ".stdout", ".whl", ".o", ".obj", ".a", ".lib", ".rlib", ".rmeta", ".d", ".exe", ".dll", ".pdb",
                        ".so", ".dylib", ".node", ".pyc", ".pyo", ".tmp"}
# Trees of downloaded or generated files.
THIRD_PARTY_DIRS = {"node_modules", "vendor", "target", ".venv", "site-packages", "__pycache__"}
APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"
# ELF and Mach-O (both byte orders and fat): an extensionless executable is a build's output. A PE
# file starts with MZ and holds "PE\0\0" at the offset stored at 0x3C.
EXECUTABLE_MAGIC = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                    b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe")
RANK = {"keep": 0, "needs_review": 1, "reclaimable": 2}
# Loose files of these kinds are reported per directory, with every member named.
LOOSE = {"appledouble": "._*", "cache": "*"}
CI_ZIP = re.compile(r"^(CORE|EXT|DESK|CI-SUITE)-[0-9a-f]{3,12}-[0-9a-f]{8,12}(-artifacts)?\.zip$|"
                    r"^(CORE|EXT|DESK)-\d{3}-[0-9a-f]{12}-[0-9a-f]{8}(-artifacts)?\.zip$")
RECEIPT_PROBLEMS = {"missing", "mismatch", "conflict", "invalid_digest", "unreadable", "dir_unverified"}
REPORTED_STATES = RECEIPT_PROBLEMS | {"tracked_missing", "tracked_mismatch", "tracked_conflict",
                                      "tracked_invalid_digest"}


def git(cwd, *args):
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True)
    return result.stdout.decode("utf-8", errors="surrogateescape") if result.returncode == 0 else None


def is_link(path):
    return path.is_symlink() or os.path.isjunction(path)


def norm(path):
    """Absolute path with its parents resolved but its last component kept, so a link stays a link."""
    path = Path(path)
    return path.parent.resolve() / path.name


IDENTITY_MOD = 2 ** 256


def identity(name, info, path, times=True, ctime=None):
    """One entry's identity: its name below the measured top, type, size, times, device and inode,
    plus the time of its last change of any kind. That time moves on every write, even one that
    restores mtime, so an equal-length rewrite still changes it. POSIX reports it as st_ctime; Windows
    reports creation time there, so the change time is read from the file itself. None when it cannot
    be. Without times, an entry counts by name, type, size, device and inode only. ctime, when given,
    stands for the change time the entry shows. An empty regular file on a volume that makes up its
    inode number (made_up_inodes) counts without it: that number changes once the file's vnode is
    recycled, while an empty file there holds no bytes a replacement could lose. Everywhere else an
    empty file under another inode is another file, which may hold bytes outside its data."""
    changed = 0 if not times else ctime if ctime is not None else \
        info.st_ctime_ns if os.name != "nt" else windows_change_time(path)
    if changed is None:
        return None
    text = f"{os.fsencode(name).hex()}\0{stat.S_IFMT(info.st_mode)}\0{info.st_size}\0" \
           f"{info.st_mtime_ns if times else 0}\0{changed}\0{info.st_dev}\0{stable_inode(info, path)}"
    return int.from_bytes(hashlib.sha256(text.encode()).digest(), "big")


def stable_inode(info, path):
    """info's inode number, or 0 for an empty regular file at path on a volume that makes the number up."""
    empty = stat.S_ISREG(info.st_mode) and info.st_size == 0
    return 0 if empty and made_up_inodes(info.st_dev, path) else info.st_ino


VOLUME_TYPES = {}


def made_up_inodes(device, path):
    """Whether the volume holding path, whose device is device, makes up an empty file's inode number:
    macOS's exFAT and FAT drivers give a file with no cluster a number near 2**64 and another once its
    vnode is recycled or the file is renamed, as measured on exFAT. A volume whose type cannot be read
    counts as one with real numbers, so its identities only get stricter; only a type read for this very
    device is remembered, and a path that could not be read leaves the device to the next."""
    if sys.platform != "darwin":
        return False
    if device not in VOLUME_TYPES:
        found = volume_type(path, device)
        if found is None:
            return False
        VOLUME_TYPES[device] = found
    return VOLUME_TYPES[device] in (b"exfat", b"msdos")


def volume_type(path, device):
    """The file system type macOS's statfs names for path, or None when statfs fails or reports a volume
    other than device, as when path was replaced by a link to another volume."""
    import ctypes

    class StatFS(ctypes.Structure):  # struct statfs with 64-bit inodes
        _fields_ = [("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32), ("f_blocks", ctypes.c_uint64),
                    ("f_bfree", ctypes.c_uint64), ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
                    ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2), ("f_owner", ctypes.c_uint32),
                    ("f_type", ctypes.c_uint32), ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
                    ("f_fstypename", ctypes.c_char * 16), ("f_mntonname", ctypes.c_char * 1024),
                    ("f_mntfromname", ctypes.c_char * 1024), ("f_flags_ext", ctypes.c_uint32),
                    ("f_reserved", ctypes.c_uint32 * 7)]
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        call = libc["statfs$INODE64"]  # Intel names the 64-bit form apart; Apple silicon has only it
    except AttributeError:
        call = libc.statfs
    found = StatFS()
    if call(os.fsencode(path), ctypes.byref(found)) != 0:
        return None
    return found.f_fstypename if found.f_fsid[0] & 0xFFFFFFFF == device & 0xFFFFFFFF else None


@functools.cache
def kernel32():
    """kernel32 with the signatures this module calls, so 64-bit handles pass whole."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def windows_change_time(path):
    """NTFS ChangeTime, which every write moves, read without disturbing other handles."""
    import ctypes
    from ctypes import wintypes

    class BasicInfo(ctypes.Structure):
        _fields_ = [("creation", ctypes.c_int64), ("access", ctypes.c_int64), ("write", ctypes.c_int64),
                    ("change", ctypes.c_int64), ("attributes", wintypes.DWORD)]

    kernel = kernel32()
    # FILE_READ_ATTRIBUTES, share everything, OPEN_EXISTING, backup semantics and the link itself.
    handle = kernel.CreateFileW(str(path), 0x80, 7, None, 3, 0x02000000 | 0x00200000, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        return None
    try:
        info = BasicInfo()
        if not kernel.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        return info.change
    finally:
        kernel.CloseHandle(handle)


def planned_change(info, touched):
    """The change time a plan saw for info's file, when the only change since is the one this run made by
    removing other names of it: touched maps (device, inode) to (the change time the plan saw, the change
    time and link count the run's last removal left, and then the digest of the bytes it left, which a claim
    compares). None in any other case."""
    mark = (touched or {}).get((info.st_dev, info.st_ino))
    return mark[0] if mark is not None and (info.st_ctime_ns, info.st_nlink) == tuple(mark[1:3]) else None


def fingerprint(m):
    """What a recheck compares; identity is None when an entry's identity could not be read."""
    return {"files": m["files"], "logical_bytes": m["logical"], "newest_mtime_ns": m["newest_mtime_ns"],
            "identity": format(m["identity"], "064x") if m["identity_known"] else None}


def open_regular(path):
    """A binary handle on path when both its lstat and the opened handle show a regular file, else
    None. A FIFO, socket or device is never opened for its content, so no read can block on one."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        handle.close()
        return None
    return handle


def known_output(path, info=None):
    """A regular file a build, a test run or the filesystem writes again: a known build-output kind, an
    AppleDouble sidecar (checked by its header), or an extensionless executable. info: path's lstat."""
    try:
        if not stat.S_ISREG((info or os.lstat(path)).st_mode):
            return False
    except OSError:
        return False
    suffix = path.suffix.lower()
    if suffix in REGENERABLE_SUFFIXES:
        return True
    sidecar = path.name.startswith("._")
    if not sidecar and suffix:
        return False
    handle = open_regular(path)
    if handle is None:
        return False
    with handle:
        head = handle.read(64)
        if sidecar:
            return head[:4] == APPLEDOUBLE_MAGIC
        if head.startswith(b"MZ") and len(head) == 64:
            handle.seek(int.from_bytes(head[0x3C:0x40], "little"))
            return handle.read(4) == b"PE\x00\x00"
    return head.startswith(EXECUTABLE_MAGIC)


CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def cache_tagged(directory):
    """directory holds a CACHEDIR.TAG that its writer finished: a regular file whose first 43 bytes are
    the Cache Directory Tagging signature. A name alone, an empty or partial file, or a directory
    does not count."""
    handle = open_regular(Path(directory) / "CACHEDIR.TAG")
    if handle is None:
        return False
    with handle:
        return handle.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE


def unrecognized_files(root, refused=None):
    """Entries under root, outside third-party and tagged build trees, that are not known build output:
    the files measure counts as unrecognized, and the ones a cleanup must archive first. A FIFO,
    socket or device is one, and so is a directory or name the walk cannot read, which may hold
    anything; those are also added to refused."""
    stack = [Path(root)]
    while stack:
        current = stack.pop()
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            if refused is not None:
                refused.append(current)
            yield current
            continue
        if is_link(current):
            continue
        if not stat.S_ISDIR(info.st_mode):
            if not known_output(current, info):
                yield current
            continue
        try:
            if current.name in THIRD_PARTY_DIRS or cache_tagged(current):
                continue
            stack.extend(current.iterdir())
        except OSError:
            if refused is not None:
                refused.append(current)
            yield current


def measure(paths, exclude=frozenset(), touched=None):
    """Sizes over paths without following links or entering exclude; a file with several names counts once.
    A directory at the top counts without its own times: they move when it is renamed, as a cleanup
    does before deleting it, and when an entry in it changes, which that entry's own identity shows.

    multi holds those files, (dev, inode) -> [size, allocated, names here, link count], so a later pass
    can count each inode once across units and a cleanup can tell when its last name goes. Every name is
    classified, so a hand-written name that shares an inode with a build file is still seen:
    unrecognized counts files outside third-party trees whose kind is not known build output.
    Links that are broken or point outside paths, and repositories nested below the top, are
    counted too. touched: what planned_change() reads, so an apply run sees past its own removals."""
    m = {"logical": 0, "allocated": 0, "files": 0, "links": 0, "broken_links": 0, "external_links": 0,
         "nested_git": 0, "unreadable": False, "allocated_known": True, "unrecognized": 0,
         "unrecognized_sample": [], "newest_mtime_ns": 0, "identity": 0, "identity_known": True, "multi": {}}
    tops = [norm(p) for p in paths]
    stack = [(Path(p), False, Path(p).name) for p in paths]
    while stack:
        current, third_party, name = stack.pop()
        if str(current) in exclude:
            continue
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            m["unreadable"] = True
            continue
        top_dir = "/" not in name and stat.S_ISDIR(info.st_mode)
        entry = identity(name, info, current, times=not top_dir, ctime=planned_change(info, touched))
        if entry is None:
            m["identity_known"] = False
        else:
            m["identity"] = (m["identity"] + entry) % IDENTITY_MOD
        if is_link(current):
            m["links"] += 1
            if not third_party:  # a package manager's links are rebuilt with its tree
                target = Path(os.path.realpath(current))
                if not target.exists():
                    m["broken_links"] += 1
                elif not any(t == target or t in target.parents for t in tops):
                    m["external_links"] += 1
            continue
        if not top_dir:
            m["newest_mtime_ns"] = max(m["newest_mtime_ns"], info.st_mtime_ns)
        if current.name == ".git" and name.count("/") >= 2:
            m["nested_git"] += 1  # a repository below the top, third-party trees included; the top's own .git is not nested
        if stat.S_ISDIR(info.st_mode):
            inner = third_party or current.name in THIRD_PARTY_DIRS
            try:
                stack.extend((Path(entry.path), inner, name + "/" + entry.name) for entry in os.scandir(current))
            except OSError:
                m["unreadable"] = True
            continue
        if not third_party and not known_output(current, info):
            m["unrecognized"] += 1
            if len(m["unrecognized_sample"]) < 5:
                m["unrecognized_sample"].append(current.name)
        blocks = getattr(info, "st_blocks", None)
        allocated = blocks * 512 if blocks is not None else info.st_size
        m["allocated_known"] &= blocks is not None
        if info.st_nlink > 1:
            key = (info.st_dev, info.st_ino)
            if key in m["multi"]:
                m["multi"][key][2] += 1
                continue
            m["multi"][key] = [info.st_size, allocated, 1, info.st_nlink]
        m["files"] += 1
        m["logical"] += info.st_size
        m["allocated"] += allocated
    return m


def unit(path, kind, classification, reasons=(), paths=None, exclude=frozenset(), **extra):
    m = measure([path] if paths is None else paths, exclude)
    reasons = list(reasons)
    # A kept unit names these too: a review that later releases it, or an archive of it, must see them.
    problems = [name for name, found in (("unreadable", m["unreadable"]), ("holds_broken_link", m["broken_links"]),
                                         ("holds_external_link", m["external_links"]),
                                         ("nested_checkout", m["nested_git"]),
                                         ("identity_unverifiable", not m["identity_known"])) if found]
    reasons += [problem for problem in problems if problem not in reasons]
    if problems and classification != "keep":
        classification = "needs_review"
    result = {"path": str(path), "kind": kind, "classification": classification, "reasons": reasons,
              "logical_bytes": m["logical"], "allocated_bytes": m["allocated"],
              "bytes": max(m["logical"], m["allocated"]), "files": m["files"], "links": m["links"],
              "newest_mtime_ns": m["newest_mtime_ns"], "fingerprint": fingerprint(m),
              "open_handles": [], "preserve": [], "_multi": m["multi"], "_content": m, **extra}
    if not m["allocated_known"]:
        result["allocated_source"] = "logical (platform reports no allocation)"
    return result


RECEIPT_PATH = re.compile(r"(?:\.\./)?((?:artifacts|\.ci-transfer)/[^\s`)\]'\"，。、]+)")
# A path in backticks, a Markdown link destination in <...> (no line break or bracket inside), or the
# start of a plain link destination, whose end the parser finds.
RECEIPT_SPAN = re.compile(r"`((?:\.\./)?(?:artifacts|\.ci-transfer)/[^`]+)`"
                          r"|\]\(<((?:\.\./)?(?:artifacts|\.ci-transfer)/[^<>\n]*)>"
                          r"|\]\(((?:\.\./)?(?:artifacts|\.ci-transfer)/)")
# Only a hash introduced right after the path belongs to it, as in "`path`，SHA-256 `x`"
# or "`a-{mac,linux}` SHA-256 分別為 `x`、`y`". A hash in a later sentence describes something else.
# The marker may run straight into the text after it, as in "SHA-256為x".
RECEIPT_MARK = re.compile(r"[`)\]]*[，,]?\s*SHA-?256(?![0-9A-Za-z_])\s*(?:分別為|分別是|為)?\s*")
DIGEST_TOKEN = re.compile(r"`([^`\n]*)`|([0-9A-Za-z_]+)")
DIGEST_SEPARATOR = re.compile(r"\s*[、,，和及與]?\s*")
HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def stated_digests(text, end):
    """The SHA-256 digests stated right after a receipt path that ends at end, in lower case. [] without
    a marker. The marker's first token is its digest: anything there but exactly 64 hex digits, or
    nothing, states None, an invalid digest. Further tokens count while they are valid digests."""
    mark = RECEIPT_MARK.match(text, end)
    if not mark:
        return []
    digests, at = [], mark.end()
    while True:
        token = DIGEST_TOKEN.match(text, at)
        value = token and (token.group(1) if token.group(1) is not None else token.group(2))
        if value is None or not HEX64.fullmatch(value):
            return digests or [None]
        digests.append(value.lower())
        at = DIGEST_SEPARATOR.match(text, token.end()).end()


def receipt_refs(text):
    """Receipt paths a progress document names, in the order it names them, each with every SHA-256
    stated for it.

    A path in backticks or a Markdown link destination is taken whole, spaces included, also one in
    <...>. A bare path ends at whitespace. When the hashes after a brace path do not pair one to one,
    every name gets all of them, which marks each as a conflict. A SHA-256 marker after the path with
    no valid digest states None, which marks the receipt's digest invalid."""
    found, spans = [], []  # (start, path as written, where its text ends)
    for match in RECEIPT_SPAN.finditer(text):
        if match.group(1) or match.group(2) is not None:
            spans.append(range(match.start(), match.end()))
            found.append((match.start(), match.group(1) or match.group(2), match.end()))
            continue
        # A Markdown link destination may hold balanced parentheses; it ends at the unmatched ")".
        depth, end = 0, match.end()
        while end < len(text) and not text[end].isspace() and (text[end] != ")" or depth):
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            end += 1
        if end < len(text) and text[end] == ")":
            spans.append(range(match.start(), end + 1))
            found.append((match.start(), text[match.start(3):end], end + 1))
    for match in RECEIPT_PATH.finditer(text):
        if not any(match.start() in span for span in spans):
            found.append((match.start(), match.group(1), match.end()))
    refs = {}
    for _, raw, end in sorted(found):
        raw = raw.removeprefix("../").rstrip("/")
        brace = re.search(r"\{([^}]*)\}", raw)
        names = [raw[:brace.start()] + option + raw[brace.end():] for option in brace.group(1).split(",")] \
            if brace else [raw]
        shas = stated_digests(text, end)
        for position, name in enumerate(names):
            mine = [shas[position]] if len(shas) == len(names) and len(names) > 1 else shas
            stated = refs.setdefault(name, [])
            stated.extend(sha for sha in mine if sha not in stated)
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


UNOPENED = re.compile(r"warning: could not open directory '(.*)': ")


def status_entries(cwd, *extra):
    """(code, path) pairs from porcelain v1 -z; a rename or copy in either column carries a source field.
    git leaves out a directory it cannot open and says so only on stderr; such a directory comes
    back with the code "!?"."""
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), "status", "--porcelain=v1", "-z", *extra],
                            capture_output=True, env={**os.environ, "LC_ALL": "C", "LANGUAGE": "C"})
    if result.returncode:
        return None
    entries, fields = [], iter(result.stdout.decode("utf-8", errors="surrogateescape").split("\0"))
    for field in fields:
        if not field:
            continue
        code = field[:2]
        entries.append((code, field[3:]))
        if "R" in code or "C" in code:
            next(fields, None)
    for line in result.stderr.decode("utf-8", errors="surrogateescape").splitlines():
        match = UNOPENED.match(line)
        if match:
            entries.append(("!?", match.group(1)))
    return entries


def contained(path, head, refs):
    """HEAD is an ancestor of one of the exact integration refs. A ref is resolved, never matched as a prefix."""
    if not head:
        return False
    for ref in refs:
        target = (git(path, "rev-parse", "--verify", "--quiet", ref + "^{commit}") or "").strip()
        if target and subprocess.run(["git", "--no-optional-locks", "-C", str(path), "merge-base", "--is-ancestor",
                                      head, target], capture_output=True).returncode == 0:
            return True
    return False


KEEP_REASONS = {"dirty", "untracked", "unmerged", "stash", "unpushed", "locked", "holds_worktree",
                "linked_worktrees"}


def git_checkout_unit(path, kind, integration_refs, exclude=frozenset(), locked=False, holds_worktree=False):
    """A checkout goes with its ignored files, so those must be rebuildable too. exclude: other roots
    and worktrees inside it, each measured on its own."""
    entries = status_entries(path, "--ignored=traditional", "--untracked-files=normal")
    if entries is None:
        return unit(path, kind, "needs_review", ["git_status_failed"], exclude=exclude, head=None,
                    integration_refs=list(integration_refs))
    changes = [(code, rel) for code, rel in entries if code not in ("!!", "!?")]
    reasons = ["unreadable"] if any(code == "!?" for code, _ in entries) else []
    if any(code != "??" for code, _ in changes):
        reasons.append("dirty")
    if any(code == "??" for code, _ in changes):
        reasons.append("untracked")
    head = (git(path, "rev-parse", "--verify", "HEAD") or "").strip()
    if not contained(path, head, integration_refs):
        reasons.append("unmerged")
    # An entry flagged assume-unchanged (a lower-case tag) or skip-worktree (S) keeps its edits out of
    # git status, so a checkout holding one may hold edits nothing else shows.
    flags = git(path, "ls-files", "-v", "-z")
    if flags is None:
        reasons.append("git_query_failed")
    elif any(entry[:1].islower() or entry[:1] == "S" for entry in flags.split("\0")):
        reasons.append("hidden_changes")
    if kind == "clone":
        # A worktree shares its repository's stash and branches; only a clone owns them.
        # A clone owns its stash, every local ref (branches, tags, archive refs) and the object store
        # its own linked worktrees read from.
        stash = git(path, "stash", "list")
        unpushed = git(path, "rev-list", "--count", "--all", "--not", "--remotes")
        linked = worktrees(path)
        if stash is None or unpushed is None or linked is None:
            reasons.append("git_query_failed")
        if linked:  # worktrees() leaves out the clone's own checkout
            reasons.append("linked_worktrees")
        if (stash or "").strip():
            reasons.append("stash")
        if (unpushed or "0").strip() != "0":
            reasons.append("unpushed")
    if locked:
        reasons.append("locked")
    if holds_worktree:
        reasons.append("holds_worktree")
    unknown, refused = [], []
    for code, rel in entries:
        if code == "!!" and len(unknown) < 5:
            unknown += [str(f.relative_to(path)) for f in itertools.islice(
                unrecognized_files(path / rel.rstrip("/"), refused), 5 - len(unknown))]
    if refused and "unreadable" not in reasons:
        reasons.append("unreadable")
    if unknown:
        reasons.append("ignored_unrecognized_files")
    classification = "keep" if KEEP_REASONS & set(reasons) else "needs_review" if reasons else "reclaimable"
    return unit(path, kind, classification, reasons, exclude=exclude, head=head or None,
                integration_refs=list(integration_refs), status_sample=[c + " " + p for c, p in changes[:10]],
                **({"ignored_unrecognized_sample": unknown} if unknown else {}))


def is_appledouble(path):
    handle = open_regular(path) if path.name.startswith("._") else None
    if handle is None:
        return False
    with handle:
        return handle.read(4) == APPLEDOUBLE_MAGIC


def leaf(path, rel, state):
    """One path git reported (state "ignored" or "untracked") or a child of a plain root ("plain")."""
    name = path.name
    top = rel.split("/")[0]
    if is_link(path):
        return unit(path, "link", "needs_review", ["link"] if path.exists() else ["broken_link"])
    if state == "untracked":
        return unit(path, "untracked", "keep", ["untracked"])
    if path.is_file() and is_appledouble(path):
        return unit(path, "appledouble", "reclaimable")
    if path.is_dir() and (path / ".git").exists():
        return git_checkout_unit(path, "clone", ["refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                                                 "refs/remotes/origin/master"])
    if state == "ignored" and top == "artifacts":
        return unit(path, "artifacts", "reclaimable")
    if path.is_dir() and (name == "target" or (path / ".rustc_info.json").exists() or cache_tagged(path)):
        return unit(path, "target", "reclaimable")
    if state == "ignored" and name in REGENERABLE_NAMES:
        return unit(path, REGENERABLE_NAMES[name], "reclaimable")
    if path.is_dir() and (path / ".yuki-source.json").exists():
        return unit(path, "ci-run", "reclaimable")
    if path.is_file() and CI_ZIP.match(name):
        return unit(path, "ci-transfer-zip", "reclaimable")
    if state == "ignored" and top in SCRATCH_TOPS:
        result = unit(path, "cache", "reclaimable")
        content = result["_content"]
        if content["unrecognized"]:
            result["classification"] = "needs_review"
            result["reasons"].append("unrecognized_files")
            result.update(unrecognized_files=content["unrecognized"], unrecognized_sample=content["unrecognized_sample"])
        return result
    return unit(path, "unknown", "needs_review", ["unrecognized"])


def read_receipt(target):
    """(sha256, size) read through one handle, or (None, None) when the target is not a regular file
    that can be read."""
    handle = open_regular(target)
    if handle is None:
        return None, None
    try:
        with handle:
            return hashlib.file_digest(handle, "sha256").hexdigest(), os.fstat(handle.fileno()).st_size
    except OSError:
        return None, None


def blob_sha256(repo, blob):
    raw = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), "cat-file", "blob", blob], capture_output=True)
    return hashlib.sha256(raw.stdout).hexdigest() if raw.returncode == 0 else None


def attach_receipts(units, repo, refs, tracked):
    """Check every receipt repo's progress document names and hang it on the units that hold it,
    whichever repository registered them. A tracked receipt is checked against its Git blob and
    reported, not blocked: git can restore it."""
    holders = {norm(u["path"]): u for u in units if u["kind"] not in ("source", "git-metadata")}
    source = next(u for u in units if u["kind"] == "source" and norm(u["path"]) == norm(repo))
    for name, stated in sorted(refs.items()):
        target = repo / name
        record = {"repo": repo.name, "path": name, "source": str(target), "stated_sha256": stated}
        try:
            found = "file" if target.is_file() else "dir" if target.is_dir() else None
        except OSError:
            found = "unreadable"
        if name in tracked:
            restored = blob_sha256(repo, tracked[name])
            state = "tracked_conflict" if len(stated) > 1 else "tracked_invalid_digest" if None in stated else \
                "tracked_mismatch" if stated and restored not in stated else \
                "tracked_missing" if found != "file" else "tracked"
            record.update(state=state, blob=tracked[name], blob_sha256=restored)
            source["preserve"].append(record)
            continue
        if found == "file":
            actual, size = read_receipt(target)
            record.update(sha256=actual, bytes=size)
            state = "unreadable" if actual is None else "conflict" if len(stated) > 1 else \
                "invalid_digest" if None in stated else \
                "mismatch" if stated and actual not in stated else "verified" if stated else "present"
        elif found == "dir":
            m = measure([target])
            record["bytes"] = max(m["logical"], m["allocated"])
            state = "dir_unverified" if stated else "dir"
        else:
            state = found or "missing"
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
                          "invalid_digest": "receipt_invalid_digest", "unreadable": "receipt_unreadable",
                          "dir_unverified": "receipt_dir_unverified"}[state]
                if reason not in item["reasons"]:
                    item["reasons"].append(reason)
                if item["classification"] == "reclaimable":
                    item["classification"] = "needs_review"
            elif item is not holder and item["classification"] == "reclaimable":
                # Part of a receipt directory: keeping it whole is the extraction.
                item["classification"] = "keep"
                item["reasons"].append("inside_receipt")


def uncovered_ignored(path, preserve):
    """A checkout's ignored files that are not known build output and that no preserved receipt
    covers; None when git cannot list them."""
    files = [norm(Path(r["source"])) for r in preserve if r.get("state") in ("verified", "present") and r.get("source")]
    dirs = [norm(Path(r["source"])) for r in preserve if r.get("state") == "dir" and r.get("source")]
    entries = status_entries(Path(path), "--ignored=traditional", "--untracked-files=normal")
    if entries is None:
        return None
    unopened = [Path(path) / rel.rstrip("/") for code, rel in entries if code == "!?"]
    return unopened + [f for code, rel in entries if code == "!!" for f in unrecognized_files(Path(path) / rel.rstrip("/"))
                       if norm(f) not in files and not any(d in norm(f).parents for d in dirs)]


def settle_checkout_receipts(units):
    """A checkout held back only for ignored files it cannot vouch for goes after all when every such
    file is a receipt the cleanup extracts first."""
    for item in units:
        if "ignored_unrecognized_files" not in item["reasons"] or not item["preserve"]:
            continue
        if uncovered_ignored(item["path"], item["preserve"]) == []:
            item["reasons"].remove("ignored_unrecognized_files")
            item.pop("ignored_unrecognized_sample", None)
            item["classification"] = "keep" if KEEP_REASONS & set(item["reasons"]) else \
                "needs_review" if item["reasons"] else "reclaimable"


def scan_repo(root, all_trees, fences):
    """Units of one repository, and what attach_receipts needs once every repository is scanned.
    all_trees: every registered worktree of every scanned repository. fences: the other roots."""
    repo = Path(root["path"])
    refs = root.get("integration_refs") or ["refs/remotes/origin/main"]
    registered = worktrees(repo)
    entries = status_entries(repo, "--ignored=traditional", "--untracked-files=normal")
    staged = git(repo, "ls-files", "-s", "-z")
    if registered is None or entries is None or staged is None:
        return [unit(repo, "git-repo", "needs_review", ["git_failed"])], None
    tree_paths = {Path(w["worktree"]).resolve(): w for w in registered}
    tracked = {}
    for record in staged.split("\0"):
        if record:
            info, _, name = record.partition("\t")
            tracked.setdefault(name, info.split()[1])  # a conflicted path has several stages; count it once
    walls = all_trees | fences
    units = []

    def tree_unit(resolved):
        w = tree_paths[resolved]
        path = Path(w["worktree"])
        if not path.exists():
            return unit(path, "worktree", "needs_review",
                        ["missing_path"] + (["prunable"] if "prunable" in w else []), repo=str(repo))
        trees = {str(path / tree.relative_to(resolved)) for tree in all_trees if resolved in tree.parents}
        roots = {str(path / root.relative_to(resolved)) for root in fences if resolved in root.parents}
        result = git_checkout_unit(path, "worktree", refs, frozenset(trees | roots), locked="locked" in w,
                                   holds_worktree=bool(trees))
        result.update(repo=str(repo), branch=w.get("branch"))
        return result

    def expand(path, rel, state):
        try:
            if is_link(path):
                units.append(leaf(path, rel, state))
                return
            resolved = path.resolve()
            if resolved in tree_paths:
                units.append(tree_unit(resolved))
            elif resolved in walls:
                return  # another repository's worktree or another root; its own scan reports it
            elif path.is_dir() and (rel in CONTAINERS or any(resolved in wall.parents for wall in walls)):
                for child in sorted(path.iterdir()):
                    expand(child, rel + "/" + child.name, state)
            else:
                units.append(leaf(path, rel, state))
        except OSError:
            units.append(unit(path, "unknown", "needs_review", ["unreadable"], paths=[]))

    for code, rel in entries:
        rel = rel.rstrip("/")
        if code in ("!!", "??"):
            expand(repo / rel, rel, "ignored" if code == "!!" else "untracked")
        elif code == "!?" and not any(norm(repo / rel) == norm(u["path"]) or norm(u["path"]) in norm(repo / rel).parents
                                      for u in units):
            units.append(unit(repo / rel, "unknown", "needs_review", ["unreadable"]))
    inside = {norm(u["path"]) for u in units}
    units.extend(tree_unit(path) for path in tree_paths if path not in inside)
    resolved_repo = repo.resolve()
    own = [repo / name for name in tracked  # another root inside the repository measures its own files
           if not any(wall == resolved_repo / name or wall in (resolved_repo / name).parents for wall in fences)]
    units += [unit(repo / ".git", "git-metadata", "keep"), unit(repo, "source", "keep", paths=own)]
    return units, {"repo": repo, "refs": root.get("receipts") or {}, "tracked": tracked}


def scan_plain(root, fences):
    """Children of a plain root, split around any other root inside them."""
    base = Path(root["path"])
    match, skip = root.get("match"), set(root.get("skip", ()))
    units = []

    def expand(path, rel):
        try:
            resolved = path.resolve()
            if resolved in fences:
                return
            if not is_link(path) and path.is_dir() and any(resolved in fence.parents for fence in fences):
                for child in sorted(path.iterdir()):
                    expand(child, rel + "/" + child.name)
            else:
                units.append(leaf(path, rel, "plain"))
        except OSError:
            units.append(unit(path, "unknown", "needs_review", ["unreadable"], paths=[]))

    try:
        children = sorted(base.iterdir())
    except OSError:
        return [unit(base, "unknown", "needs_review", ["unreadable"], paths=[])]
    for child in children:
        if child.name not in skip and (match is None or any(child.match(pattern) for pattern in match)):
            expand(child, child.name)
    return units


def outermost(units):
    """One unit per path, the most conservative when two reports name it (git lists a path inside
    an untracked directory and as ignored), and no unit nested in another. Worktrees, protected
    and toolchain roots stay; protect() then holds whatever contains one."""
    special, by_path = [], {}
    for item in units:
        if item["kind"] in ("source", "git-metadata"):
            special.append(item)
            continue
        path = norm(item["path"])
        other = by_path.get(path)
        if other is None:
            by_path[path] = item
            continue
        kept, dropped = (other, item) if RANK[other["classification"]] <= RANK[item["classification"]] else (item, other)
        kept["reasons"] += [reason for reason in dropped["reasons"] if reason not in kept["reasons"]]
        by_path[path] = kept
    kept, seen = [], set()
    for path, item in sorted(by_path.items(), key=lambda pair: len(pair[0].parts)):
        if item["kind"] in ("worktree", "protected", "toolchain") or not any(parent in seen for parent in path.parents):
            kept.append(item)
            seen.add(path)
    return special + kept


def shared_files(logical, allocated, multi):
    """A measured set's files with several names, as [dev, inode, bytes, names in the set, link count],
    and the bytes of its other files: what deleting the set alone frees."""
    shared = [[dev, ino, max(size, alloc), names, nlink] for (dev, ino), (size, alloc, names, nlink) in sorted(multi.items())]
    return shared, max(logical - sum(v[0] for v in multi.values()), allocated - sum(v[1] for v in multi.values()))


def count_inodes_once(units):
    """A file with several names is counted once, in a unit that keeps it when one does: deleting
    the other names frees nothing while that one stays. Each unit also records its shared files,
    so a cleanup can count one only when its last name goes, whatever a review kept."""
    owner = {}
    for item in sorted(units, key=lambda u: RANK[u["classification"]]):
        for key in item["_multi"]:
            owner.setdefault(key, id(item))
    for item in units:
        multi = item.pop("_multi")
        if multi:
            item["shared"], item["unshared_bytes"] = shared_files(item["logical_bytes"], item["allocated_bytes"], multi)
        for key, (logical, allocated, _, _) in multi.items():
            if owner[key] != id(item):
                item["logical_bytes"] -= logical
                item["allocated_bytes"] -= allocated
                item["files"] -= 1
        item["bytes"] = max(item["logical_bytes"], item["allocated_bytes"])
        item.pop("_content", None)


def protect(units, kept_roots):
    """Nothing inside a protected or toolchain root is reclaimed, nor anything holding one, whichever
    repository registered it."""
    for item in units:
        if item["kind"] in ("protected", "toolchain"):
            continue
        path = norm(item["path"])
        reason = "inside_protected" if any(root == path or root in path.parents for root in kept_roots) else \
            "holds_protected" if any(path in root.parents for root in kept_roots) else None
        if reason:
            item["classification"] = "keep"
            item["reasons"].append(reason)


def hold_unknown_receipts(units, repos):
    """Without its progress document no receipt in a repository's artifacts or transfer space can be
    told from reclaimable output, whichever repository registered the unit that physically holds it."""
    for repo in repos:
        for top in (norm(repo / "artifacts"), norm(repo / ".ci-transfer")):
            for item in units:
                path = norm(item["path"])
                if item["classification"] == "reclaimable" and (path == top or top in path.parents):
                    item["classification"] = "needs_review"
                    item["reasons"].append("receipt_source_unavailable")


def group_loose(units):
    """Fold idle loose files (AppleDouble sidecars, cache logs) into one unit per directory.
    The unit lists its members by name, so a cleanup touches exactly those files. A group is the
    members as they were classified: when measuring them together finds another identity, a member
    changed since, and the group goes to review, each member classified again by that measure and the
    changed ones named."""
    groups, rest = {}, []
    for item in units:
        path = Path(item["path"])
        if item["kind"] in LOOSE and item["classification"] == "reclaimable" and not item["preserve"] \
                and path.is_file():
            groups.setdefault((str(path.parent), item["kind"]), []).append(item)
        else:
            rest.append(item)
    for (parent, kind), members in sorted(groups.items()):
        paths = [Path(m["path"]) for m in members]
        together = measure(paths)
        moved = not together["identity_known"] or together["identity"] != sum(
            int(m["fingerprint"]["identity"], 16) for m in members) % IDENTITY_MOD
        reasons = (["changed_since_classified"] if moved else []) + \
            (["unrecognized_files"] if together["unrecognized"] else [])
        merged = {"path": str(Path(parent) / LOOSE[kind]), "kind": kind,
                  "classification": "needs_review" if reasons else "reclaimable",
                  "reasons": reasons, "members": sorted(Path(m["path"]).name for m in members),
                  "open_handles": [], "preserve": [], "links": 0, "open_probe": members[0].get("open_probe"),
                  "newest_mtime_ns": max(m["newest_mtime_ns"] for m in members),
                  "fingerprint": fingerprint(together)}
        for key in ("logical_bytes", "allocated_bytes", "bytes", "files"):
            merged[key] = sum(member[key] for member in members)
        unmeasured = [m["allocated_source"] for m in members if "allocated_source" in m]
        if unmeasured:
            merged["allocated_source"] = unmeasured[0]
        if together["multi"]:
            merged["shared"], merged["unshared_bytes"] = shared_files(together["logical"], together["allocated"],
                                                                      together["multi"])
        if moved:
            merged["changed_members"] = sorted(path.name for path, m in zip(paths, members)
                                               if fingerprint(measure([path]))["identity"] != m["fingerprint"]["identity"])
        if together["unrecognized"]:
            merged.update(unrecognized_files=together["unrecognized"], unrecognized_sample=together["unrecognized_sample"])
        rest.append(merged)
    return rest


def scan(roots, probe=None, accepted_gaps=None):
    """accepted_gaps: {"identities": [[uid, executable], ...], "reason": ...}, the processes an
    operator accepts the open-file probe cannot inspect. Recorded in the plan and rechecked."""
    repos = [Path(r["path"]) for r in roots if r["kind"] == "git-repo" and (Path(r["path"]) / ".git").exists()]
    all_trees = frozenset(Path(w["worktree"]).resolve() for repo in repos for w in worktrees(repo) or [])
    kept_roots = {p for r in roots if r["kind"] in ("protected", "toolchain")
                  for p in (norm(Path(r["path"])), Path(r["path"]).resolve())}
    root_paths = {Path(r["path"]).resolve() for r in roots}
    units, contexts = [], []
    for root in roots:
        path = Path(root["path"])
        kind = root["kind"]
        fences = frozenset(root_paths - {path.resolve()})
        try:
            if not path.exists():
                units.append(unit(path, kind, "keep", ["absent"]))
            elif kind in ("protected", "toolchain"):
                # every other registered root and parked worktree inside it is measured as its own unit
                inner = frozenset(str(path / t.relative_to(path.resolve())) for t in all_trees | fences
                                  if path.resolve() in t.parents)
                reasons = [root.get("reason", "protected")] if kind == "protected" else []
                units.append(unit(path, kind, "keep", reasons, exclude=inner))
            elif kind == "ci-zips":
                units.extend(unit(child, "ci-transfer-zip", "reclaimable") for child in sorted(path.iterdir())
                             if child.is_file() and CI_ZIP.match(child.name))
            elif kind == "git-repo" and (path / ".git").exists():
                found, context = scan_repo(root, all_trees, fences)
                units.extend(found)
                contexts += [context] if context else []
            else:
                units.extend(scan_plain(root, fences))
        except OSError:  # a root the scan cannot read is held whole, never skipped
            held = kind in ("protected", "toolchain")
            units.append(unit(path, kind if held else "unknown", "keep" if held else "needs_review", ["unreadable"],
                              paths=[]))
    units = outermost(units)
    for context in contexts:
        attach_receipts(units, **context)
    settle_checkout_receipts(units)
    hold_unknown_receipts(units, [Path(r["path"]) for r in roots if r["kind"] == "git-repo" and r.get("receipts_failed")])
    protect(units, kept_roots)
    mark_open(units, probe or default_probe, accepted_gaps)
    count_inodes_once(units)
    return [portable(item) for item in group_loose(units)]


def portable(item):
    """Every string a unit carries, whether a path, a file name, a branch or other git output, is
    written as valid UTF-8, with escapes where its bytes are not. A path or member name also carries
    its exact bytes in hex, so two names never collapse into one action. The bytes are the
    platform's own: POSIX names are bytes, Windows names may hold lone surrogates."""
    def text(value):
        raw = os.fsencode(value)
        try:
            raw.decode("utf-8")
            return value, None
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="backslashreplace"), raw.hex()

    def escaped(value):
        if isinstance(value, str):
            return text(value)[0]
        if isinstance(value, list):
            return [escaped(v) for v in value]
        if isinstance(value, dict):
            return {key: escaped(v) for key, v in value.items()}
        return value

    item["path"], hexed = text(item["path"])
    if hexed:
        item["path_hex"] = hexed
    if item.get("members"):
        names = [text(member) for member in item["members"]]
        item["members"] = [name for name, _ in names]
        if any(raw for _, raw in names):
            item["members_hex"] = [raw or name.encode("utf-8").hex() for name, raw in names]
    for key, value in item.items():
        if key not in ("path", "members"):
            item[key] = escaped(value)
    return item


def default_probe(paths):
    if os.name == "nt":
        return windows_probe(paths)
    return posix_probe(paths)



def probe_gaps(processes, inspected):
    """Processes the probe listed but could not inspect, as (pid, uid, executable). Root is held to the
    same account: a listed process nobody reported on is a gap, whatever its uid or name."""
    return [{"pid": pid, "uid": uid, "executable": exe} for pid, uid, exe in processes if pid not in inspected]


# lsof's types for a file in a filesystem, which has a device and an inode. macOS's lsof prints a named
# FIFO with its inode and no device; that record is complete as it is.
FILE_TYPES = {"REG", "DIR", "CHR", "BLK", "LINK", "FIFO"}
# How Apple's lsof reports what it could not read (dialects/darwin/libproc/dfile.c and dproc.c): a
# descriptor whose vnode it could not query, "no more information" on EPERM and "vnode: <error>"
# otherwise; a table or region of the process, "<FD|FILEPORT|cwd|rtd|region|thread> info error:
# <error>"; and a descriptor of a type it does not know. Each leaves what the process holds unknown,
# unless the descriptor or the process is gone since lsof listed it. A revoked vnode is "(revoked)".
UNQUERIED = "no more information"
UNREAD = ("vnode: ", "FD info error: ", "FILEPORT info error: ", "cwd|rtd info error: ", "region info error: ",
          "thread info error: ", "unknown file type: ")
GONE = ("vnode: FD unavailable", "vnode: process unavailable")


def unread(name):
    """Whether lsof's name for a record says it could not read what the process holds there."""
    if name is None or name in GONE or name.endswith(" info error: No such process"):
        return False
    return name == UNQUERIED or name.startswith(UNREAD)


def darwin_processes():
    """(pid, uid, executable) from ps, the pids lsof reported on, and what they hold: (name, (device,
    inode)). lsof runs under a UTF-8 locale so its names stay readable, but a name only labels a handle;
    its device and inode identify it. A FIFO lsof prints with an inode and no device is held as (name,
    (None, inode)), its name None when lsof printed none; a FIFO without a readable inode, or with a
    device it cannot read, and any other file lsof reports without both, is a failure of the probe. A
    process with anything lsof could not read is not reported on: the probe cannot see those files. A
    process lsof reports on that ps did not list, because it started since, is listed when that is so."""
    processes, inspected, opened, failures = [], set(), set(), []
    listing = subprocess.run(["ps", "-axo", "pid=,uid=,stat=,comm="], capture_output=True, text=True,
                             errors="surrogateescape")
    if listing.returncode:
        failures.append("process listing failed")
    for line in listing.stdout.splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4 and not fields[2].startswith("Z"):
            processes.append((int(fields[0]), int(fields[1]), fields[3]))
    result = subprocess.run(["lsof", "-n", "-P", "-w", "-F", "pftDin"], capture_output=True,
                            env={**os.environ, "LC_ALL": "en_US.UTF-8"})
    output = result.stdout.decode("utf-8", errors="surrogateescape")
    pid, record, unseen = None, {}, set()

    def held(record):  # one file set, ended by the next descriptor or process
        name = record.get("n")
        if unread(name):
            unseen.add(pid)
            return
        if record.get("t") == "FIFO":
            try:
                opened.add((name, (int(record["D"], 16) if "D" in record else None, int(record["i"]))))
            except (KeyError, ValueError):
                failures.append(f"lsof gave a FIFO of pid {pid} no readable inode or device")
            return
        if name is None:
            return
        try:
            opened.add((name, (int(record["D"], 16), int(record["i"]))))
        except (KeyError, ValueError):
            if record.get("t", "REG") in FILE_TYPES and name.startswith("/"):
                failures.append(f"lsof gave a {record.get('t', 'file')} of pid {pid} no device or inode")
    for line in output.split("\n"):  # str.splitlines() also splits inside a name, at U+2028 and others
        tag, value = line[:1], line[1:]
        if tag == "p" and value.isdigit():
            held(record)
            pid, record = int(value), {}
            inspected.add(pid)
        elif tag == "f":
            held(record)
            record = {}
        elif tag in ("t", "D", "i", "n"):
            record[tag] = value
    held(record)
    # Each file lsof reports ends with its name line, so whole output ends with one and a newline.
    if result.returncode:
        failures.append(f"lsof exited {result.returncode}")
    elif output and not (output.endswith("\n") and output.rstrip("\n").rsplit("\n", 1)[-1].startswith("n")):
        failures.append("lsof output ends mid-record")

    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True
    late = sorted(unseen - {p[0] for p in processes})
    if late:  # started after ps listed every process; ps names them now, or they stay unknown
        try:
            text = subprocess.run(["ps", "-o", "pid=,uid=,stat=,comm=", "-p", ",".join(map(str, late))],
                                  capture_output=True, text=True, errors="surrogateescape").stdout
        except OSError:
            text = ""
        named, zombies = {}, set()
        for line in text.splitlines():
            fields = line.split(None, 3)
            if len(fields) == 4 and fields[0].isdigit() and fields[1].isdigit():
                if fields[2].startswith("Z"):
                    zombies.add(int(fields[0]))
                else:
                    named[int(fields[0])] = (int(fields[0]), int(fields[1]), fields[3])
        processes += [named.get(pid, (pid, None, None)) for pid in late if pid not in zombies]
    return [p for p in processes if alive(p[0])], inspected - unseen, opened, failures


def lsof_spellings(text):
    """The ways lsof may print text, a path: as it is, and as lsof spells what it does not print. It prints
    a printable ASCII character as itself and a backslash doubled, a control byte as \\b, \\f, \\n, \\r,
    \\t or ^X and DEL as \\x7f, and a caret of the name itself as it is. A character beyond ASCII it prints
    as itself where its locale calls it printable, else as \\xNN per byte: this Mac's lsof printed CJK and
    U+2028 raw and U+0085 escaped under a UTF-8 locale, and every such byte escaped under C. Which wide
    characters a locale calls printable differs, so three readings are spelled: printable unless a C1
    control, as Python's isprintable() says, and never."""
    def spelled(char, wide):
        code = ord(char)
        if 0xDC80 <= code <= 0xDCFF:  # a byte that was not UTF-8, kept by surrogateescape
            return f"\\x{code - 0xDC00:02x}"
        if code < 0x20:
            return {8: "\\b", 9: "\\t", 10: "\\n", 12: "\\f", 13: "\\r"}.get(code, "^" + chr(code + 0x40))
        if char == "\\":
            return "\\\\"
        if code < 0x7F or (code > 0x7F and wide(char)):
            return char
        return "".join(f"\\x{byte:02x}" for byte in char.encode("utf-8", errors="surrogateescape"))
    readings = (lambda c: not 0x80 <= ord(c) <= 0x9F, str.isprintable, lambda c: False)
    return {text} | {"".join(spelled(c, wide) for c in text) for wide in readings}


def linux_processes(proc):
    """Every pid under proc with the owner of its directory and the executable its exe link names (None
    when that link cannot be read), the pids whose status, cwd, descriptors and maps were all read, and
    what they hold, (name, (device, inode)): every one read, also from a process a later read of which
    failed. A cwd or descriptor is identified by a stat through its link, a mapping by the device and
    inode its maps line states; a link that cannot be read that way leaves its process uninspected. A
    zombie holds nothing and is left out."""
    processes, inspected, opened = [], set(), set()

    def through(link):
        info = os.stat(link)
        return os.readlink(link), (info.st_dev, info.st_ino)
    for name in filter(str.isdigit, os.listdir(proc)):
        pid, folder = int(name), Path(proc) / name
        try:
            uid = os.stat(folder).st_uid
        except FileNotFoundError:
            continue  # exited
        except OSError:
            uid = None
        try:
            exe = os.readlink(folder / "exe")
        except OSError:
            exe = None
        try:
            with open(folder / "status", encoding="utf-8", errors="replace") as status:
                state = next((line.split()[1:2] for line in status if line.startswith("State:")), [])
        except OSError:
            state = None
        if state == ["Z"]:
            continue
        processes.append((pid, uid, exe))
        held, read = [], False
        try:
            held.append(through(folder / "cwd"))
            for fd in os.listdir(folder / "fd"):
                try:
                    held.append(through(folder / "fd" / fd))
                except FileNotFoundError:
                    pass  # closed since the listing
            with open(folder / "maps", encoding="utf-8", errors="surrogateescape") as maps:
                for fields in (line.split(None, 5) for line in maps):
                    if len(fields) == 6 and fields[4] != "0":  # inode 0: memory no file backs
                        major, _, minor = fields[3].partition(":")
                        held.append((fields[5].strip(), (os.makedev(int(major, 16), int(minor, 16)),
                                                         int(fields[4]))))
            read = state is not None
        except OSError:
            pass  # a gap, unless it exited; what was read before the failure still counts
        opened.update(held)
        if read:
            inspected.add(pid)
    return [p for p in processes if (Path(proc) / str(p[0])).exists()], inspected, opened, []


def identities(paths):
    """(device, inode) of every entry at or below each of paths, links not followed, mapped to each such
    path, as a file with several names may lie below several; and, for each path the walk cannot vouch
    for, why. An entry that moved while the probe ran may have been listed under no name, and two that
    traded names may each have been read under the other's. So once every path has been walked, every
    directory is listed and every name read again, and other names, or a name now reading another entry,
    is a change of that path; walking every path first makes a move from one path into another show in
    the one it reached. An empty file whose volume makes up its number is compared by stable_inode(),
    and every number either read gave it is indexed."""
    index, incomplete, walks = {}, {}, []

    def note(info, top):
        owners = index.setdefault((info.st_dev, info.st_ino), [])
        if top not in owners:
            owners.append(top)

    def identity(info, path):
        return info.st_dev, stable_inode(info, path), stat.S_IFMT(info.st_mode)
    for top in paths:
        stack, read, listed = [os.fspath(top)], {}, {}
        while stack:
            current = stack.pop()
            try:
                info = os.lstat(current)
                read[current] = identity(info, current)
                note(info, top)
                if stat.S_ISDIR(info.st_mode):
                    names = os.listdir(current)
                    listed[current] = sorted(names)
                    stack.extend(os.path.join(current, name) for name in names)
            except FileNotFoundError:
                read[current] = None
            except OSError:
                incomplete[os.fspath(top)] = f"cannot read every entry below {os.fspath(top)}"
                break
        else:
            walks.append((top, read, listed))
    for top, read, listed in walks:
        changed = False
        try:
            for directory, names in listed.items():
                try:
                    changed = changed or sorted(os.listdir(directory)) != names
                except FileNotFoundError:
                    changed = True
            for path, seen in read.items():
                try:
                    info = os.lstat(path)
                except FileNotFoundError:
                    changed = changed or seen is not None
                    continue
                note(info, top)
                changed = changed or identity(info, path) != seen
        except OSError:
            incomplete[os.fspath(top)] = f"cannot read every entry below {os.fspath(top)}"
            continue
        if changed:
            incomplete[os.fspath(top)] = f"entries below {os.fspath(top)} changed while the probe walked it"
    return index, incomplete


def posix_probe(paths, proc="/proc"):
    """Files held open (descriptor, cwd or mapping) by the processes this probe can inspect, and every
    listed process it could not. What a process holds belongs to a target when its device and inode are
    those of the target or an entry below it, or when the name the tool prints for it lies at or below the
    target: a volume that makes up inode numbers may show a reopened file under another one. A name can
    only add a hold, never clear one. A FIFO printed without a device belongs to every target with an
    entry of its inode on any device."""
    me = os.getuid()
    try:
        if sys.platform == "darwin":
            processes, inspected, opened, failures = darwin_processes()
            method = "ps and lsof"
        else:
            processes, inspected, opened, failures = linux_processes(proc)
            method = "/proc owner, exe, status, cwd, fd and maps"
    except OSError as error:
        processes, inspected, opened = [], set(), set()
        failures, method = [f"process probe failed: {error.strerror or error}"], "unavailable"
    if sys.platform != "darwin" and me != 0 and processes and 1 not in {p[0] for p in processes}:
        failures.append("pid 1 is not visible: /proc hides other users' processes from this user")
    gaps = probe_gaps([p for p in processes if p[0] != os.getpid()], inspected)
    index, incomplete = identities(paths)
    held, tops = {}, [(spelling, top) for top in paths for text in {os.fspath(top), os.path.realpath(top)}
                      for spelling in lsof_spellings(text)]

    def named(name):
        return {top for text, top in tops if name == text or name.startswith(text.rstrip(os.sep) + os.sep)}
    wanted, by_inode = {found[1] for _, found in opened if found[0] is None}, {}
    for (_, inode), owners in (index.items() if wanted else ()):
        if inode in wanted:
            by_inode.setdefault(inode, []).extend(owners)
    for name, found in opened:
        owners = list(dict.fromkeys(by_inode.get(found[1], ()))) if found[0] is None else list(index.get(found, ()))
        owners += [top for top in (named(name) if isinstance(name, str) else ()) if top not in owners]
        for owner in owners:
            held.setdefault(owner, []).append(name)
    return {"held": held, "complete": not gaps and not failures and not incomplete, "gaps": gaps,
            "failures": failures, "incomplete_paths": list(incomplete), "incomplete_reasons": incomplete,
            "method": method, "scope": f"every process of uid {me}" + (" (root: every process)" if me == 0 else "")}


def windows_probe(paths):
    """A file or directory another process holds open refuses an exclusive open. A path the probe
    cannot list or open for any other reason is incomplete."""
    import ctypes
    from ctypes import wintypes
    kernel = kernel32()
    invalid = wintypes.HANDLE(-1).value
    held, incomplete = {}, []

    def try_open(full, directory):
        flags = 0x02000000 if directory else 0x80  # FILE_FLAG_BACKUP_SEMANTICS for directories
        handle = kernel.CreateFileW(full, 0x80000000, 0, None, 3, flags, None)
        if handle is None or handle == invalid:
            return ctypes.get_last_error()
        kernel.CloseHandle(handle)
        return 0

    for path in paths:
        if not os.path.lexists(path) or is_link(Path(path)):
            continue
        found, unknown, errors = [], 0, []
        walk = [(path, [], [])] if os.path.isfile(path) else os.walk(path, onerror=errors.append)
        for directory, dirs, files in walk:
            dirs[:] = [d for d in dirs if not is_link(Path(directory) / d)]
            checks = [(directory, not os.path.isfile(path))] + [(os.path.join(directory, f), False) for f in files]
            for full, is_dir in checks:
                error = try_open(full, is_dir)
                if error == 32:  # ERROR_SHARING_VIOLATION
                    found.append(full)
                elif error not in (0, 2, 3):  # 2 and 3: removed since listing
                    unknown += 1
        if found:
            held[path] = found[:20]
        if unknown or errors:
            incomplete.append(path)
    return {"held": held, "complete": not incomplete, "gaps": len(incomplete), "method": "CreateFileW share 0",
            "incomplete_paths": incomplete, "scope": "every process"}


def accepts(gap, accepted):
    """An operator accepted this gap's process: its (uid, executable) is listed and its executable known."""
    identities = {tuple(i) for i in (accepted or {}).get("identities", [])}
    return gap.get("executable") is not None and (gap.get("uid"), gap.get("executable")) in identities


def unaccepted(result, accepted):
    """The probe's gaps an operator has not accepted, which stop every path it was asked about. A gap
    without an identity, or whose executable is unknown, is never accepted. A path the probe could not
    check on its own is named in incomplete_paths, which stops that path alone."""
    gaps, named = result.get("gaps"), result.get("incomplete_paths") or []
    if result.get("complete"):
        return []
    if result.get("failures"):
        return ["probe incomplete"]
    if isinstance(gaps, list) and (gaps or named):
        return [g for g in gaps if not accepts(g, accepted)]
    if type(gaps) is int and gaps == len(named) > 0:
        return []  # the Windows probe counts its gaps per path, and names those paths
    return ["probe incomplete"]  # incomplete for no reason it states


def mark_open(units, probe, accepted=None):
    paths = [u["path"] for u in units if u["classification"] == "reclaimable"]
    result = probe(paths)
    open_gaps = unaccepted(result, accepted)
    incomplete = {os.fspath(path) for path in [*(result.get("incomplete_paths") or ()), *(paths if open_gaps else ())]}
    held = {os.fspath(path): handles for path, handles in result["held"].items()}
    relied = accepted and not result.get("complete")
    gaps = result.get("gaps") if isinstance(result.get("gaps"), list) else []
    matched = sum(1 for gap in gaps if accepts(gap, accepted)) if relied else 0  # live processes, never negative
    for item in units:
        handles = held.get(os.fspath(item["path"]), [])
        item["open_handles"] = handles[:20]
        item["open_probe"] = {"method": result.get("method"), "scope": result.get("scope"),
                              "complete": os.fspath(item["path"]) not in incomplete and not open_gaps,
                              "accepted_gaps": accepted if relied else None, "accepted_pids": matched}
        if item["classification"] != "reclaimable":
            continue
        if handles:
            item["classification"] = "keep"
            item["reasons"].append("in_use")
        if os.fspath(item["path"]) in incomplete:
            item["classification"] = "keep" if handles else "needs_review"
            item["reasons"].append("open_probe_incomplete")


def plan(units):
    actions, records = [], {}
    for item in units:
        if item["classification"] == "keep":
            action = "keep"
        elif item["classification"] == "needs_review":
            action = "review"
        else:
            base = "git worktree remove" if item["kind"] == "worktree" else "delete"
            action = "extract-preserved-then-" + base if item["preserve"] else base
            for record in item["preserve"]:
                records[(record["repo"], record["path"])] = record.get("bytes") or 0
        entry = {"path": item["path"], "kind": item["kind"], "action": action, "bytes": item["bytes"],
                 "reasons": item["reasons"], "preserve": item["preserve"], "fingerprint": item["fingerprint"]}
        for key in ("path_hex", "members", "members_hex", "shared"):
            if item.get(key):
                entry[key] = item[key]
        if item.get("shared"):
            entry["unshared_bytes"] = item["unshared_bytes"]
        if item["kind"] in ("worktree", "clone"):
            entry["git"] = {"repo": item.get("repo"), "head": item.get("head"),
                            "integration_refs": item.get("integration_refs")}
        actions.append(entry)
    # A receipt inside a preserved directory is already in that directory's bytes.
    preserved = sum(size for (repo, path), size in records.items()
                    if not any(other_repo == repo and path.startswith(other + "/") for other_repo, other in records))
    sums = totals(units)
    probes = {json.dumps({k: v for k, v in (u.get("open_probe") or {}).items()
                          if k not in ("complete", "accepted_gaps", "accepted_pids")}, sort_keys=True) for u in units}
    relied = next((u["open_probe"] for u in units if (u.get("open_probe") or {}).get("accepted_gaps")), {})
    return {"format": 2, "dry_run": True, "deleted_bytes": 0, "h_bytes": H_BYTES,
            "precondition": "immediately before acting, re-measure each action and compare its fingerprint, "
                            "recheck a checkout's lock, HEAD and status, re-hash every preserved receipt, "
                            "re-probe open files; skip the action on any change",
            "open_probe": {"complete": all((u.get("open_probe") or {}).get("complete", False) for u in units),
                           "probes": sorted(probes), "accepted_gaps": relied.get("accepted_gaps"),
                           "accepted_pids": relied.get("accepted_pids", 0)},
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


def accepted_summary(probe):
    """How many uninspectable identities an operator accepted, how many live processes matched them, and
    why; their executables stay local."""
    accepted = probe.get("accepted_gaps")
    return {"identities": len(accepted.get("identities", [])), "matched_pids": probe.get("accepted_pids", 0),
            "reason": accepted.get("reason")} if accepted else None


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
            "open_probe": {**plan["open_probe"], "accepted_gaps": accepted_summary(plan["open_probe"])},
            "allocated_measured": plan["allocated_measured"],
            "held_by_reason": dict(sorted(held.items())),
            "receipt_problems": [{"repo": repo, "path": path, "state": state, **({"blob": blob} if blob else {})}
                                 for (repo, path, state), blob in sorted(receipts.items())]}


def published(value, places):
    """value with every host path written relative to a placeholder, as "{workspace}/yuki-core/x", so
    published evidence names no home or workspace path. places: [(placeholder, path)], the most
    specific first. A path_hex is rewritten the same way, so it still names the text's exact bytes."""
    forms = [(placeholder, form) for placeholder, base in places
             for form in dict.fromkeys((str(base), Path(base).as_posix()))]

    def text(string):
        for placeholder, form in forms:
            string = string.replace(form, placeholder)
        return string

    def raw(hexed):
        data = bytes.fromhex(hexed)
        for placeholder, form in forms:
            if data.startswith(os.fsencode(form)):
                return (placeholder.encode() + data[len(os.fsencode(form)):]).hex()
        return hexed

    if isinstance(value, str):
        return text(value)
    if isinstance(value, list):
        return [published(item, places) for item in value]
    if isinstance(value, dict):
        return {text(key): raw(item) if key == "path_hex" else published(item, places) for key, item in value.items()}
    return value


def evidence_plan(plan, places):
    """The plan as CORE-059 publishes it: host paths through placeholders, and evidence_only set, so
    clean.py refuses to decide or apply it. The plan to apply is the native one `clean.py plan` writes."""
    return {"evidence_only": True, **published(plan, places)}


SOURCE_FILES = 35  # the original source bundle the taskbook was audited against


def manifest_check(source_dir):
    manifest = json.loads((source_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    missing, mismatched = [], []
    for entry in manifest["files"]:
        path = source_dir / entry["path"]
        if not path.is_file():
            missing.append(entry["path"])
        elif read_receipt(path)[0] != entry["sha256"]:
            mismatched.append(entry["path"])
    return {"file_count": len(manifest["files"]), "unique_count": len({e["path"] for e in manifest["files"]}),
            "declared_count": manifest["file_count"], "missing": missing, "mismatched": mismatched,
            "repos": manifest["repos"]}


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


def source_pin(pin):
    """The commit the taskbook was written from. A pin moved on along a drift chain keeps it as baseline_commit."""
    return pin.get("baseline_commit", pin["commit"])


def check_lock(lock, pins, manifest):
    """Problems with a source lock, checked against the taskbook pins and a fresh manifest_check."""
    problems = []
    for name, pin in pins["repositories"].items():
        entry = lock["repositories"].get(name, {})
        if entry.get("repository") != pin["repository"] or entry.get("commit") != source_pin(pin):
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
    bundle = lock.get("source_bundle")
    if not isinstance(bundle, dict) or not {"files", "missing", "mismatched"} <= set(bundle):
        problems.append("source bundle record is missing")
    elif bundle["missing"] or bundle["mismatched"]:
        problems.append("source bundle did not verify")
    elif bundle["files"] != SOURCE_FILES:
        problems.append(f"source bundle records {bundle['files']} files, not {SOURCE_FILES}")
    counts = {manifest["file_count"], manifest["unique_count"], manifest["declared_count"]}
    if counts != {SOURCE_FILES} or manifest["missing"] or manifest["mismatched"]:
        problems.append("the source bundle on disk does not verify")
    return problems


def workspace():
    """The folder holding the three repositories: the main checkout's parent, also when this file
    runs from one of its worktrees, or the one YUKI_V4_WORKSPACE names: a run in a container, from
    a snapshot, reaches its host's roots at the paths they have there."""
    if os.environ.get("YUKI_V4_WORKSPACE"):
        return Path(os.environ["YUKI_V4_WORKSPACE"])
    common = git(ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common.strip()).parent.parent if common else ROOT.parent


def host_name():
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def progress_text(repo):
    """origin/main's progress document; "" when it has none, None when git cannot tell."""
    if git(repo, "rev-parse", "--verify", "--quiet", "origin/main^{commit}") is None:
        return None
    listed = git(repo, "ls-tree", "--name-only", "origin/main", "docs/implementation-progress.md")
    if listed is None:
        return None
    if not listed.strip():
        return ""
    return git(repo, "show", "origin/main:docs/implementation-progress.md")


def progress_receipts(repo):
    """Receipts origin/main's progress document names; {} when it has none, None when git cannot tell."""
    text = progress_text(repo)
    return None if text is None else receipt_refs(text)


LATEST_INDEX = "verified-candidates.json"
REPO_UNREADABLE = "a registered repository whose .git is missing or cannot be read"


def latest_index(text):
    """The newest candidate index a progress document names, read by the receipt parser, with the
    digests it states for it; None when it names none. The document is newest first."""
    return next(((name, stated) for name, stated in receipt_refs(text or "").items()
                 if name.rsplit("/", 1)[-1] == LATEST_INDEX), None)


def latest_candidates(repo, text):
    """Packages the newest candidate index lists: the single latest Host set, which a cleanup leaves
    where it is. They count only when the index's bytes match the one digest the progress document
    declares for it and parse as {"candidates": [{"path": ..., "sha256": ...}, ...]}, and when each
    package resolves inside repo to a regular file holding the bytes its entry states. None in any
    other case: the latest is then unknown."""
    named = latest_index(text)
    if named is None:
        return []
    name, stated = named
    handle = open_regular(Path(repo) / name) if len(stated) == 1 and stated[0] else None
    if handle is None:
        return None
    with handle:
        data = handle.read()
    try:
        index = json.loads(data) if hashlib.sha256(data).hexdigest() == stated[0] else None
    except ValueError:
        return None
    candidates = index.get("candidates") if isinstance(index, dict) else None
    if not isinstance(candidates, list) or not all(
            isinstance(c, dict) and isinstance(c.get("path"), str) and c["path"]
            and isinstance(c.get("sha256"), str) and HEX64.fullmatch(c["sha256"]) for c in candidates):
        return None
    found, inside = [], Path(repo).resolve()
    for candidate in candidates:
        path = Path(candidate["path"])
        path = path if path.is_absolute() else Path(repo) / path
        if inside not in path.resolve().parents or read_receipt(path)[0] != candidate["sha256"].lower():
            return None
        found.append(path)
    return found


def latest_roots(repo, text):
    """Protected roots that keep the single latest candidate set where it is. None when the newest
    index cannot be confirmed: the latest is then unknown."""
    packages = latest_candidates(repo, text)
    if packages is None:
        return None
    # The index stays too: without it the next plan could not tell which packages are the latest.
    named = latest_index(text)
    index = [Path(repo) / named[0]] if named else []
    return [{"path": str(p), "kind": "protected", "reason": "single latest candidate"} for p in index + packages]


def repo_root(path):
    """A registered repository's checkout scanned with its receipts, followed by its single latest
    candidate set kept in place. One whose .git is missing or cannot be read is held whole, a protected
    root: nothing tells its receipts or its latest candidate from reclaimable output."""
    path = Path(path)
    try:
        present = (path / ".git").exists()
    except OSError:
        present = False
    if not present:
        return [{"path": str(path), "kind": "protected", "reason": REPO_UNREADABLE}]
    text = progress_text(path)
    latest = None if text is None else latest_roots(path, text)
    root = {"path": str(path), "kind": "git-repo", "receipts": receipt_refs(text) if text else {}}
    if text is None or latest is None:
        root["receipts_failed"] = True  # receipts or the latest candidate are unknown: hold artifacts
    return [root] + (latest or [])


def host_roots(host):
    """Every root a host's inventory scans, as this platform reaches it. roots.json is the one list of a
    host's repositories, scanned areas, protected roots and toolchains; budget and clean read the same
    list. host: macos, windows or linux; hjw is both of the last two."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import budget  # budget imports this module, so it is read here, not at import time
    cfg = budget.host(budget.load_roots(), "mac" if host == "macos" else "hjw")
    roots = [r for path in cfg["repos"].values() for r in repo_root(path)]
    roots += [dict(item, path=str(item["path"])) for item in cfg["scan"]]
    roots += [{"path": str(p), "kind": "protected", "reason": cfg["reasons"].get(str(p), "protected in roots.json")}
              for p in cfg["protected"]]
    return roots + [{"path": str(p), "kind": "toolchain"} for p in cfg["toolchains"]]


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
        if live != source_pin(pin):
            raise SystemExit(f"{name}: origin/main is {live or 'unknown'}, pin is {source_pin(pin)}")
        repositories[name] = {"repository": pin["repository"], "commit": source_pin(pin),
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
    problems = check_lock(lock, pins, manifest)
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
