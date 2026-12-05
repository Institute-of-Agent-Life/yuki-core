"""K16 capacity guard: one active build slot per host, four exact measurements per stage.

ci/v4/budget-policy.json and ci/v4/roots.json are the only sources; the extensions and
Desktop repositories read them through YUKI_V4_POLICY_PATH and YUKI_V4_ROOTS_PATH.

python ci/v4/budget.py observe [--host mac]   # one complete observation of this host
python ci/v4/budget.py env [--host mac]       # the controlled environment, as JSON
"""

import argparse
import contextlib
import datetime
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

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
    workspace = Path(workspace or inventory.workspace())
    return Path(text.replace("{workspace}", str(workspace)).replace("{home}", str(Path.home())))


def host(roots, name=None, workspace=None):
    """One host's entry with placeholders expanded. name defaults to this machine's host."""
    name = name or current_host()
    entry = roots["hosts"][name]
    return {
        "name": name,
        "platforms": {p: {k: (expand(v, workspace) if k in ("controlled_root", "transfer") else v)
                          for k, v in spec.items()} for p, spec in entry["platforms"].items()},
        "controlled_root": expand(entry["platforms"][platform_key(entry)]["controlled_root"], workspace),
        "repos": {k: expand(v, workspace) for k, v in entry["repos"].items()},
        "protected": [expand(p, workspace) for p in entry["protected"]],
        "toolchains": [expand(p, workspace) for p in entry["toolchains"]],
        "archive": expand(entry["archive"], workspace),
        "lock": expand(entry["lock"][platform_key(entry)] if isinstance(entry["lock"], dict) else entry["lock"],
                       workspace),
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


def controlled_env(policy, root):
    """Every cache, temporary and output variable, pointing inside root. Directories are created."""
    root = Path(root)
    env = {}
    for name, relative in policy["controlled_env"].items():
        path = root / relative
        path.mkdir(parents=True, exist_ok=True)
        env[name] = str(path)
    return env


def check_env(env, policy, root):
    """Problems with env: a required variable missing, or a path that resolves outside root."""
    problems = []
    inside = Path(root).resolve()
    for name in policy["required_env"]:
        value = env.get(name)
        if not value:
            problems.append(f"{name} is not set")
            continue
        resolved = Path(value).resolve()
        if resolved != inside and inside not in resolved.parents:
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
    """The host's single build slot: a lease file created exclusively in the lock directory.

    A holder whose process is gone on this machine, or whose heartbeat is older than the
    policy allows, is stale; the next owner closes its open stages and clears its
    temporary files before taking the slot."""

    def __init__(self, directory, owner, policy, temporary=None):
        self.directory = Path(directory)
        self.owner = owner
        self.policy = policy["lease"]
        self.temporary = [Path(t) for t in (temporary or [self.directory / "tmp"])]
        self.path = self.directory / "lease.json"
        self.log = self.directory / "lease-log.jsonl"
        self.held = False
        self._stop = threading.Event()
        self._beat = None

    def record(self, event, **extra):
        with open(self.log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": now(), "event": event, "owner": self.owner,
                                     "platform": platform_name(), **extra}) + "\n")

    def state(self):
        return {"owner": self.owner, "platform": platform_name(), "machine": socket.gethostname(),
                "pid": os.getpid(), "started": now(), "heartbeat": time.time(), "open_stages": []}

    def stale(self, holder):
        same_machine = holder.get("machine") == socket.gethostname() and holder.get("platform") == platform_name()
        if same_machine and not alive(holder.get("pid", -1)):
            return "process gone"
        if time.time() - holder.get("heartbeat", 0) > self.policy["stale_seconds"]:
            return "heartbeat expired"
        return None

    def acquire(self, timeout=0):
        """Take the slot, waiting up to timeout seconds. Returns the recovery record, or None."""
        self.directory.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        recovery = None
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    holder = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    holder = {}
                reason = self.stale(holder) if holder else None
                if reason:
                    recovery = self.recover(holder, reason) or recovery
                    continue
                if time.monotonic() >= deadline:
                    self.record("busy", holder=holder.get("owner"))
                    raise Busy(f"slot held by {holder.get('owner')} on {holder.get('platform')}")
                time.sleep(0.2)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.state(), handle)
            self.held = True
            self.record("acquired", recovered=bool(recovery))
            self._beat = threading.Thread(target=self._heartbeat, daemon=True)
            self._beat.start()
            return recovery

    def recover(self, holder, reason):
        """Move the stale lease aside (only one recoverer wins), close its stages, clear temporaries."""
        aside = self.directory / f"lease.stale-{int(time.time() * 1000)}-{os.getpid()}.json"
        try:
            os.replace(self.path, aside)
        except FileNotFoundError:
            return None
        cleared = 0
        for directory in self.temporary:
            if directory.is_dir():
                for child in directory.iterdir():
                    inventory_remove(child)
                    cleared += 1
        result = {"stale_owner": holder.get("owner"), "reason": reason,
                  "aborted_stages": holder.get("open_stages", []), "cleared_temporary_entries": cleared}
        self.record("recovered", **result)
        aside.unlink()
        return result

    def _heartbeat(self):
        while not self._stop.wait(self.policy["heartbeat_seconds"]):
            self._update(lambda s: s.update(heartbeat=time.time()))

    def _update(self, change):
        try:
            current = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        change(current)
        write_json(self.path, current)

    def open_stage(self, name):
        self._update(lambda s: s["open_stages"].append(name))

    def close_stage(self, name):
        self._update(lambda s: s["open_stages"].remove(name) if name in s["open_stages"] else None)

    def release(self):
        if self.held:
            self._stop.set()
            self.path.unlink(missing_ok=True)
            self.held = False
            self.record("released")

    def __enter__(self):
        self.acquire(timeout=self.policy.get("wait_seconds", 3600))
        return self

    def __exit__(self, *exc):
        self.release()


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
    """Run one stage between exact observations. Any observation over H fails the stage for good."""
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

    def finish():
        values = [o["bytes"] for o in record["observations"]]
        record["peak_observed"] = max(values) if values else None
        record["over_h"] = any(v > h for v in values)
        record["status"] = "fail" if record["over_h"] or record["problems"] else "pass"
        record["finished"] = now()
        if lease:
            lease.close_stage(name)
        return record

    if lease:
        lease.open_stage(name)
    record["pre_stage"] = observe("pre_stage")
    if record["pre_stage"] is None:
        record.update(post_stage=None, post_cleanup=None)
        return finish()
    if record["pre_stage"] > warn and reclaim:
        reclaim()
        record["reclaimed"] = True
        record["pre_stage"] = observe("pre_stage_after_reclaim")
    if record["pre_stage"] is None or record["pre_stage"] > h:
        record["problems"].append("over H before the stage; the stage did not run")
        record.update(post_stage=None, post_cleanup=None)
        return finish()
    stop = threading.Event()

    def sample():
        while not stop.wait(interval):
            observe("during")
    sampler = threading.Thread(target=sample, daemon=True) if interval else None
    if sampler:
        sampler.start()
    try:
        run()
    except Exception as error:
        record["problems"].append(f"stage failed: {error}")
    finally:
        stop.set()
        if sampler:
            sampler.join()
    record["post_stage"] = observe("post_stage")
    try:
        if cleanup:
            cleanup()
    finally:
        record["post_cleanup"] = observe("post_cleanup")
    return finish()


def validate(record, policy):
    """A stage record is evidence only with all four measurements and a status that follows from them."""
    problems = []
    for key in ("pre_stage", "post_stage", "peak_observed", "post_cleanup"):
        if not isinstance(record.get(key), int):
            problems.append("missing " + key)
    if problems:
        return problems
    if record["peak_observed"] < max(record["pre_stage"], record["post_stage"], record["post_cleanup"]):
        problems.append("peak is lower than a recorded observation")
    over = record["peak_observed"] > policy["hard_limit_bytes"]
    if over != record.get("over_h") or (over and record.get("status") != "fail"):
        problems.append("status does not follow from the observations")
    return problems


def observe_host(cfg):
    """One complete observation: the controlled root, plus every ignored, untracked and
    linked-worktree path of the host's repositories. Tracked source and .git are not build output."""
    paths = [cfg["controlled_root"]]
    for repo in cfg["repos"].values():
        if not (repo / ".git").exists():
            continue
        entries = inventory.status_entries(repo, "--ignored=traditional", "--untracked-files=normal")
        trees = inventory.worktrees(repo)
        if entries is None or trees is None:
            raise OSError("git cannot read " + repo.name)
        paths += [repo / rel.rstrip("/") for code, rel in entries if code in ("!!", "??")]
        paths += [Path(w["worktree"]) for w in trees if repo.resolve() not in Path(w["worktree"]).resolve().parents]
    unique = inventory.outermost([{"path": str(p), "kind": "path", "classification": "keep", "reasons": []}
                                  for p in paths])
    m = inventory.measure([Path(u["path"]) for u in unique])
    if m["unreadable"]:
        raise OSError("part of the host could not be read")
    return max(m["logical"], m["allocated"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["observe", "env"])
    parser.add_argument("--host")
    args = parser.parse_args()
    policy, cfg = load_policy(), host(load_roots(), args.host)
    if args.command == "env":
        print(json.dumps(controlled_env(policy, cfg["controlled_root"]), indent=2))
        return 0
    started = time.monotonic()
    total = observe_host(cfg)
    print(json.dumps({"host": cfg["name"], "bytes": total, "h_bytes": policy["hard_limit_bytes"],
                      "over_h": total > policy["hard_limit_bytes"], "seconds": round(time.monotonic() - started, 1)}))
    return 0


if __name__ == "__main__":
    with contextlib.suppress(BrokenPipeError):
        sys.exit(main())
