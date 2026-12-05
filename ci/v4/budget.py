"""K16 capacity guard: one active build slot per host, four exact measurements per stage.

ci/v4/budget-policy.json and ci/v4/roots.json are the only sources; the extensions and
Desktop repositories read them through YUKI_V4_POLICY_PATH and YUKI_V4_ROOTS_PATH.

python ci/v4/budget.py observe [--host mac]   # one complete observation of this host
python ci/v4/budget.py env [--host mac]       # the controlled environment, as JSON
"""

import argparse
import contextlib
import datetime
import errno
import inspect
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path, PureWindowsPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import inventory  # noqa: E402


class Busy(Exception):
    """Another build holds this host's slot."""


def load_policy(path=None):
    path = Path(path or os.environ.get("YUKI_V4_POLICY_PATH") or HERE / "budget-policy.json")
    return json.loads(path.read_text(encoding="utf-8"))


def load_roots(path=None):
    path = Path(path or os.environ.get("YUKI_V4_ROOTS_PATH") or HERE / "roots.json")
    return json.loads(path.read_text(encoding="utf-8"))


def expand(text, workspace=None):
    return Path(expand_text(text, workspace))


def expand_text(text, workspace=None):
    if "{workspace}" in text:
        text = text.replace("{workspace}", str(workspace or inventory.workspace()))
    return text.replace("{home}", str(Path.home()))


def portable(text, workspace=None):
    """text with this machine's workspace and home directory written as {workspace} and {home}, the
    placeholders expand() fills back in, so committed evidence names no machine's paths."""
    places = [(str(workspace or inventory.workspace()), "{workspace}"), (str(Path.home()), "{home}")]
    for real, mark in sorted(places, key=lambda place: len(place[0]), reverse=True):
        text = re.sub(re.escape(real) + r"(?=[\\/]|$)", lambda _: mark, text)
    return text


def view(text, views):
    """A roots.json path as this platform reaches it: unchanged when it is written for this platform,
    else rewritten through the longest matching prefix of views."""
    native = PureWindowsPath(text).drive if platform_name() == "windows" else text.startswith("/")
    if not native:
        for prefix in sorted(views, key=len, reverse=True):
            if text.startswith(prefix):
                return views[prefix] + text[len(prefix):]
    return text


def host(roots, name=None, workspace=None):
    """One host's entry with placeholders expanded and every path as this platform reaches it.
    name defaults to this machine's host. measured lists each platform's controlled root and
    transfer directory once, as text: a root only another platform can read is "wsl://DISTRO/path".
    With the repositories' build output they make the host's K16 total."""
    name = name or current_host()
    entry = roots["hosts"][name]
    key = platform_key(entry)
    views = entry["platforms"][key].get("views", {})

    def place(text):
        return expand(view(text, views), workspace)
    measured = []
    for spec in entry["platforms"].values():
        for root in (expand_text(view(spec[k], views), workspace) for k in ("controlled_root", "temp_root", "transfer")
                     if k in spec):
            if root not in measured:
                measured.append(root)
    return {
        "name": name,
        "platforms": {p: {k: (expand(v, workspace) if k in ("controlled_root", "temp_root", "transfer") else v)
                          for k, v in spec.items()} for p, spec in entry["platforms"].items()},
        "controlled_root": place(entry["platforms"][key]["controlled_root"]),
        # Temporaries may need a filesystem the controlled root's volume lacks (hard links, modes).
        "temp_root": place(entry["platforms"][key].get("temp_root") or entry["platforms"][key]["controlled_root"]),
        "measured": measured,
        "repos": {k: place(v) for k, v in entry["repos"].items()},
        "protected": [place(p) for p in entry["protected"]],
        "toolchains": [place(p) for p in entry["toolchains"]],
        # What the inventory scans besides the repositories, and why each protected root is kept.
        "scan": [dict(item, path=place(item["path"])) for item in entry.get("scan", [])],
        "reasons": {str(place(k)): v for k, v in entry.get("reasons", {}).items()},
        "archive": place(entry["archive"]),
        "lock": place(entry["lock"][key] if isinstance(entry["lock"], dict) else entry["lock"]),
    }


def platform_name():
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def platform_key(entry):
    """This machine's platform within a host entry, or the entry's first one when it is described remotely."""
    return platform_name() if platform_name() in entry["platforms"] else next(iter(entry["platforms"]))


def current_host():
    named = os.environ.get("YUKI_V4_HOST")
    if named:
        return named
    return "mac" if sys.platform == "darwin" else "hjw"


TEMPORARY = ("TMPDIR", "TEMP", "TMP")


def controlled_env(policy, root, temp_root=None):
    """Every cache, temporary and output variable, pointing inside root; temporaries inside
    temp_root when the host gives one. Directories are created."""
    env = {}
    for name, relative in policy["controlled_env"].items():
        path = Path(temp_root if temp_root and name.upper() in TEMPORARY else root) / relative
        path.mkdir(parents=True, exist_ok=True)
        env[name] = str(path)
    return env


def check_env(env, policy, root, temp_root=None):
    """Problems with env: a required variable missing or relative, or a path that resolves outside
    root (outside temp_root, for a temporary, when the host gives one). A relative path would
    resolve against each child's own working directory."""
    problems = []
    for name in policy["required_env"]:
        value = env.get(name)
        if not value:
            problems.append(f"{name} is not set")
            continue
        if not Path(value).is_absolute():
            problems.append(f"{name} is a relative path: {value}")
            continue
        resolved = Path(value).resolve()
        allowed = [Path(root).resolve()]
        if temp_root and name.upper() in TEMPORARY:
            allowed.append(Path(temp_root).resolve())
        if not any(resolved == inside or inside in resolved.parents for inside in allowed):
            problems.append(f"{name} resolves outside the controlled root: {resolved}")
    return problems


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def alive(pid):
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def write_json(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2)
    os.replace(temporary, path)


class Lease:
    """The host's single build slot, shared by Windows and WSL processes through plain files only.

    lease.json names the holder and its token. It is written whole to a temporary file and
    published with an exclusive hard link, so it is never empty, and it is never rewritten.
    Only its holder writes beat-<token>.json (heartbeat and open stages). Every removal of
    lease.json happens under the guard file after a byte-for-byte recheck, so a waiter acting
    on what it read earlier never removes a newer holder. A stale lease is moved aside; the
    next holder closes its stages and clears the temporary files before using the slot."""

    def __init__(self, directory, owner, policy, temporary=None):
        self.directory = Path(directory)
        self.owner = owner
        self.policy = policy["lease"]
        self.temporary = [Path(t) for t in (temporary or [self.directory / "tmp"])]
        self.path = self.directory / "lease.json"
        self.guard = self.directory / "guard"
        self.log = self.directory / "lease-log.jsonl"
        self.token = uuid.uuid4().hex
        self.beat = self.directory / f"beat-{self.token}.json"
        self.held = False
        self.recovery = None
        self._stages = []
        self._reasons = {}
        self._stop = threading.Event()
        self._writing = threading.Lock()
        self._beat_thread = None

    def record(self, event, **extra):
        with open(self.log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": now(), "event": event, "owner": self.owner,
                                     "platform": platform_name(), **extra}) + "\n")

    def state(self):
        return {"token": self.token, "owner": self.owner, "platform": platform_name(),
                "machine": socket.gethostname(), "pid": os.getpid(), "started": now(), "heartbeat": time.time()}

    def _publish(self, target, content):
        """Create target with content, or return False when it exists. Where the volume has hard
        links, target is never seen empty. Without them (exFAT) it is created exclusively, then
        written, and stale() reads it as busy while it is half written."""
        temporary = self.directory / f"{target.name}.{self.token}.tmp"
        temporary.write_bytes(content)
        try:
            os.link(temporary, target)
            return True
        except FileExistsError:
            return False
        except OSError as error:
            if error.errno not in LINKLESS:
                raise
        finally:
            temporary.unlink(missing_ok=True)
        return exclusive(target, content)

    def stale(self, seen, path=None):
        """Why the lease (or guard) whose bytes are seen is stale, or None while its holder may live."""
        path = path or self.path
        holder = parse(seen)
        if holder is None:
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                return None
            return "unreadable lease" if age > self.policy["stale_seconds"] else None
        same_machine = holder.get("machine") == socket.gethostname() and holder.get("platform") == platform_name()
        pid = holder.get("pid")
        if same_machine and isinstance(pid, int) and pid > 0 and not alive(pid):
            return "process gone"
        beat = holder.get("heartbeat", 0)
        if holder.get("token"):
            try:
                beat = max(beat, json.loads(self.directory.joinpath(f"beat-{holder['token']}.json")
                                            .read_bytes())["heartbeat"])
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError):
                return None  # a heartbeat being replaced; judge it on the next pass
        if time.time() - beat > self.policy["stale_seconds"]:
            return "heartbeat expired"
        return None

    def acquire(self, timeout=0):
        """Take the slot, waiting up to timeout seconds. Returns the recovery record, or None."""
        self.directory.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        while not self._publish(self.path, json.dumps(self.state()).encode()):
            seen = read(self.path)
            if seen is None:
                continue
            reason = self.stale(seen)
            if reason:
                if not self._move_aside(seen, reason):
                    time.sleep(0.05)  # another process holds the guard
                continue
            if time.monotonic() >= deadline:
                holder = parse(seen) or {}
                self.record("busy", holder=holder.get("owner"))
                raise Busy(f"slot held by {holder.get('owner')} on {holder.get('platform')}")
            time.sleep(0.2)
        self.held = True
        self._write_beat()
        self.recovery = self._recover()
        self.record("acquired", recovered=bool(self.recovery))
        self._beat_thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._beat_thread.start()
        return self.recovery

    @contextlib.contextmanager
    def _guarded(self):
        """Yield True while this process alone holds the guard, False when another one does."""
        mine = json.dumps(self.state()).encode()
        if not self._publish(self.guard, mine):
            seen = read(self.guard)
            if seen is not None and self.stale(seen, self.guard):
                aside = self._take(self.guard, seen, "guard")
                if aside:
                    settle(os.unlink, aside)
                    self.record("guard recovered", holder=(parse(seen) or {}).get("owner"))
            yield False
            return
        try:
            yield True
        finally:
            if read(self.guard) == mine:
                settle(os.unlink, self.guard)

    def _take(self, path, seen, kind):
        """Move path aside if it still holds exactly the bytes seen; put back anything else."""
        aside = self.directory / f"stale-{uuid.uuid4().hex}.{kind}"
        try:
            settle(os.rename, path, aside)
        except FileNotFoundError:
            return None
        if aside.read_bytes() == seen:
            return aside
        try:
            os.link(aside, path)
        except FileExistsError:
            pass
        except OSError as error:
            if error.errno not in LINKLESS:
                raise
            exclusive(path, aside.read_bytes())
        settle(os.unlink, aside)
        self.record("moved back", kind=kind)
        return None

    def _move_aside(self, seen, reason):
        """Under the guard, move the lease aside when it is still exactly the stale one seen.
        False when the guard is busy."""
        with self._guarded() as alone:
            if not alone:
                return False
            if read(self.path) == seen and self.stale(seen):
                aside = self._take(self.path, seen, "json")
                if aside:
                    self.record("moved aside", stale_owner=(parse(seen) or {}).get("owner"), reason=reason)
                    self._reasons[aside.name] = reason
            return True

    def _recover(self):
        """Close the stages and clear the temporaries of every lease moved aside. Runs as the holder."""
        result = None
        for aside in sorted(self.directory.glob("stale-*.json")):
            holder = parse(read(aside) or b"") or {}
            stages = list(holder.get("open_stages", []))
            if holder.get("token"):
                beat = self.directory / f"beat-{holder['token']}.json"
                with contextlib.suppress(OSError, ValueError):
                    stages += json.loads(beat.read_bytes()).get("open_stages", [])
                with contextlib.suppress(FileNotFoundError):
                    settle(os.unlink, beat)
            result = {"stale_owner": holder.get("owner"), "reason": self._reasons.pop(aside.name, "moved aside"),
                      "aborted_stages": stages}
            try:
                result["cleared_temporary_entries"] = sum(empty(d) for d in self.temporary)
            except OSError as error:
                result["temporary_refused"] = str(error)
            self.record("recovered", **result)
            settle(os.unlink, aside)
        return result

    def _write_beat(self):
        with self._writing:
            if self.held:
                for attempt in range(5):
                    try:
                        write_json(self.beat, {"heartbeat": time.time(), "open_stages": list(self._stages)})
                        return
                    except PermissionError:  # Windows: a waiter is reading the old heartbeat
                        time.sleep(0.05)

    def _heartbeat(self):
        while not self._stop.wait(self.policy["heartbeat_seconds"]):
            try:
                if (parse(read(self.path) or b"") or {}).get("token") != self.token:
                    self.record("lost", reason="the lease is no longer this holder's")
                    return
                self._write_beat()
            except OSError:
                continue

    def open_stage(self, name):
        self._stages.append(name)
        self._write_beat()

    def close_stage(self, name):
        if name in self._stages:
            self._stages.remove(name)
        self._write_beat()

    def release(self):
        """Stop the heartbeat, then remove the lease only while it is still this holder's."""
        if not self.held:
            return
        self._stop.set()
        if self._beat_thread:
            self._beat_thread.join()
        with self._writing:
            self.held = False
        mine = False
        while True:
            with self._guarded() as alone:
                if alone:
                    mine = (parse(read(self.path) or b"") or {}).get("token") == self.token
                    if mine:
                        settle(os.unlink, self.path)
                    break
            time.sleep(0.05)
        with contextlib.suppress(FileNotFoundError):
            settle(os.unlink, self.beat)
        self.record("released" if mine else "lost", reason=None if mine else "replaced before release")

    def __enter__(self):
        self.acquire(timeout=self.policy.get("wait_seconds", 3600))
        return self

    def __exit__(self, *exc):
        self.release()


LINKLESS = (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM)  # os.link on a volume without hard links


def settle(operation, *args):
    """operation(*args), retried while Windows refuses it because another process has the file open
    for a moment, as every reader of the lease or guard does."""
    for attempt in range(40):
        try:
            return operation(*args)
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def exclusive(target, content):
    """Create target only if it does not exist, then write content. False when it exists."""
    try:
        handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0))
    except FileExistsError:
        return False
    with os.fdopen(handle, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    return True


def read(path):
    """path's bytes, or None when it does not exist. Windows refuses a read while another process
    renames the file; that passes within moments."""
    for attempt in range(40):
        try:
            return Path(path).read_bytes()
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def parse(data):
    """A lease or guard as a dict, or None when it is empty or not one."""
    try:
        value = json.loads(data)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def held_by(directory, token, policy):
    """The holder of directory's slot when token is its live lease; raises Busy otherwise."""
    probe = Lease(directory, "inherited", policy)
    seen = read(probe.path)
    holder = parse(seen or b"") or {}
    if not token or holder.get("token") != token or probe.stale(seen):
        raise Busy("the inherited build slot is not held by its token")
    return holder


def empty(directory, keep=()):
    """Remove every entry of a controlled-root directory except those named in keep, and return how
    many went. Refused, removing nothing, when the directory is a link or junction or does not
    resolve to itself inside its parent."""
    directory = Path(directory)
    if not os.path.lexists(directory):
        return 0
    if inventory.is_link(directory) or directory.resolve() != directory.parent.resolve() / directory.name:
        raise OSError(f"{directory} is a link or leaves its parent; nothing removed")
    removed = 0
    for child in directory.iterdir():
        if child.name not in keep:
            inventory_remove(child)
            removed += 1
    return removed


REGENERABLE = ("CARGO_TARGET_DIR", "YUKI_E2E_OUTPUT", "TMPDIR")


def reclaim(policy, root, keep=None, temp_root=None):
    """The warning-line reclaim: empty the controlled root's build targets, end-to-end output and
    temporaries, and remove each run directory but keep's. Run directories are named by their
    holder's lease token and only the slot holder calls this, so every other run has finished
    or died; a run still waiting for the slot has no directory yet."""
    root = Path(root)
    removed = sum(empty(Path(temp_root if temp_root and name in TEMPORARY else root) / policy["controlled_env"][name])
                  for name in REGENERABLE)
    return removed + empty(root / "runs", keep={keep})


def inventory_remove(path):
    """Delete path without following links: a link is removed, never its target."""
    path = Path(path)
    if inventory.is_link(path):
        if os.path.isjunction(path):
            os.rmdir(path)
        else:
            path.unlink()
    elif path.is_dir():
        for child in path.iterdir():
            inventory_remove(child)
        path.rmdir()
    elif path.exists():
        path.unlink()


def stage(name, run, measure, policy, reclaim=None, cleanup=None, interval=None, lease=None):
    """Run one stage between exact observations: before it, at least one while it runs, after it and
    after cleanup. Any observation over H fails the stage for good, and so does a failed
    measurement, reclaim, run or cleanup; each still yields a complete record."""
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    interval = policy["observation"]["interval_seconds"] if interval is None else interval
    record = {"stage": name, "h_bytes": h, "warning_bytes": warn, "started": now(), "observations": [],
              "reclaimed": False, "problems": []}

    def observe(label):
        try:
            value = int(measure())
        except Exception as error:  # a failed measurement is recorded, never read as zero
            record["problems"].append(f"missing {label}: {error}")
            return None
        record["observations"].append({"at": label, "bytes": value, "time": now()})
        return value

    def attempt(label, action):
        try:
            action()
            return True
        except Exception as error:
            record["problems"].append(f"{label} failed: {error}")
            return False

    if lease:
        attempt("opening the stage", lambda: lease.open_stage(name))
    before = observe("pre_stage")
    if before is not None and before > warn and reclaim:
        record["reclaimed"] = attempt("reclaim", reclaim)
        before = observe("pre_stage_after_reclaim")
    record["pre_stage"] = before
    record["post_stage"] = None
    if before is not None and before > h:
        record["problems"].append("over H before the stage; the stage did not run")
    if before is not None and not record["problems"]:
        stop, sampling = threading.Event(), threading.Event()

        def sample():  # the first observation starts as the stage does, however short it is
            sampling.set()
            observe("during")
            while interval and not stop.wait(interval):
                observe("during")
        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        sampling.wait()
        try:
            attempt("stage", run)
        finally:
            stop.set()
            sampler.join()
        record["post_stage"] = observe("post_stage")
    if cleanup:
        attempt("cleanup", cleanup)
    record["post_cleanup"] = observe("post_cleanup")
    if lease:
        attempt("closing the stage", lambda: lease.close_stage(name))
    values = [o["bytes"] for o in record["observations"]]
    record["peak_observed"] = max(values) if values else None
    record["over_h"] = any(v > h for v in values)
    record["status"] = "fail" if record["over_h"] or record["problems"] else "pass"
    record["finished"] = now()
    return record


def validate(record, policy):
    """Why a stage record is not evidence of its status: each stated measurement must be the one
    observed, an observation must fall inside the stage, and peak, over_h and status must follow
    from the full observation list."""
    observations = record.get("observations")
    if not isinstance(observations, list) or not all(
            isinstance(o, dict) and type(o.get("bytes")) is int for o in observations):
        return ["observations are missing or malformed"]

    def at(*labels):
        return [o["bytes"] for o in observations if o.get("at") in labels]
    problems = []
    for key, found in (("pre_stage", at("pre_stage_after_reclaim") or at("pre_stage")),
                       ("post_stage", at("post_stage")), ("post_cleanup", at("post_cleanup"))):
        if not found or record.get(key) != found[-1]:
            problems.append("missing " + key if not found else key + " is not its observation")
    if not at("during"):
        problems.append("no observation while the stage ran")
    values = [o["bytes"] for o in observations]
    if record.get("peak_observed") != (max(values) if values else None):
        problems.append("peak_observed is not the largest observation")
    over = any(v > policy["hard_limit_bytes"] for v in values)
    if record.get("over_h") is not over:
        problems.append("over_h does not follow from the observations")
    if record.get("status") != ("fail" if over or record.get("problems") else "pass"):
        problems.append("status does not follow from the observations and problems")
    return problems


def walk(paths):
    """Logical and allocated bytes under paths, links and junctions never followed and a file with
    several names counted once, with every entry that could not be read."""
    total = {"logical": 0, "allocated": 0, "unreadable": []}
    seen, stack = set(), [str(p) for p in paths]
    while stack:
        path = stack.pop()
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            total["unreadable"].append(path)
            continue
        if stat.S_ISLNK(info.st_mode) or os.path.isjunction(path):
            continue
        if stat.S_ISDIR(info.st_mode):
            try:
                stack.extend(os.path.join(path, name) for name in os.listdir(path))
            except OSError:
                total["unreadable"].append(path)
            continue
        if info.st_nlink > 1:
            if (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
        blocks = getattr(info, "st_blocks", None)
        total["logical"] += info.st_size
        total["allocated"] += info.st_size if blocks is None else blocks * 512
    return total


# walk() as a script for another platform's Python: each argument must be a directory there.
WALK_SCRIPT = ("import json, os, stat, sys\n" + inspect.getsource(walk) +
               "total = walk(sys.argv[1:])\n"
               "total['unreadable'] += [p for p in sys.argv[1:] if not os.path.isdir(p)]\n"
               "print(json.dumps(total))\n")
WSL = "wsl://"


def walk_in_wsl(cfg, distribution, paths):
    """walk() run inside a WSL distribution of this host, for roots Windows cannot read itself."""
    spec = next(s for s in cfg["platforms"].values() if s.get("wsl_distribution") == distribution)
    done = subprocess.run([spec["wsl_exe"], "--distribution", distribution, "--user", spec["wsl_user"], "--exec",
                           "python3.12", "-", *paths], input=WALK_SCRIPT.encode(), capture_output=True, timeout=900)
    if done.returncode:
        raise OSError(f"cannot measure {paths} in {distribution}: "
                      + done.stderr.decode("utf-8", errors="replace").strip()[-300:])
    return json.loads(done.stdout.decode("utf-8").strip().splitlines()[-1])


def observe_host(cfg):
    """One complete observation of the host: each controlled root and transfer directory in
    cfg["measured"], reached once from this side, plus every ignored, untracked and linked-worktree
    path of its repositories. Tracked source and .git are not build output. A root that cannot be
    reached, a directory git cannot open or any unreadable entry fails the observation; nothing
    is counted as zero."""
    paths, elsewhere = [], {}
    for top in cfg["measured"]:
        if top.startswith(WSL):
            distribution, _, inside = top[len(WSL):].partition("/")
            elsewhere.setdefault(distribution, []).append("/" + inside)
        elif not Path(top).is_dir():
            raise OSError(f"cannot reach {top}")
        else:
            paths.append(Path(top))
    for repo in cfg["repos"].values():
        if not (repo / ".git").exists():
            continue
        entries = inventory.status_entries(repo, "--ignored=traditional", "--untracked-files=normal")
        trees = inventory.worktrees(repo)
        if entries is None or trees is None:
            raise OSError("git cannot read " + repo.name)
        sealed = [rel for code, rel in entries if code == "!?"]
        if sealed:
            raise OSError(f"git cannot open {sealed[0]} in {repo.name}")
        paths += [repo / rel.rstrip("/") for code, rel in entries if code in ("!!", "??")]
        paths += [Path(w["worktree"]) for w in trees if repo.resolve() not in Path(w["worktree"]).resolve().parents]
    unique = inventory.outermost([{"path": str(p), "kind": "path", "classification": "keep", "reasons": []}
                                  for p in paths])
    totals = [walk(u["path"] for u in unique)]
    totals += [walk_in_wsl(cfg, distribution, inside) for distribution, inside in elsewhere.items()]
    unreadable = [p for total in totals for p in total["unreadable"]]
    if unreadable:
        raise OSError(f"{len(unreadable)} entries could not be read, first {unreadable[0]}")
    return max(sum(t["logical"] for t in totals), sum(t["allocated"] for t in totals))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["observe", "env"])
    parser.add_argument("--host")
    args = parser.parse_args()
    policy, cfg = load_policy(), host(load_roots(), args.host)
    if args.command == "env":
        print(json.dumps(controlled_env(policy, cfg["controlled_root"], cfg["temp_root"]), indent=2))
        return 0
    started = time.monotonic()
    total = observe_host(cfg)
    print(json.dumps({"host": cfg["name"], "bytes": total, "h_bytes": policy["hard_limit_bytes"],
                      "over_h": total > policy["hard_limit_bytes"], "seconds": round(time.monotonic() - started, 1)}))
    return 0


if __name__ == "__main__":
    with contextlib.suppress(BrokenPipeError):
        sys.exit(main())
