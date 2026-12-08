"""Source identity shared by checkout and verified Windows snapshots."""

import hashlib
import json
import subprocess
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *args, none=None):
    """What git args says of root, or None when it exits with none, its own answer that there is nothing to say.
    Any other failure raises: what git could not say is never read as empty."""
    # --no-optional-locks: reading the identity must not refresh and rewrite .git/index.
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args], capture_output=True)
    if none is not None and result.returncode == none:
        return None
    if result.returncode:
        raise ValueError(f"git {' '.join(args)} exited {result.returncode} in {root}: "
                         + result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout.decode("utf-8").strip()


def source_identity(root):
    root = Path(root)
    snapshot = root / ".yuki-source.json"
    if snapshot.exists():
        source = json.loads(snapshot.read_text(encoding="utf-8"))
        for name, expected in source["files"].items():
            path = root / name
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("source path escapes snapshot")
            if digest(path.read_bytes()) != expected:
                raise ValueError("source hash mismatch: " + name)
        encoded = json.dumps(source["files"], sort_keys=True).encode()
        if digest(encoded) != source["tree_sha256"]:
            raise ValueError("source tree digest mismatch")
        return source
    files = {}
    for name in listed(root):
        path = root / name
        if not path.is_file() or path.is_symlink():
            raise ValueError("source must be a regular file: " + name)
        files[name] = digest(path.read_bytes())
    return dict(head(root), tree_sha256=digest(json.dumps(files, sort_keys=True).encode()), files=files)


def listed(root):
    """The files of root's source identity, as git lists them: tracked and untracked, never ignored."""
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        capture_output=True, check=True,
    )
    return sorted(set(result.stdout.decode("utf-8").split("\0")) - {""})


def head(root):
    """root's commit, its branch (None for a detached HEAD), and whether the checkout differs from it: the rest of its
    source identity. A git command here that fails raises, so a checkout git cannot describe has no identity."""
    return {
        "commit": git(root, "rev-parse", "--verify", "HEAD"),
        "branch": git(root, "symbolic-ref", "-q", "--short", "HEAD", none=1),  # 1: HEAD is detached
        "dirty": bool(git(root, "status", "--porcelain", "--untracked-files=normal")),
    }
