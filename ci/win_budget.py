"""Disk accounting for Yuki Rust runs on ssh win. No access to other projects' data."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
import time

TOTAL_BYTES = 60_000_000_000
SLOT_BYTES = 3 * 1024**3
MOUNT = f"/tmp/yuki:rw,nosuid,nodev,exec,size={SLOT_BYTES},mode=1777"


def admission(before, reserve):
    if any(type(n) is not int or n < 0 for n in (before, reserve)) or before + reserve > TOTAL_BYTES:
        raise ValueError("Yuki Rust usage unknown or above 60 GB")
    return before + reserve


def storage_record(before, after, peak, trace, prior=0):
    """Recompute the receipt from a continuous trace and the independently sampled K16 peak."""
    admission(before, SLOT_BYTES)
    admission(after, 0)
    admission(prior, 0)
    if type(peak) is not int or not 0 <= peak <= SLOT_BYTES:
        raise ValueError("invalid K16 peak")
    if not isinstance(trace, dict) or trace.get("limit_bytes") != SLOT_BYTES:
        raise ValueError("missing or wrong Rust mount limit")
    samples = trace.get("samples")
    if not isinstance(samples, list) or len(samples) < 3:
        raise ValueError("missing in-flight storage measurements")
    previous = None
    for sample in samples:
        if not isinstance(sample, list) or len(sample) != 2:
            raise ValueError("invalid storage sample")
        stamp, used = sample
        if (type(stamp) is not int or stamp < 0 or type(used) is not int or not 0 <= used <= SLOT_BYTES
                or previous is not None and not 0 < stamp - previous <= 5_000_000_000):
            raise ValueError("lost storage observations or transient overrun")
        previous = stamp
    stamp, high = max(samples, key=lambda s: s[1])
    observed = max(before + max(peak, high), after)
    digest = hashlib.sha256(json.dumps(trace, sort_keys=True).encode()).hexdigest()
    return dict(scope="yuki-rust", limit_bytes=TOTAL_BYTES, before_bytes=before, after_bytes=after,
                reserved_bytes=SLOT_BYTES, peak_bytes=observed, previous_peak=prior,
                task_peak_bytes=max(observed, prior), started_ns=samples[0][0], ended_ns=samples[-1][0],
                sample_peak_ns=stamp, sample_count=len(samples), trace_sha256=digest)


def project_outputs(checkout):
    """All registered worktrees share this project budget, regardless of branch or Codex window."""
    def git(repo, *args):
        proc = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        return proc.stdout.decode("utf-8")

    common = Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    workspace = common.parent.parent
    paths = {Path.home()/".yk41", Path.home()/".yk41a", workspace/".yuki-v41"/"mac",
             workspace/".yuki-v41"/"archive", Path.home()/".yuki-v41"/"operator"/"evidence"}
    for name in ("yuki-core", "yuki-extensions", "Yuki-Desktop"):
        repo = workspace/name
        if not (repo / ".git").exists():
            raise ValueError("missing project checkout: " + name)
        for entry in git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
            if entry.startswith("worktree "):
                tree = Path(entry[9:])
                # Count the entire checkout, including ignored build directories at any depth.
                paths.add(tree)
    paths.add(Path.home() / ".yuki-v41" / "worktrees")
    return paths


class Journal:
    """One durable history across local checkouts, retries and all three repositories."""
    def __init__(self, path):
        self.path = Path(path)
        self.outputs = set()
        self.peak = 0

    def __enter__(self):
        import fcntl
        self.path.parent.mkdir(exist_ok=True, parents=True)
        self.file = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.file.seek(0)
            last = None
            for line in self.file:
                row = json.loads(line)
                if row["limit_bytes"] != TOTAL_BYTES:
                    raise ValueError("wrong Yuki storage history")
                self.peak = max(self.peak, admission(row["peak_bytes"], 0), admission(row["task_peak_bytes"], 0))
                last = row
                if row.get("output"):
                    self.outputs.add(Path(row["output"]))
            # The lock is exclusive. A start with no terminal entry is an interrupted attempt.
            if last and last["reason"] == "start":
                self.peak = max(self.peak, admission(last["peak_bytes"], last["reserved_bytes"]))
            return self
        except BaseException:
            self.file.close()
            raise

    def retained(self):
        # Count a file once even if two evidence directories overlap or use hard links.
        seen, total = set(), 0
        def failed(error):
            raise error
        roots = {p.absolute() for p in self.outputs}
        for root in roots:
            if any(parent in roots for parent in root.parents):
                continue
            try:
                root.lstat()
            except FileNotFoundError:
                continue
            if root.is_symlink() or not root.is_dir():
                raise ValueError("changed evidence directory")
            for base, dirs, files in os.walk(root, onerror=failed):
                if Path(base) == root:
                    info = root.stat()
                    total += max(info.st_size, info.st_blocks * 512)
                for name in dirs + files:
                    path = Path(base) / name
                    info = path.lstat()
                    # Do not charge a link target in another project or follow it.
                    if path.is_symlink():
                        total += info.st_size
                        continue
                    key = info.st_dev, info.st_ino
                    if key not in seen:
                        total += max(info.st_size, info.st_blocks * 512)
                        seen.add(key)
        return total

    def finish(self, stage, peak, reason, **data):
        self.peak = max(self.peak, peak)
        row = dict(stage=stage, at_ns=time.time_ns(), limit_bytes=TOTAL_BYTES, peak_bytes=peak,
                   task_peak_bytes=self.peak, reason=reason, **data)
        self.file.write(json.dumps(row, sort_keys=True) + "\n")
        self.file.flush()
        os.fsync(self.file.fileno())

    def __exit__(self, *exc):
        self.file.close()


def guest():
    """Sent over SSH as the container's supervisor before any project file is unpacked."""
    import json
    import os
    from pathlib import Path
    import signal
    import subprocess
    import sys
    import time

    root = Path("/tmp/yuki")
    limit = int(sys.argv[1])
    samples = []
    # Keep epoch timestamps in receipts, but measure gaps independently of VM clock corrections.
    epoch_offset = time.time_ns() - time.monotonic_ns()

    def measure():
        vfs = os.statvfs(root)
        now = epoch_offset + time.monotonic_ns()
        if vfs.f_blocks * vfs.f_frsize != limit or (samples and not 0 < now - samples[-1][0] <= 5_000_000_000):
            raise RuntimeError("lost Yuki Rust quota or monitor")
        used = (vfs.f_blocks - vfs.f_bfree) * vfs.f_frsize
        if not 0 <= used <= limit:
            raise RuntimeError("invalid Yuki Rust usage")
        if used >= 5 * 1024**3 // 2 and (not samples or samples[-1][1] < 5 * 1024**3 // 2):
            print(f"Yuki build slot reached 2.5 GiB: {used} bytes", file=sys.stderr, flush=True)
        samples.append([now, used])

    mounts = [s.split() for s in Path("/proc/self/mounts").read_text().splitlines()]
    if not any(row[1:3] == [str(root), "tmpfs"] for row in mounts):
        raise SystemExit("missing bounded Rust filesystem")
    measure()
    (root / "tmp").mkdir(exist_ok=True)
    child = subprocess.Popen(["sh", "-ec", sys.argv[2]], start_new_session=True, stdout=sys.stderr)
    try:
        measure()
        while True:
            try:
                code = child.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                measure()
        measure()
    except BaseException:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        raise
    out = root / "out"
    out.mkdir(exist_ok=True)
    with (out / "rust-usage.json").open("x") as body:
        json.dump(dict(limit_bytes=limit, samples=samples), body)
    subprocess.run(["tar", "-czf", "-", "-C", str(out), "."], check=True)
    sys.exit(code)
