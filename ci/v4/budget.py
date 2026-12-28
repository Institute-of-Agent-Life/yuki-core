"""K16 capacity guard: one active build slot per host, four exact measurements per stage.

ci/v4/budget-policy.json and ci/v4/roots.json are the only sources; the extensions and
Desktop repositories read them through YUKI_V4_POLICY_PATH and YUKI_V4_ROOTS_PATH.

python ci/v4/budget.py observe [--host mac]   # one complete observation of this host
python ci/v4/budget.py env [--host mac]       # the controlled environment, as JSON
python ci/v4/budget.py precheck --planned-bytes N --out FILE [--host mac]
                                              # refuse a stage whose known output would cross H
python3 ci/v4/budget.py contain OBSERVER [--tmpfs NAME=PATH]... [--downloads NAME=FROM] -- COMMAND...
                                              # in the arm64 container: run COMMAND, answering for
                                              # each tmpfs (ci/windows.py)
"""

import argparse
import contextlib
import datetime
import errno
import inspect
import json
import os
import platform
import re
import select
import shutil
import signal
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


class ForeignSlot(Exception):
    """An env root of the host names another slot than this lock's: this lock does not guard it."""


class Refused(Exception):
    """precheck() refused a stage before it began; record is the failing stage record."""

    def __init__(self, record):
        super().__init__("; ".join(record["problems"]))
        self.record = record


def policy_path():
    return Path(os.environ.get("YUKI_V4_POLICY_PATH") or HERE / "budget-policy.json")


def roots_path():
    return Path(os.environ.get("YUKI_V4_ROOTS_PATH") or HERE / "roots.json")


def load_policy(path=None):
    return json.loads(Path(path or policy_path()).read_text(encoding="utf-8"))


def load_roots(path=None):
    return json.loads(Path(path or roots_path()).read_text(encoding="utf-8"))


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


def public(text, token=None, workspace=None):
    """text as evidence that may be published shows it: written portably (under workspace, when the caller
    serves one other than this checkout's), and token, a lease's, which names a run's directory, masked."""
    text = portable(text, workspace)
    return text.replace(token, "<token>") if token else text


def view(text, views):
    """A roots.json path as this platform reaches it: unchanged when it is written for this platform,
    else rewritten through the longest matching prefix of views."""
    native = PureWindowsPath(text).drive if platform_name() == "windows" else text.startswith("/")
    if not native:
        for prefix in sorted(views, key=len, reverse=True):
            if text.startswith(prefix):
                return views[prefix] + text[len(prefix):]
    return text


def host(roots, name=None, workspace=None, platform=None):
    """One host's entry with placeholders expanded and every path as this platform reaches it.
    name defaults to this machine's host, and platform to this machine's platform there; a runner
    that holds the slot for a platform it starts in a container names it. measured lists each
    platform's controlled root and transfer directory once, as text: a root only another platform
    can read is "wsl://DISTRO/path". With the repositories' build output they make the host's K16 total."""
    name = name or current_host()
    entry = roots["hosts"][name]
    key = platform or platform_key(entry)
    views = entry["platforms"][key].get("views", {})

    def place(text):
        return expand(view(text, views), workspace)
    measured = []
    # The host's other platforms, inactive while this one holds the slot: their roots as text,
    # "wsl://DISTRO/path" when only that distribution can reach them.
    inactive = {p: {k: expand_text(view(spec.get(k) or spec["controlled_root"], views), workspace)
                    for k in ("controlled_root", "env_root")}
                for p, spec in entry["platforms"].items() if p != key}
    for p, spec in inactive.items():  # the lock as that platform reaches it, for a run there
        spec["lock"] = expand_text(entry["lock"][p] if isinstance(entry["lock"], dict) else entry["lock"], workspace)
    own = entry["platforms"][key]
    # What a platform switch never empties, as this platform reaches it.
    kept = [expand_text(view(t, views), workspace) for t in (
        *entry["protected"], *entry["toolchains"], entry["archive"], own["controlled_root"],
        own.get("env_root") or own["controlled_root"])]
    kept += [WSL + name + "/" for name in entry.get("protected_wsl_distributions", [])]
    for spec in entry["platforms"].values():
        for root in (expand_text(view(spec[k], views), workspace) for k in ("controlled_root", "env_root", "transfer")
                     if k in spec):
            if root not in measured:
                measured.append(root)
    return {
        "name": name,
        "workspace": None if workspace is None else str(workspace),  # given: what evidence writes as {workspace}
        "platforms": {p: {k: (expand(v, workspace) if k in ("controlled_root", "env_root", "transfer") else v)
                          for k, v in spec.items()} for p, spec in entry["platforms"].items()},
        "controlled_root": place(entry["platforms"][key]["controlled_root"]),
        # Caches, targets and temporaries may need a filesystem the controlled root's volume lacks.
        "env_root": place(entry["platforms"][key].get("env_root") or entry["platforms"][key]["controlled_root"]),
        "measured": measured,
        "inactive": inactive,
        "kept": kept,
        "platform": key,
        "repos": {k: place(v) for k, v in entry["repos"].items()},
        "protected": [place(p) for p in entry["protected"]],
        "toolchains": [place(p) for p in entry["toolchains"]],
        # What the inventory scans besides the repositories, and why each protected root is kept.
        "scan": [dict(item, path=place(item["path"])) for item in entry.get("scan", [])],
        "reasons": {str(place(k)): v for k, v in entry.get("reasons", {}).items()},
        "archive": place(entry["archive"]),
        "lock": place(entry["lock"][key] if isinstance(entry["lock"], dict) else entry["lock"]),
    }


def toolchain_env(cfg):
    """The settings this host gives its platform's builds, such as CARGO_BUILD_JOBS under a memory
    ceiling. Every entry point that takes the slot applies them, as the remote driver does."""
    return dict(cfg["platforms"][cfg["platform"]].get("toolchain_env", {}))


def platform_name():
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def platform_key(entry):
    """This machine's platform within a host entry: its architecture's own where the host names one (the
    Mac's linux-aarch64, which runs in Docker), else its system's, else the entry's first one when it is
    described remotely."""
    names = (platform_name() + "-" + platform.machine(), platform_name())
    return next((key for key in names if key in entry["platforms"]), next(iter(entry["platforms"])))


def current_host():
    named = os.environ.get("YUKI_V4_HOST")
    if named:
        return named
    return "mac" if sys.platform == "darwin" else "hjw"


def controlled_env(policy, root, env_root=None):
    """Every cache, temporary and output variable, pointing inside env_root when the host gives one,
    else inside root. Each directory is made by make_real_dir(), so a root reached through a link
    is refused before anything is made."""
    top = make_real_dir(env_root or root)
    return {name: str(make_real_dir(top / relative)) for name, relative in policy["controlled_env"].items()}


def check_env(env, policy, root, env_root=None):
    """Problems with env: the controlled or environment root not a directory reached without links,
    a required variable missing or relative, or a path that resolves outside env_root when the host
    gives one, else outside root. A relative path would resolve against each child's own working
    directory."""
    problems = []
    for top in dict.fromkeys((str(root), str(env_root or root))):
        try:
            real_dir(top)
        except OSError as error:
            problems.append(str(error))
    inside = Path(env_root or root).resolve()
    for name in policy["required_env"]:
        value = env.get(name)
        if not value:
            problems.append(f"{name} is not set")
            continue
        if not Path(value).is_absolute():
            problems.append(f"{name} is a relative path: {value}")
            continue
        resolved = Path(value).resolve()
        if resolved != inside and inside not in resolved.parents:
            problems.append(f"{name} resolves outside the controlled environment: {resolved}")
    return problems


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


_WIN = None


def _win():
    """ctypes, wintypes and kernel32 with the signatures the lease uses (Windows only)."""
    global _WIN
    if _WIN is None:
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, boolean = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        for name, restype, argtypes in (
                ("CreateJobObjectW", handle, (ctypes.c_void_p, wintypes.LPCWSTR)),
                ("OpenJobObjectW", handle, (dword, boolean, wintypes.LPCWSTR)),
                ("QueryInformationJobObject", boolean, (handle, ctypes.c_int, ctypes.c_void_p, dword, ctypes.c_void_p)),
                ("AssignProcessToJobObject", boolean, (handle, handle)),
                ("TerminateJobObject", boolean, (handle, wintypes.UINT)),
                ("OpenProcess", handle, (dword, boolean, dword)),
                ("GetExitCodeProcess", boolean, (handle, ctypes.POINTER(dword))),
                ("GetProcessTimes", boolean, (handle,) + (ctypes.POINTER(ctypes.c_ulonglong),) * 4),
                ("DuplicateHandle", boolean, (handle, handle, handle, ctypes.POINTER(handle), dword, boolean, dword)),
                ("GetCurrentProcess", handle, ()),
                ("CloseHandle", boolean, (handle,))):
            function = getattr(kernel, name)
            function.restype, function.argtypes = restype, argtypes
        _WIN = ctypes, wintypes, kernel
    return _WIN


def alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        ctypes, wintypes, kernel = _win()
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = wintypes.DWORD()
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


def process_start(pid):
    """When process pid started, as text, or None when this platform cannot tell. A later process
    given the same pid has another start."""
    try:
        if sys.platform == "linux":
            with open(f"/proc/{pid}/stat", "rb") as handle:
                return handle.read().rsplit(b")", 1)[1].split()[19].decode()  # field 22, starttime
        if sys.platform == "darwin":
            import ctypes
            import struct
            mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
            info, size = ctypes.create_string_buffer(1024), ctypes.c_size_t(1024)
            if ctypes.CDLL(None).sysctl(mib, 4, info, ctypes.byref(size), None, 0) or size.value < 16:
                return None
            return "{}.{:06d}".format(*struct.unpack_from("qi", info, 0))  # kp_proc.p_starttime
        if os.name == "nt":
            ctypes, wintypes, kernel = _win()
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                times = [ctypes.c_ulonglong() for _ in range(4)]
                return str(times[0].value) if kernel.GetProcessTimes(handle, *map(ctypes.byref, times)) else None
            finally:
                kernel.CloseHandle(handle)
    except (OSError, IndexError, ValueError):
        return None
    return None


def group_alive(group):
    """Whether any process of POSIX process group `group` runs."""
    if not isinstance(group, int) or group <= 1:
        return False
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def exited(pid, timeout=None):
    """Wait up to timeout seconds, None for no limit, for child pid to exit, without reaping it: until
    it is reaped its number, and its process group's, cannot be given to another process. True once
    it has exited or is no longer this process's child."""
    if hasattr(os, "waitid"):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                    return True
            except ChildProcessError:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    queue = select.kqueue()  # macOS has no waitid; its kqueue reports an exit without reaping
    try:
        event = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                              fflags=select.KQ_NOTE_EXIT)
        return bool(queue.control([event], 1, timeout))  # a zombie or gone pid answers at once, as an error
    finally:
        queue.close()


# Runs beside a Windows holder that has started stage children. It holds the job open, so the job's
# name still finds it after the holder dies, until the holder and the job's last process are gone.
KEEPER = r"""
import ctypes, sys, time
from ctypes import wintypes
kernel = ctypes.WinDLL("kernel32")
kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
kernel.WaitForSingleObject.restype = wintypes.DWORD
kernel.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.c_void_p)
job, holder = int(sys.argv[1]), int(sys.argv[2])
info = ctypes.create_string_buffer(48)
while kernel.WaitForSingleObject(holder, 1000) == 258 or (
        kernel.QueryInformationJobObject(job, 1, info, 48, None) and int.from_bytes(info.raw[40:44], "little")):
    time.sleep(0.5)
"""


def job_name(token):
    return "Local\\yuki-v41-" + token


def open_job(name):
    """Create the named job a Windows holder's stage children run in, with its keeper."""
    ctypes, wintypes, kernel = _win()

    class Security(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]
    job = kernel.CreateJobObjectW(ctypes.byref(Security(ctypes.sizeof(Security), None, True)), name)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    me, current = wintypes.HANDLE(), kernel.GetCurrentProcess()
    if not kernel.DuplicateHandle(current, current, current, ctypes.byref(me), 0x00100000, True, 0):  # SYNCHRONIZE
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(error)
    try:
        keeper = subprocess.Popen(
            [sys.executable, "-c", KEEPER, str(job), str(me.value)],
            startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": [job, me.value]}),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
    except BaseException:
        kernel.CloseHandle(job)
        raise
    finally:
        kernel.CloseHandle(me)
    return job, keeper


def join_jobs(jobs, pid):
    """Put a child created suspended into each of jobs, outermost first, then let it run, so all it
    starts is in them too."""
    ctypes, wintypes, kernel = _win()
    handle = kernel.OpenProcess(0x0901, False, pid)  # TERMINATE, SET_QUOTA, SUSPEND_RESUME
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for job in jobs:
            if not kernel.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes = (wintypes.HANDLE,)
        status = resume(handle)
        if status:
            raise OSError(f"cannot resume process {pid}: NTSTATUS {status & 0xFFFFFFFF:#x}")
    finally:
        kernel.CloseHandle(handle)


def on_path(command, env):
    """command with a bare program name resolved on env's PATH and PATHEXT, as POSIX resolves a
    child's. CreateProcess would search this process's own directory, working directory and PATH
    instead, so a name that env's PATH does not hold is refused, never handed to it."""
    if env is None:
        return command
    if isinstance(command, (str, bytes)):
        raise TypeError("a stage child's command is a list, never a line CreateProcess would split")
    if os.path.dirname(command[0]):
        return command

    def variable(name, default=""):
        return next((value for key, value in env.items() if key.upper() == name), default)
    name = command[0]
    extensions = [""] if os.path.splitext(name)[1] else [
        extension for extension in variable("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if extension]
    # A relative entry would resolve against this process's directory, not the child's.
    # \\folder has no drive on Windows, so it too depends on this process's current drive.
    for folder in filter(lambda f: Path(f).is_absolute(), (e.strip('"') for e in variable("PATH").split(os.pathsep))):
        for extension in extensions:
            candidate = os.path.join(folder, name + extension)
            if os.path.isfile(candidate):
                return [candidate, *command[1:]]
    raise FileNotFoundError(errno.ENOENT, "not on the PATH the child is given", name)


def start_in_job(command, options, outer=None):
    """Start command suspended, put it in a job of its own, nested in the holder's job outer when
    given, then let it run: all it starts is in that job, which TerminateJobObject ends as a whole.
    Returns the process and its job's handle."""
    ctypes, wintypes, kernel = _win()
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        process = subprocess.Popen(command, creationflags=options.pop("creationflags", 0) | 0x4, **options)
    except BaseException:
        kernel.CloseHandle(job)
        raise
    try:
        join_jobs([j for j in (outer, job) if j], process.pid)
    except BaseException:
        process.kill()
        process.wait()
        kernel.CloseHandle(job)
        raise
    return process, job


def job_alive(name):
    """Whether any process of the named job runs. Once nothing holds the job open, the name is gone."""
    ctypes, wintypes, kernel = _win()
    handle = kernel.OpenJobObjectW(0x0004, False, name)  # JOB_OBJECT_QUERY
    if not handle:
        return ctypes.get_last_error() not in (2, 3)  # not found; any other refusal counts as running
    try:
        info = ctypes.create_string_buffer(48)  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        if not kernel.QueryInformationJobObject(handle, 1, info, 48, None):
            return True
        return int.from_bytes(info.raw[40:44], "little") > 0  # ActiveProcesses
    finally:
        kernel.CloseHandle(handle)


def write_json(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2)
        settle(os.replace, temporary, path)  # Windows refuses it while a waiter reads the old file
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


GENERATION = re.compile(r"lease\.(\d+)")
LEGACY = "lease.json"  # the single lease before generations; read once, as generation 0
SLOT = "slot-id"  # in a lock directory its slot's identity; in an env root, the slot that may empty it
SLOT_ID = re.compile(rb"[0-9a-f]{32}")
SLOT_LABEL = "yuki-v41.slot"  # on each container a holder starts in Docker, the identity of the slot it holds
HELD = []  # the leases this process holds, newest last; execute() starts children in the newest


class Lease:
    """The host's single build slot, shared by Windows and WSL processes through plain files only.

    The slot passes through generations lease.0, lease.1, ...; the highest one present is current.
    A waiter takes the slot by creating the next generation exclusively, written whole where the
    volume has hard links. No file is renamed or removed to decide who holds it. A generation
    records its holder (machine, platform, pid and process start), the roots it works in as its
    platform reaches them, and its process group: on POSIX each stage child runs in a new session
    and starts its work only once lease.<n>.beat lists its pgid; on Windows they run in the job
    Local\\yuki-v41-<token>, each in a job of its own nested in it.
    It ends with lease.<n>.released, or lease.<n>.recovered once a later holder has cleared what it
    left. Only its holder writes lease.<n>.beat. A holder that sees a newer generation has lost the
    slot: its heartbeat stops, its stage children are stopped and its stage fails.

    A generation is live while, seen from its own machine and platform, its holder (the same pid
    with the same start) or any process of its group runs, whatever its heartbeat. Seen from
    anywhere else it is live until it ends: only a holder on its own platform can see its job or
    group, so only such a holder takes the slot from it. An empty or unparseable lease is live until
    its mtime is older than the stale threshold. Only the holder deletes generations, and only ended
    ones below its predecessor, so a waiter still looking at an older one finds its successor."""

    def __init__(self, directory, owner, policy, host=None):
        self.directory = Path(directory)
        self.owner = owner
        self.policy = policy["lease"]
        self.names = policy["controlled_env"]
        self.host = host
        self.token = uuid.uuid4().hex
        self.generation = None
        self.held = False
        self.lost = None
        self.recovery = None
        self.slot = None  # the slot's identity, once bind() has read it
        self.containers = None  # what acquire() found of earlier holders' containers, on a host with Docker
        self._stages = []
        self._groups = {}  # POSIX stage child's pgid: its leader's process start, until it is reaped
        self._containers = []  # the hostnames of the containers it starts, which inherit its slot from there
        self.accepted_gaps = (policy.get("reclaim") or {}).get("accepted_gaps")
        self._job = None
        self._keeper = None
        self._stop = threading.Event()
        self._writing = threading.Lock()
        self._beat_thread = None

    def path(self, n):
        return self.directory / f"lease.{n}"

    def roots(self):
        if self.host is None:
            return None
        return {"controlled_root": str(self.host["controlled_root"]), "env_root": str(self.host["env_root"])}

    def record(self, event, **extra):
        with open(self.directory / "lease-log.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": now(), "event": event, "owner": self.owner, "platform": platform_name(),
                                     "generation": self.generation, **extra}) + "\n")

    def state(self, n):
        return {"format": 2, "generation": n, "token": self.token, "owner": self.owner, "platform": platform_name(),
                "machine": socket.gethostname(), "pid": os.getpid(), "start": process_start(os.getpid()),
                "started": now(), "heartbeat": time.time(), "roots": self.roots(),
                "job": job_name(self.token) if os.name == "nt" else None}

    def _publish(self, target, content):
        return publish(target, content, self.token)

    def bind(self):
        """Refuse this lock unless it is the slot that guards every env root of the host this side reaches,
        each platform's. A checkout outside the workspace, or a second clone, expands {workspace} elsewhere
        and finds a lock of its own there, while the env roots under {home} are the ones every checkout
        shares; so each env root names the one slot that may empty it, and one that names another slot
        refuses this lock whichever platform it holds for: one host, one slot. The env roots that name none
        are bound here to this lock's slot together, each made without links first, in one order whichever
        platform holds, so of two locks binding at once the one that loses the first root binds nothing. A
        refused lock is never made, and binds nothing. Every root is then read again, before any generation
        is taken: each must be reached without links and name this lock's slot, so a root another lock bound
        after the first reading refuses this one. A root only a WSL distribution reaches is left to a holder
        there."""
        if self.host is None:
            return
        own = self.directory / SLOT
        reached = {str(self.host["env_root"])} | {spec["env_root"] for spec in (self.host.get("inactive") or {}).values()
                                                   if not spec["env_root"].startswith(WSL)}
        tops = [Path(top) for top in sorted(reached)]
        slot = slot_identity(own)

        def foreign(path, bound):
            return ForeignSlot(
                f"{path} binds its env root to slot {(bound or b'none').decode()}, but {own} holds "
                f"{slot.decode() if slot else 'no slot identity'}: this lock does not guard the host's env roots. "
                "A checkout outside the workspace, or another clone, finds a lock of its own there; run from the "
                f"one whose lock binds them. Only if {self.directory} is that slot: stop every holder of both, "
                f"then remove {path}.")
        seen = {}
        for top in tops:
            if os.path.lexists(top):
                real_dir(top)
            seen[top] = slot_identity(top / SLOT)
            if seen[top] is not None and seen[top] != slot:
                raise foreign(top / SLOT, seen[top])
        unbound = [top for top in tops if seen[top] is None]
        for top in unbound:
            make_real_dir(top)
        if unbound:
            make_real_dir(self.directory)
            publish(own, uuid.uuid4().hex.encode(), self.token)
            slot = slot_identity(own)
        for top in unbound:
            publish(top / SLOT, slot, self.token)
            if slot_identity(top / SLOT) != slot:  # another lock bound it meanwhile
                raise foreign(top / SLOT, slot_identity(top / SLOT))
        for top in tops:
            real_dir(top)
            bound = slot_identity(top / SLOT)
            if not slot or bound != slot:
                raise foreign(top / SLOT, bound)
        self.slot = slot.decode()

    def _generations(self):
        names = os.listdir(self.directory)
        found = sorted({int(m.group(1)) for name in names if (m := GENERATION.fullmatch(name))})
        return ([0] if LEGACY in names and 0 not in found else []) + found

    def current(self):
        """The highest generation present, or -1. A generation created while the directory was
        listed is found by looking one past the highest listed."""
        found = self._generations()
        n = found[-1] if found else -1
        while os.path.lexists(self.path(n + 1)):
            n += 1
        return n

    def _generation(self, n):
        """(bytes, holder, path) of generation n: bytes None when it is gone, holder None when it
        cannot be parsed. Generation 0 may be the single lease of the format before generations."""
        path = self.path(n)
        data = read(path)
        if data is None and n == 0 and os.path.lexists(self.directory / LEGACY):
            path = self.directory / LEGACY
            data = read(path)
        return data, (None if data is None else parse(data)), path

    def _ended(self, n):
        return any(os.path.lexists(self.directory / f"lease.{n}.{end}") for end in ("released", "recovered"))

    def _beat(self, n, holder):
        """Generation n's heartbeat file as a dict, {} when it has none, None when it cannot be read."""
        name = f"lease.{n}.beat" if "generation" in holder else f"beat-{holder.get('token')}.json"
        try:
            data = read(self.directory / name)
        except OSError:
            return None
        return {} if data is None else parse(data)

    @staticmethod
    def _same_side(holder):
        return holder.get("machine") == socket.gethostname() and holder.get("platform") == platform_name()

    def _running(self, n, holder):
        """Why generation n, a holder of this machine and platform, still runs, or None."""
        pid, start = holder.get("pid"), holder.get("start")
        if alive(pid):
            now_start = process_start(pid)
            if start is None or now_start is None or now_start == start:
                return "its holder runs"
        if holder.get("job"):
            return "its job still runs" if os.name == "nt" and job_alive(holder["job"]) else None
        beat = self._beat(n, holder)
        if beat is None:
            return "its process groups cannot be read"
        groups = [g for g in beat.get("groups", []) if group_alive(g)]
        return f"its process group {groups[0]} still runs" if groups else None

    def judge(self, n):
        """("live" | "stale" | "ended" | "gone", why) for generation n."""
        if self._ended(n):
            return "ended", "released or recovered"
        data, holder, path = self._generation(n)
        if data is None:
            return "gone", "removed by a newer holder"
        stale = self.policy["stale_seconds"]
        if holder is None:
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                return "gone", "removed by a newer holder"
            return ("stale", "unreadable lease") if age > stale else ("live", "a lease being written")
        if self._same_side(holder):
            why = self._running(n, holder)
            return ("live", why) if why else ("stale", "its holder and its process group are gone")
        # This side cannot see the other platform's job or process group, and a stopped heartbeat
        # proves nothing about them. Safety over liveness: a dead Windows holder blocks WSL until a
        # Windows run recovers it, and the other way round.
        return "live", (f"a {holder.get('platform')} generation: only a holder on its own platform can see "
                        "its processes and end it")

    def _others_running(self, mine=None):
        """Generations of this machine and platform, other than mine, that never ended and still run."""
        running = []
        for n in self._generations():
            if n == mine or self._ended(n):
                continue
            _, holder, _ = self._generation(n)
            if holder and self._same_side(holder) and self._running(n, holder):
                running.append((n, holder.get("token")))
        return running

    def acquire(self, timeout=0):
        """Take the slot, waiting up to timeout seconds. Returns the recovery record, or None."""
        self.bind()
        make_real_dir(self.directory)
        deadline = time.monotonic() + timeout
        while True:
            n = self.current()
            verdict, why = self.judge(n) if n >= 0 else ("ended", "no generation yet")
            if verdict == "gone":
                continue
            if verdict != "live":
                running = self._others_running()
                if not running:
                    if self._publish(self.path(n + 1), json.dumps(self.state(n + 1)).encode()):
                        if self.current() == n + 1:
                            break
                        # this waiter's view was old: a newer generation already held the slot
                        exclusive(self.directory / f"lease.{n + 1}.released", b"{}")
                    continue
                verdict, why = "live", f"generation {running[0][0]} of this side still runs"
            if time.monotonic() >= deadline:
                holder = self._generation(n)[1] or {}
                self.record("busy", holder=holder.get("owner"), held_by=n, reason=why)
                raise Busy(f"slot held by {holder.get('owner')} on {holder.get('platform')}: {why}")
            time.sleep(0.2)
        self.generation = n + 1
        self.held = True
        HELD.append(self)
        self._write_beat()
        try:
            self.containers = self._clear_containers()
        except Busy as left:  # it may still write in the slot's roots: nothing is emptied, built or recovered
            self.record("refused", reason=str(left))
            self.release()
            raise Busy(f"{left}; this holder emptied nothing and left the slot, for a later one to try again") from None
        self.recovery = self._recover()
        self._prune()
        self._make_roots()
        self.record("acquired", recovered=bool(self.recovery),
                    **({"containers": self.containers} if self.containers else {}))
        self._beat_thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._beat_thread.start()
        return self.recovery

    def reclaim_inactive(self):
        """Make this platform the host's active one before a stage builds (stage(switch=...), once it
        has measured the host): empty what the host's other platforms can regenerate, their shared
        targets, end-to-end output and temporaries, the downloads in their cargo home (never its
        configuration), their package caches, and their run directories. Taking the slot alone empties nothing. No
        generation of theirs runs: acquire() waits while one has not ended, and a Windows holder's
        children end with its job. Nothing is emptied on a platform any of whose targets meets a
        protected root or distribution, a toolchain, the archive or this platform's own roots, or
        once the slot is lost; a root reached through a link is skipped. A root this side reaches is
        emptied only when its env root still names this lock's slot, as bind() required of it: two
        checkouts expand {workspace} to two locks but share the env roots under {home}. Each entry
        goes only as it was seen, and only while the slot is still held (remove_seen). A root inside a
        WSL distribution is emptied by a run there, which goes on only while the lock shows this
        generation and token as the current holder, and only under that platform's roots; this side
        cannot read its slot-id, and its lock, unlike the Mac's, names no {workspace}.
        Returns, for each other platform, how many entries were removed, how many of them in each
        directory (emptied), and what was skipped."""
        results = {}
        for platform, spec in ((self.host or {}).get("inactive") or {}).items():
            home = f"{spec['env_root']}/{self.names['CARGO_HOME']}"
            directories = [f"{spec['env_root']}/{self.names[name]}" for name in REGENERABLE]
            directories += [f"{home}/{name}" for name in CARGO_DOWNLOADS]
            directories += [f"{spec['env_root']}/{self.names[name]}" for name in PACKAGE_CACHES]
            directories.append(f"{spec['env_root']}/{COMPAT_CACHE}")
            directories.append(f"{spec['controlled_root']}/runs")
            removed, skipped, emptied = 0, {}, {}
            met = [(text, kept) for text in directories for kept in self.host.get("kept", []) if overlaps(text, kept)]
            if met:
                skipped = {text: "the targets meet " + met[0][1] + ", which a switch never empties"
                           for text in directories}
            elif not self.still_held():
                skipped = {text: "the build slot was lost" for text in directories}
            elif why := self._containers_unknown(platform):
                skipped = {text: why for text in directories}
            elif spec["env_root"].startswith(WSL) or spec["controlled_root"].startswith(WSL):
                by_distribution, roots = {}, {}
                for key in ("env_root", "controlled_root"):  # the roots, as the distribution names them
                    distribution, _, path = spec[key][len(WSL):].partition("/")
                    if spec[key].startswith(WSL):
                        roots.setdefault(distribution, set()).add("/" + path)
                for text in directories:
                    if not text.startswith(WSL):
                        skipped[text] = "one root of the platform is inside WSL and this one is not"
                        continue
                    distribution, _, inside = text[len(WSL):].partition("/")
                    by_distribution.setdefault(distribution, []).append("/" + inside)
                for distribution, paths in by_distribution.items():
                    try:
                        report = empty_in_wsl(self.host, distribution, paths, spec["lock"], self.generation,
                                              self.token, sorted(roots.get(distribution, ())))
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        skipped.update({f"{WSL}{distribution}{p}": str(error) for p in paths})
                        continue
                    for path, outcome in report.items():
                        if "skipped" in outcome:
                            skipped[f"{WSL}{distribution}{path}"] = outcome["skipped"]
                        emptied[f"{WSL}{distribution}{path}"] = outcome.get("removed", 0)
                        removed += outcome.get("removed", 0)
            elif why := self._unbound(spec["env_root"]):
                skipped = {text: why for text in directories}
            else:
                for text in directories:
                    if not self.still_held():
                        skipped[text] = "the build slot was lost"
                        continue
                    try:
                        if os.path.lexists(text) and (os.path.islink(text) or not os.path.isdir(text)):
                            raise OSError("not a real directory")
                        emptied[text] = self._empty_seen(text)
                        removed += emptied[text]
                    except OSError as error:
                        skipped[text] = str(error)
                    if not self.still_held():
                        skipped[text] = "the build slot was lost partway"
            # Stage records carry it, and they are evidence: its paths are written portably, and the token a WSL
            # run's command line carries into its error is masked.
            served = (self.host or {}).get("workspace")
            results[platform] = {"removed": removed,
                                 "emptied": {public(k, self.token, served): n for k, n in emptied.items()},
                                 "skipped": {public(k, self.token, served): public(v, self.token, served)
                                             for k, v in skipped.items()}}
        if results:
            self.record("reclaimed_inactive", platforms=results)
        return results

    def _clear_containers(self):
        """Stop and remove every container an earlier holder of this slot started, before this holder
        deletes anything (end_containers). Returns {"removed": names} once Docker lists none left, and
        {"error": why} when Docker does not answer its first listing, and then no root of a platform in Docker
        is emptied (_containers_unknown); None on a host none of whose platforms is in Docker. Raises Busy while
        Docker still lists one, or stops answering once it listed one: acquire() then leaves the slot."""
        if not any(spec.get("docker") for spec in ((self.host or {}).get("platforms") or {}).values()):
            return None
        try:
            if not self.slot:
                raise OSError("the lock holds no slot identity")
            return {"removed": end_containers(self.slot)}
        except (OSError, RuntimeError) as error:
            return {"error": portable(str(error))}

    def _containers_unknown(self, platform):
        """Why platform's roots may not be emptied now, or None: it runs in Docker, and Docker could not
        say that no container of this slot is left to write there."""
        spec = ((self.host or {}).get("platforms") or {}).get(platform) or {}
        if spec.get("docker") and "error" in (self.containers or {}):
            return "Docker could not say that no container of this slot still writes there: " + self.containers["error"]
        return None

    def _unbound(self, env_root):
        """Why env_root is not this slot's to empty, or None: its slot-id must name this lock's slot."""
        try:
            named, own = slot_identity(Path(env_root) / SLOT), slot_identity(self.directory / SLOT)
        except ForeignSlot as error:
            return str(error)
        if named is None:
            return f"{env_root} names no slot: no holder of this one ever bound it"
        if named != own:
            return f"{env_root} names another slot, {named.decode()}, not this lock's {(own or b'none').decode()}"
        return None

    def _empty_seen(self, directory):
        """Empty directory as empty() does, but each entry only as entries() saw it, and each deletion only
        while this holder still holds the slot (remove_seen). Returns how many of its entries went."""
        if not os.path.lexists(directory):
            return 0
        real_dir(directory)
        removed = 0
        for name in sorted(os.listdir(directory)):
            if not self.still_held():
                break
            path = Path(directory) / name
            removed += remove_seen(path, entries(path), self.still_held)
        return removed

    def _recover(self):
        """Close what each earlier generation of this side left once its holder and process group are
        gone: its open stages are recorded as aborted, and its temporaries and run directory, at the
        roots it recorded, are cleared. Those roots must be this holder's own. A generation of the
        other platform is left, and recorded as skipped, for a holder there, which can see its
        processes and reach its paths. Returns one entry per generation, or None."""
        results = []
        for n in self._generations():
            if n >= self.generation or self._ended(n):
                continue
            _, holder, _ = self._generation(n)
            holder = holder or {}
            beat = self._beat(n, holder) or {}
            entry = {"generation": n, "stale_owner": holder.get("owner"), "platform": holder.get("platform"),
                     "aborted_stages": list(holder.get("open_stages", [])) + list(beat.get("open_stages", []))}
            results.append(entry)
            same = self._same_side(holder)
            if same and self._running(n, holder):
                entry["skipped"] = "its holder or process group still runs"
            elif holder.get("roots") is None:
                entry["cleared_temporary_entries"] = 0
                entry["note"] = "it recorded no roots"
            elif not same:
                entry["skipped"] = (f"left for a {holder.get('platform')} holder, which can see its processes "
                                    "and reach its paths")
            elif holder["roots"] != self.roots():
                entry["refused"] = "it recorded other roots than this holder's"
            elif why := self._containers_unknown((self.host or {}).get("platform")):
                entry["temporary_refused"] = why  # stays pending; a later holder tries again
            else:
                try:
                    runs = Path(holder["roots"]["controlled_root"]) / "runs"
                    cleared = empty(Path(holder["roots"]["env_root"]) / self.names["TMPDIR"])
                    if holder.get("token") and os.path.lexists(runs / holder["token"]):
                        real_dir(runs)
                        inventory_remove(runs / holder["token"])
                        cleared += 1
                    entry["cleared_temporary_entries"] = cleared
                except OSError as error:
                    entry["temporary_refused"] = str(error)  # stays pending; a later holder tries again
            if "skipped" in entry or "temporary_refused" in entry:
                self.record("recovery skipped", **entry)
                continue
            exclusive(self.directory / f"lease.{n}.recovered", json.dumps(entry).encode())
            self.record("recovered", **entry)
        return results or None

    def _make_roots(self):
        """Make, empty, each registered root of the host that this side reaches and that does not exist yet,
        as a platform that never ran leaves it, so the host can be measured. Each is made as make_real_dir()
        makes it, never through a link; one that cannot be made, behind a link or without permission, stays
        missing and the observation fails on it, as on one that exists but is a link or not a directory."""
        made, refused = [], {}
        for top in (self.host or {}).get("measured", []):
            if top.startswith(WSL) or os.path.lexists(top):
                continue
            try:
                make_real_dir(top)
                made.append(top)
            except OSError as error:
                refused[top] = str(error)
        if made or refused:
            self.record("made roots", made=made, refused=refused)

    def _prune(self):
        """Delete ended generations below this holder's predecessor, the format before generations
        with generation 0."""
        for n in self._generations():
            if n >= self.generation - 1 or not self._ended(n):
                continue
            paths = [self.path(n), *self.directory.glob(f"lease.{n}.*")]
            if n == 0:
                paths += [self.directory / LEGACY, self.directory / "guard",
                          *self.directory.glob("beat-*.json"), *self.directory.glob("stale-*")]
            for path in paths:
                with contextlib.suppress(OSError):
                    settle(os.unlink, path)

    def _write_beat(self):
        """Write lease.<n>.beat; False, writing nothing, once the generation has ended."""
        with self._writing:
            if not self.held:
                return False
            write_json(self.directory / f"lease.{self.generation}.beat",
                       {"heartbeat": time.time(), "open_stages": list(self._stages), "groups": sorted(self._groups),
                        "containers": list(self._containers)})
            return True

    def _heartbeat(self):
        while not self._stop.wait(self.policy["heartbeat_seconds"]):
            try:
                if not self.still_held():
                    return
                self._write_beat()
            except OSError:
                continue

    def still_held(self):
        """False once a newer generation exists: the slot was taken from this holder, whose stage
        children are then stopped."""
        if not self.held or self.lost:
            return False
        newer = self.current()
        if newer > self.generation:
            self.lost = f"generation {newer} took the slot"
            self.record("lost", reason=self.lost)
            self._stop_children()
            return False
        return True

    def open_stage(self, name):
        self._stages.append(name)
        self._write_beat()

    def vouch(self, hostname):
        """Name, before it starts, a container this holder starts with hostname: a child there inherits the
        slot (Inherited), though it cannot see this holder's processes. The container runs as a stage child's
        child, so the generation stays live while it does."""
        with self._writing:
            self._containers.append(hostname)
        if not self._write_beat():
            raise Busy("the build slot ended before its container was named")

    def close_stage(self, name):
        if name in self._stages:
            self._stages.remove(name)
        self._write_beat()

    def job(self):
        """This generation's named Windows job, opened with its keeper for the first stage child."""
        with self._writing:
            if self._job is None:
                self._job, self._keeper = open_job(job_name(self.token))
        return self._job

    def spawn(self, command, **options):
        """Start one stage child in this generation's process group, recorded before it can start
        anything else, so the slot stays live while any of its processes runs, holder or not. On
        POSIX the child starts in a new session as GATE, which execs the command only once
        lease.<n>.beat names its group; if this holder dies first, or the generation has ended, the
        gate reads end of file and exits without running it. On Windows it starts suspended and runs
        only once it is in this generation's job."""
        if os.name == "nt":
            process, job = start_in_job(command, options, self.job())
            _win()[2].CloseHandle(job)
            return process
        program = executable(command, options)
        gate, opener = os.pipe()
        try:
            process = subprocess.Popen([sys.executable, "-I", "-S", "-c", GATE, str(gate), program, *command],
                                       start_new_session=True, pass_fds=(gate,), **options)
        except BaseException:
            os.close(opener)
            raise
        finally:
            os.close(gate)
        published = False
        try:
            with self._writing:
                self._groups[process.pid] = process_start(process.pid)
            published = self._write_beat()
            if published:
                os.write(opener, b"1")
        finally:
            os.close(opener)
            if not published:
                self.end(process)  # its gate exits without running anything
        if not published:
            raise Busy("the build slot ended before its stage child was recorded")
        return process

    def end(self, process):
        """End a POSIX stage child of this holder with whatever it left in its group, and reap it
        last. The group is signalled only while its leader is unreaped, alive or a zombie, so the
        number is still this group's; it leaves the record before the leader is reaped, so no other
        thread signals it once the number may be another's."""
        if self._signal(process.pid):
            exited(process.pid)
            self._signal(process.pid)  # anything it started before it died
        with self._writing:
            self._groups.pop(process.pid, None)
        process.wait()
        with contextlib.suppress(OSError):
            self._write_beat()

    def _signal(self, group):
        """SIGKILL a recorded stage child's process group while its leader is still the process this
        holder started. A leader reaped some other way, whose number may now be another group's, is
        never signalled: its group leaves the record, and the log says so. True once signalled."""
        with self._writing:
            if group not in self._groups:
                return False
            if process_start(group) != self._groups[group]:
                del self._groups[group]
                self.record("group not signalled", group=group, reason="its leader was reaped elsewhere")
                return False
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)
            return True

    def _stop_children(self):
        for group in list(self._groups):
            self._signal(group)
        if self._job:
            _win()[2].TerminateJobObject(self._job, 1)

    def reclaim(self, probe=None, accepted_gaps=None, keep=()):
        """The warning-line reclaim, run by the holder: empty this side's shared build targets,
        end-to-end output and temporaries, but the top-level entries holding a path in keep, which a
        stage still reads, and remove every run directory but this holder's and those of generations
        that still run. env_root belongs to slot holders: a build that uses it
        outside the slot is the operator's error, yet the reclaim still looks before it deletes.
        Before each directory it checks that it still holds the slot and which other generations
        of this side run, since its processes may use the shared ones, then runs the open-file
        probe (inventory.default_probe) on the entries it would remove. A directory with one held
        open, or one the probe could not fully check, is kept and recorded, unless the operator
        accepted the probe's gaps in the call or in budget-policy.json (reclaim.accepted_gaps).
        It removes only the entries the probe inspected, each while it is still the file the probe
        was asked about (remove_seen), never one made or replaced since, and asks whether it still
        holds the slot right before every single deletion, at every depth: once it does not, it
        stops and keeps the rest. Both roots must be reached without links. Directories are named by
        root and relative path."""
        for root in (self.host["controlled_root"], self.host["env_root"]):
            if os.path.lexists(root):
                real_dir(root)
        probe = probe or inventory.default_probe
        accepted = self.accepted_gaps if accepted_gaps is None else accepted_gaps
        result = {"removed": 0, "skipped": {}, "kept": {}, "running_generations": []}
        keep = [Path(path).absolute() for path in keep]
        targets = [("env_root", self.names[name], True) for name in REGENERABLE] + [("controlled_root", "runs", False)]
        for root, relative, shared in targets:
            label, directory = f"{root}/{relative}", Path(self.host[root]) / relative
            if not self.still_held():
                result["skipped"][label] = "the build slot was lost"
                continue
            running = self._others_running(mine=self.generation)
            result["running_generations"] = sorted(set(result["running_generations"]) | {n for n, _ in running})
            if shared and running:
                result["skipped"][label] = "another generation of this side runs"
                continue
            if not os.path.lexists(directory):
                continue
            real_dir(directory)
            if shared:
                names = {path.relative_to(directory).parts[0] for path in keep
                         if path != directory and path.is_relative_to(directory)}
                if any(path == directory or directory.is_relative_to(path) for path in keep):
                    result["skipped"][label] = "kept whole: a stage still reads it"
                    continue
                if names:
                    result["kept"][label] = sorted(names)
            else:
                names = {self.token} | {token for _, token in running}
            paths = [directory / name for name in sorted(os.listdir(directory)) if name not in names]
            if not paths:
                continue
            seen = {}  # what the probe is asked about, each entry as it is now
            for path in paths:
                seen.update(entries(path))
            why = self._in_use(probe, paths, accepted)
            if why:
                result["skipped"][label] = why
                continue
            for path in paths:  # what the probe inspected, nothing made or replaced since, while the slot is held
                if not self.still_held():
                    result["skipped"][label] = "the build slot was lost"
                    break
                result["removed"] += remove_seen(path, seen, self.still_held)
        self.record("reclaimed", **result)
        return result

    @staticmethod
    def _in_use(probe, paths, accepted):
        """Why paths must stay, by the open-file probe, or None."""
        try:
            found = probe(paths)
        except Exception as error:
            return f"the open-file probe failed: {type(error).__name__}"
        handles = sum(len(held) for held in (found.get("held") or {}).values())  # it was asked about paths only
        if handles:
            return f"held open: {handles} handle(s)"
        if found.get("incomplete_paths") or inventory.unaccepted(found, accepted):
            return "the open-file probe could not check it, and no accepted gap covers it"
        return None

    def release(self):
        """Stop the heartbeat and whatever the generation still runs, then end it."""
        if not self.held:
            return
        self._stop.set()
        if self._beat_thread:
            self._beat_thread.join()
        mine = self.still_held()
        with self._writing:
            self.held = False
        if self in HELD:
            HELD.remove(self)
        self._stop_children()
        if self._job:
            self._keeper.kill()
            self._keeper.wait()
            _win()[2].CloseHandle(self._job)
            self._job = None
        exclusive(self.directory / f"lease.{self.generation}.released", json.dumps({"at": now()}).encode())
        self.record("released" if mine else "lost", reason=None if mine else self.lost)

    def __enter__(self):
        self.acquire(timeout=self.policy.get("wait_seconds", 3600))
        return self

    def __exit__(self, *exc):
        self.release()


PIPE_GRACE = 10  # seconds a stage child's pipes are still read once its tree has ended

# A POSIX stage child of a holder starts as this gate and execs its command only once the holder
# writes to the gate's pipe, after recording the child's process group. If the holder dies first,
# the gate reads end of file and exits without running anything.
GATE = ("import os, sys\n"
        "gate = int(sys.argv[1])\n"
        "if os.read(gate, 1) != b'1':\n"
        "    sys.exit(125)\n"
        "os.close(gate)\n"
        "os.execv(sys.argv[2], sys.argv[3:])\n")


def executable(command, options):
    """The program command names, as Popen would find it in the PATH the child gets."""
    program = str(command[0])
    if os.path.dirname(program):
        return program
    env = options.get("env")
    found = shutil.which(program, path=(os.environ if env is None else env).get("PATH", os.defpath))
    if found is None:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", program)
    return found


class Streams:
    """A child's stdout and stderr read, and its input written, on threads of their own, so a full
    pipe never blocks the child and nothing here waits for its exit. communicate() would reap it."""

    def __init__(self, process, data):
        self.process, self.parts, self.threads = process, {}, []
        for name in ("stdout", "stderr"):
            if getattr(process, name) is not None:
                self.parts[name] = []
                self.threads.append(threading.Thread(target=self.drain, args=(getattr(process, name).fileno(),
                                                                               self.parts[name]), daemon=True))
        if process.stdin is not None:
            self.threads.append(threading.Thread(target=self.feed, args=(process.stdin, data or b""), daemon=True))
        for thread in self.threads:
            thread.start()

    @staticmethod
    def drain(fd, chunks):
        with contextlib.suppress(OSError):
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)

    @staticmethod
    def feed(stream, data):
        for operation in (lambda: stream.write(data), stream.close):
            with contextlib.suppress(OSError):  # the child stopped reading
                operation()

    def collect(self):
        """(stdout, stderr) as read until each pipe closed, waiting at most PIPE_GRACE seconds. A pipe
        still open then is held by a process that left the tree: it is left to that process."""
        deadline = time.monotonic() + PIPE_GRACE
        for thread in self.threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        if not any(thread.is_alive() for thread in self.threads):
            for name in self.parts:
                getattr(self.process, name).close()
        return tuple(b"".join(list(self.parts[name])) if name in self.parts else None for name in ("stdout", "stderr"))


def execute(command, *, input=None, capture_output=False, timeout=None, check=False, **options):
    """subprocess.run for a stage child, which ends with its whole tree when it exits, times out or
    this process is interrupted. On Windows every child runs in a job of its own, nested in the
    holder's job when this process holds the slot, and the job is terminated. A POSIX child of a
    holder runs in its own process group recorded in the lease (Lease.spawn), signalled while its
    leader is unreaped. A POSIX process that inherited the slot shares its group with the stage child
    its holder started: it kills its own child, and the holder ends the group when that stage child
    ends. The output is read here, never by communicate(), which reaps the child before its group
    can be signalled; once the tree has ended the pipes are read for at most PIPE_GRACE seconds."""
    if any(options.get(name) for name in ("text", "universal_newlines", "encoding", "errors")):
        raise ValueError("execute() reads and returns bytes")
    lease = HELD[-1] if HELD else None
    if capture_output:
        options["stdout"] = options["stderr"] = subprocess.PIPE
    if input is not None:
        options["stdin"] = subprocess.PIPE
    job = None
    if os.name == "nt":
        command = on_path(command, options.get("env"))
        process, job = start_in_job(command, options, lease.job() if lease else None)
    elif lease:
        process = lease.spawn(command, **options)
    else:
        process = subprocess.Popen(command, **options)
    streams = Streams(process, input)
    done = False
    try:
        if lease and os.name != "nt":
            done = exited(process.pid, timeout)
        else:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout)
                done = True
    finally:  # on an exit, a timeout and an interrupt alike
        if job is not None:
            _win()[2].TerminateJobObject(job, 1)
            process.wait()
            _win()[2].CloseHandle(job)
        elif lease:
            lease.end(process)
        else:
            if process.poll() is None:
                process.kill()
            process.wait()
        output, errors = streams.collect()
    if not done:
        raise subprocess.TimeoutExpired(command, timeout, output, errors)
    result = subprocess.CompletedProcess(command, process.returncode, output, errors)
    if check:
        result.check_returncode()
    return result


LINKLESS = (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM)  # os.link on a volume without hard links


def settle(operation, *args):
    """operation(*args), retried while Windows refuses it because another process has the file open
    for a moment, as every reader of a lease file does."""
    for attempt in range(40):
        try:
            return operation(*args)
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def slot_identity(path):
    """The slot identity in path, or None when there is none. Without hard links an identity is
    created, then written, so one found empty or cut short is read again for a few seconds; one that
    stays so was left by a writer that died, and no lock may take that slot until it is removed."""
    for attempt in range(50):
        data = read(path)
        if data is None or SLOT_ID.fullmatch(data):
            return data
        time.sleep(0.1)
    raise ForeignSlot(f"{path} holds no complete slot identity: stop every holder of the slot, then remove it")


def publish(target, content, tag):
    """Create target with content, or return False when it exists. Where the volume has hard links,
    target is never seen empty. Without them (exFAT) it is created exclusively, then written, and a
    reader takes it as live while it is half written. tag names the temporary beside it."""
    temporary = target.with_name(f"{target.name}.{tag}.tmp")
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
    replaces the file; that passes within moments."""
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
    """A lease as a dict, or None when it is empty or not one."""
    try:
        value = json.loads(data)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def held_by(directory, token, policy):
    """The holder of directory's slot when token is its current, live generation; raises Busy otherwise."""
    probe = Lease(directory, "inherited", policy)
    n = probe.current() if probe.directory.is_dir() else -1
    holder = probe._generation(n)[1] if n >= 0 else None
    if not token or not holder or holder.get("token") != token or probe.judge(n)[0] != "live":
        raise Busy("the inherited build slot is not held by its token")
    return holder


class Inherited(Lease):
    """The build slot a parent process holds, as a child that inherited its token sees it. It reclaims
    as its holder would, but only while that generation guards this child: it asks before every
    deletion, and again after the open-file probe, reading the lock and never writing it. It opens no
    stage and never releases the slot."""

    def __init__(self, cfg, policy, token):
        super().__init__(cfg["lock"], "inherited", policy, cfg)
        holder = held_by(cfg["lock"], token, policy)
        self.token, self.held = token, True
        self.generation = holder["generation"] if "generation" in holder else self.current()
        why = self._unguarded()
        if why:
            raise Busy("the inherited build slot does not guard this child: " + why)

    def _unguarded(self):
        """Why the generation this child inherited does not guard its roots now, or None: it must be
        the current generation, live and neither released nor recovered, carry this child's token, be
        held on this machine and platform or have named this machine as a container it started, record
        this child's roots, and the env root must name this lock's slot."""
        n = self.current()
        if n != self.generation:
            return f"generation {n} is current, not {self.generation}"
        if self._ended(n):
            return f"generation {n} was released or recovered"
        _, holder, _ = self._generation(n)
        if not holder or holder.get("token") != self.token:
            return f"generation {n} carries another token"
        vouched = (self._beat(n, holder) or {}).get("containers", [])  # a container the holder started
        if not self._same_side(holder) and socket.gethostname() not in vouched:
            return f"generation {n} is held on {holder.get('machine')}'s {holder.get('platform')}, not here"
        verdict, why = self.judge(n)
        if verdict != "live":
            return f"generation {n} is {verdict}: {why}"
        if holder.get("roots") != self.roots():
            return f"generation {n} recorded other roots than this child's"
        return self._unbound(self.host["env_root"])

    def still_held(self):
        if not self.lost:
            self.lost = self._unguarded()
        return not self.lost

    def open_stage(self, name):
        pass

    def close_stage(self, name):
        pass

    def _write_beat(self):
        return True

    def record(self, event, **extra):
        """Nothing: a child that inherited the slot never writes the lock, which a container mounts
        read-only. What it reclaimed is in its stage's record; the lock's log is its holder's."""

    def release(self):
        pass


def real_dir(path):
    """path when it is a directory reached without any link: no component of its own path is a
    symbolic link or junction, so it names where its files really are. Raises OSError otherwise."""
    absolute = Path(path).absolute()
    if not absolute.is_dir() or absolute.resolve() != absolute:
        raise OSError(f"{path} is not a directory reached without links")
    return absolute


def make_real_dir(path):
    """path as a directory reached without links, made where it is missing. Each component of its
    absolute path that exists must be a real directory, never a symbolic link or junction, and each
    missing one is made with os.mkdir after its lstat, so nothing is ever made through a link. The
    lease, controlled_env() and the driver make every root they write under here first, and
    clean.py its temporary index. Raises OSError at the first component that is not a real
    directory, having made nothing below it."""
    absolute = Path(path).absolute()
    for part in [*reversed(absolute.parents), absolute]:
        try:
            info = os.lstat(part)
        except FileNotFoundError:
            with contextlib.suppress(FileExistsError):  # made meanwhile: what is there now is checked
                os.mkdir(part)
            info = os.lstat(part)
        if not stat.S_ISDIR(info.st_mode) or inventory.is_link(part):
            raise OSError(f"{path} is not a directory reached without links: {part} is not a real directory")
    return real_dir(absolute)


def empty(directory, keep=()):
    """Remove every entry of a controlled-root directory except those named in keep, and return how
    many went. Refused, removing nothing, unless the directory is reached without any link."""
    directory = Path(directory)
    if not os.path.lexists(directory):
        return 0
    real_dir(directory)
    removed = 0
    for child in directory.iterdir():
        if child.name not in keep:
            inventory_remove(child)
            removed += 1
    return removed


REGENERABLE = ("CARGO_TARGET_DIR", "YUKI_E2E_OUTPUT", "TMPDIR")
CARGO_DOWNLOADS = ("registry", "git")  # what cargo downloads into its home; its configuration stays
# What each package manager downloads, and the public inputs compat_matrix downloads (by digest): all fetched again
# on the platform's next run.
PACKAGE_CACHES = ("UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache", "ELECTRON_CACHE", "ELECTRON_BUILDER_CACHE",
                  "PLAYWRIGHT_BROWSERS_PATH")
COMPAT_CACHE = "cache/compat"


def comparable(text):
    """A path as text, compared by prefix: its names joined by "/" and ending in one, without "." or
    empty names, each case folded and without the trailing dots and spaces Windows drops. A Windows
    drive keeps its case-blind names when WSL reaches it (/mnt/d/a is /mnt/d/A), and taking two
    names for one only ever refuses more. None when a ".." makes the text name another place
    through a link."""
    names = [name for name in str(text).replace("\\", "/").split("/") if name not in ("", ".")]
    if ".." in names:
        return None
    return "".join(name.rstrip(". ").casefold() + "/" for name in names)


def overlaps(a, b):
    """Whether either path is the other or lies below it, or cannot be told apart from it by name."""
    a, b = comparable(a), comparable(b)
    return a is None or b is None or a.startswith(b) or b.startswith(a)


def inventory_remove(path):
    """Delete path without following links: a link is removed, never its target. What is removed is
    made writable first: Windows refuses to delete a read-only file, as git leaves its objects, and
    POSIX to delete from a directory without write permission."""
    path = Path(path)
    if inventory.is_link(path):
        if os.path.isjunction(path):
            os.rmdir(path)
        else:
            path.unlink()
    elif path.is_dir():
        writable(path, stat.S_IRWXU)
        for child in path.iterdir():
            inventory_remove(child)
        path.rmdir()
    elif path.exists():
        if os.name == "nt":  # POSIX deletes by the directory's permission, not the file's
            facts = os.lstat(path)
            if facts.st_nlink > 1 and not facts.st_mode & stat.S_IWRITE:
                unlink_read_only(path)  # its other names share the attribute, which stays
                return
            writable(path, stat.S_IWUSR)
        path.unlink()


def entries(path):
    """path and every entry under it, without following a link, each as text with its identity now
    (entry_identity)."""
    found = {str(path): entry_identity(path)}
    if not inventory.is_link(path) and os.path.isdir(path):
        for top, folders, files in os.walk(path, followlinks=False):
            for name in folders + files:
                found[os.path.join(top, name)] = entry_identity(os.path.join(top, name))
    return found


def entry_identity(path):
    """What makes path the entry it is: (device, inode, file type) of the entry itself, never of what a
    link names; None when nothing is there."""
    try:
        facts = os.lstat(path)
    except FileNotFoundError:
        return None
    return facts.st_dev, facts.st_ino, stat.S_IFMT(facts.st_mode)


def remove_seen(path, seen, held):
    """Delete path as inventory_remove() does, but only the entries seen holds, each only while it is
    still the entry seen recorded (entry_identity), and each right after held() says the slot is still
    held. An entry made or replaced since stays, and so do the directories above it; once held() is
    false nothing more is deleted, at any depth. Returns whether path went."""
    path = Path(path)
    want = seen.get(str(path))
    if want is None or entry_identity(path) != want:
        return False
    if inventory.is_link(path) or not stat.S_ISDIR(want[2]):
        if not held():
            return False
        inventory_remove(path)
        return True
    if not held():
        return False
    writable(path, stat.S_IRWXU)
    kept = False
    for child in list(path.iterdir()):
        if not remove_seen(child, seen, held):
            kept = True
            if not held():
                return False
    if kept or not held():
        return False
    path.rmdir()
    return True


def unlink_read_only(path):
    """Windows: remove one name of a read-only file and leave the read-only attribute, which the file's
    other names share, as it is (FileDispositionInfoEx, NTFS on Windows 10 1809 and later). Raises
    where the platform cannot, so the file is kept and the failure reported."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel32.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    delete, share_all, open_existing, open_reparse_point = 0x00010000, 0x7, 3, 0x00200000
    handle = kernel32.CreateFileW(str(path), delete, share_all, None, open_existing, open_reparse_point, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        flags = wintypes.DWORD(0x1 | 0x2 | 0x10)  # delete, POSIX semantics, ignore the read-only attribute
        if not kernel32.SetFileInformationByHandle(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


def writable(path, bits):
    """Add bits to path's own mode where they are missing; path is never a link here."""
    mode = os.lstat(path).st_mode
    if mode & bits != bits:
        os.chmod(path, stat.S_IMODE(mode) | bits)


def stage(name, run, measure, policy, reclaim=None, cleanup=None, interval=None, lease=None, save=None,
          switch=None, answer=None, observing=None):
    """Run one stage between exact observations: before it, while it works, after it and after
    cleanup. measure returns the host's bytes, or a dict of them under "bytes" with the parts it names,
    which the observation keeps: tmpfs_bytes, the memory-backed cargo target already in "bytes".
    The in-flight sampler starts only once the work has, and the stage needs a sample whose
    span overlaps the work's; one too short for that records the sample as missing. Spans are
    seconds on the stage's own high-resolution monotonic clock: the wall clock of Python 3.12 on
    Windows ticks every 15.6 ms, too coarse to order a sample against short work. Any observation
    over H fails the stage for good, and so does a missing measurement, a failed reclaim, run or
    cleanup, and a slot lost to a newer generation; each still yields a complete record. One over H
    before the work, at the opening or after the switch, keeps the work from running, even when the
    reclaim then brings the host under H.

    Before each destructive step, the reclaim and the cleanup, the stage asks the lease whether it
    still holds the slot. Once the slot is lost it records that and runs neither: the directories
    belong to the new holder. Ctrl-C or any other BaseException ends the stage the same way, the
    cleanup still run if the slot allows, and propagates only once the record is complete. save,
    when given, receives the finished record either way, before the stage returns or re-raises.

    switch, when given, makes this platform the host's active one (Lease.reclaim_inactive) right
    after the first observation, so a host over H at the handoff stays red; the reclaim over the
    warning line then follows what is left.

    answer, when given, is the directory where a card in a container asks for the host (HOST): while the
    work runs, each question is answered with one of the stage's own observations, marked answered, so H
    judges what any card was told as it judges the sampler's.

    observing, when given, receives before the work starts a function that records a measurement the work
    made itself, in measure's shape and with its marks, as an in-flight observation of its own, so H judges it
    as it judges a sample: in Docker, each container's final record, judged as it ends (ci/windows.py)."""
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    interval = policy["observation"]["interval_seconds"] if interval is None else interval
    record = {"stage": name, "h_bytes": h, "warning_bytes": warn, "started": now(), "observations": [],
              "reclaimed": False, "problems": [], "pre_stage": None, "post_stage": None, "post_cleanup": None}
    interrupted = []

    def observe(label, got=None, **marks):
        start = time.perf_counter()
        try:
            got = measure() if got is None else got
            parts = dict(got) if isinstance(got, dict) else {"bytes": got}
            value = int(parts.pop("bytes"))
        except Exception as error:  # a failed measurement is recorded, never read as zero
            record["problems"].append(f"missing {label}: {error}")
            return None
        record["observations"].append({"at": label, "bytes": value, **parts, **marks, "time": now(), "start": start,
                                       "end": time.perf_counter()})
        return value

    def tell():  # a card's question, answered with an observation of the stage's own
        value = observe("during", answered=True)
        if value is None:
            raise OSError("the slot holder could not measure the host")
        return value

    def attempt(label, action):
        try:
            return action()
        except Exception as error:
            record["problems"].append(f"{label} failed: {error}")

    def held():
        if lease is None or lease.still_held():
            return True
        lost = f"the build slot was lost: {lease.lost}"
        if lost not in record["problems"]:
            record["problems"].append(lost)
        return False

    def body():
        if lease:
            attempt("opening the stage", lambda: lease.open_stage(name))
        before = observe("pre_stage")
        opened = [before]
        if before is not None and switch and held():
            record["switch"] = attempt("switch", switch)
            if record["switch"] != {}:  # {}: the host has no other platform to switch from
                before = observe("pre_stage_after_switch")
                opened.append(before)
        if before is not None and before > warn and reclaim and held():
            record["reclaim"] = attempt("reclaim", reclaim)
            record["reclaimed"] = not any(p.startswith("reclaim failed") for p in record["problems"])
            before = observe("pre_stage_after_reclaim")
        record["pre_stage"] = before
        # Over H once before the work is over H for the stage: the reclaim may still run, the work never.
        if any(value is not None and value > h for value in opened + [before]):
            record["problems"].append("over H before the stage; the stage did not run")
        if before is None or not held() or record["problems"]:
            return
        started, stop = threading.Event(), threading.Event()

        def sample():
            started.wait()
            observe("during")
            while interval and not stop.wait(interval):
                observe("during")
        if observing:
            observing(lambda got, **marks: observe("during", got=got, **marks))
        threads = [threading.Thread(target=sample, daemon=True)]
        if answer is not None:
            threads.append(threading.Thread(target=answer_observations, args=(Path(answer), tell, stop), daemon=True))
        for thread in threads:
            thread.start()
        work = record["work"] = {"start": time.perf_counter()}
        started.set()
        try:
            attempt("stage", run)
        finally:
            work["end"] = time.perf_counter()
            stop.set()
            for thread in threads:
                thread.join()
        if not overlapping(record["observations"], work):
            record["problems"].append("missing during: no observation overlapped the stage's work")
        held()
        record["post_stage"] = observe("post_stage")

    def tail():
        if cleanup and held():
            attempt("cleanup", cleanup)
        elif cleanup:
            record["cleanup"] = "not run: the slot belongs to a newer generation"
        record["post_cleanup"] = observe("post_cleanup")
        if lease:
            attempt("closing the stage", lambda: lease.close_stage(name))

    for part in (body, tail):
        try:
            part()
        except BaseException as error:  # Ctrl-C included: the record and the cleanup come first
            interrupted.append(error)
            record["problems"].append(f"interrupted: {type(error).__name__}")
    values = [o["bytes"] for o in record["observations"]]
    record["peak_observed"] = max(values) if values else None
    record["over_h"] = any(v > h for v in values)
    record["status"] = "fail" if record["over_h"] or record["problems"] else "pass"
    record["finished"] = now()
    if save:
        save(record)
    if interrupted:
        raise interrupted[0]
    return record


def overlapping(observations, work):
    """Whether an in-flight observation's span overlaps the work's; spans that only touch do not."""
    try:
        return any(o.get("at") == "during" and o["start"] < work["end"] and o["end"] > work["start"]
                   for o in observations)
    except (KeyError, TypeError):
        return False


def validate(record, policy):
    """Why a stage record is not evidence of its status: each stated measurement must be the one
    observed, an in-flight observation's span must overlap the work's, and peak, over_h and status
    must follow from the full observation list."""
    observations = record.get("observations")
    if not isinstance(observations, list) or not all(
            isinstance(o, dict) and type(o.get("bytes")) is int and o["bytes"] >= 0 for o in observations):
        return ["observations are missing or malformed"]
    if not all(type(o.get("tmpfs_bytes", 0)) is int and 0 <= o.get("tmpfs_bytes", 0) <= o["bytes"]
               for o in observations):  # the memory-backed part is held in the observation's bytes
        return ["an observation's tmpfs_bytes is malformed or more than its bytes"]
    if not all(isinstance(o.get("tmpfs", {}), dict) and all(type(v) is int and v >= 0 for v in o.get("tmpfs", {}).values())
               and sum(o.get("tmpfs", {}).values()) == o.get("tmpfs_bytes", 0) for o in observations if "tmpfs" in o):
        return ["an observation's tmpfs mounts do not add up to its tmpfs_bytes"]

    def at(*labels):
        return [o["bytes"] for o in observations if o.get("at") in labels]
    problems = [] if at("pre_stage") else ["missing the measurement before any reclaim"]
    labels = [o.get("at") for o in observations]
    switched = "switch" in record and record["switch"] != {}  # {}: no other platform to switch from
    if labels[:1] != ["pre_stage"] or labels.count("pre_stage") != 1:
        problems.append("the stage does not open with exactly one measurement")
    elif labels.count("pre_stage_after_switch") != switched or (switched and labels[1] != "pre_stage_after_switch"):
        problems.append("a switch needs exactly one measurement right after it, and only a switch has one")
    reclaimed = "reclaim" in record  # the stage's own reclaim ran, and the host was measured right after
    if labels.count("pre_stage_after_reclaim") != reclaimed or (
            reclaimed and labels[1 + switched:2 + switched] != ["pre_stage_after_reclaim"]):
        problems.append("a reclaim needs exactly one measurement right after the opening, and only a reclaim has one")
    if record.get("reclaimed") and not reclaimed:
        problems.append("the record states a reclaim it does not hold")
    for key, found in (("pre_stage", at("pre_stage_after_reclaim") or at("pre_stage_after_switch") or at("pre_stage")),
                       ("post_stage", at("post_stage")), ("post_cleanup", at("post_cleanup"))):
        if not found or record.get(key) != found[-1]:
            problems.append("missing " + key if not found else key + " is not its observation")
    if not isinstance(record.get("work"), dict) or not overlapping(observations, record["work"]):
        problems.append("no observation overlapped the stage's work")
    values = [o["bytes"] for o in observations]
    if record.get("peak_observed") != (max(values) if values else None):
        problems.append("peak_observed is not the largest observation")
    over = any(v > policy["hard_limit_bytes"] for v in values)
    if record.get("over_h") is not over:
        problems.append("over_h does not follow from the observations")
    if record.get("status") != ("fail" if over or record.get("problems") else "pass"):
        problems.append("status does not follow from the observations and problems")
    return problems


def opening(record):
    """The host as the stage's own reclaim judged it: after the platform switch when the stage made
    one, else before anything. None when not measured."""
    for label in ("pre_stage_after_switch", "pre_stage"):
        found = [o.get("bytes") for o in record.get("observations") or [] if isinstance(o, dict) and o.get("at") == label]
        if found:
            return found[0]
    return None


def docker(*args, check=True, timeout=120):
    """One docker command on this host; its output as text. Raises RuntimeError when it fails or does not
    answer within timeout seconds, OSError when there is no docker program."""
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"docker {args[0]} did not answer within {timeout} seconds") from None
    if check and done.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def slot_containers(slot):
    """The names of the containers, running or not, that holders of slot started, by the label each carries."""
    return docker("ps", "--all", "--filter", f"label={SLOT_LABEL}={slot}", "--format", "{{.Names}}").split()


def end_containers(slot, only=None):
    """Stop and remove every container that holders of slot started, and wait until Docker lists none: one can
    outlive its docker run, which removes it (--rm) only once it exits, and until then it writes into its
    platform's roots. Each carries the slot's identity (SLOT_LABEL), so another project's container, or another
    slot's, is never touched. A holder asks before it deletes anything (Lease.acquire), and a run before it packs
    or deletes what its containers wrote (ci/windows.py). only, when given, names the containers one run started:
    a run that lost the slot removes those alone, since the slot's others are its new holder's. Returns the names
    removed. Raises OSError or RuntimeError when Docker does not answer the first listing. Once it has listed one,
    raises Busy naming it until a listing shows it gone: docker rm --force, or a listing after it, may fail or not
    answer while the container still writes."""
    def listed():
        return [name for name in slot_containers(slot) if only is None or name in only]
    found = listed()
    if not found:
        return found
    left, why = found, "docker rm --force did not remove them"
    try:
        docker("rm", "--force", *found, check=False)  # one already being removed fails; the listing decides
    except (OSError, RuntimeError) as error:
        why = str(error)
    for _ in range(20):
        try:
            left = listed()
        except (OSError, RuntimeError) as error:
            why = f"Docker did not answer whether they are gone: {error}"
            break
        if not left:
            return found
        time.sleep(0.5)
    raise Busy(f"Docker listed the slot's containers {', '.join(left)}, and does not say they are gone ({why}): they "
               "may still write in its roots")


def fetch_crates(cwd, env, run=None):
    """Before an offline build, fetch what the cargo cache cannot give offline: a platform switch empties
    the downloads of a platform while another builds. ci/check.py calls it before every card that
    builds, whoever took the slot; the runners (ci/suite.py --k16, ci/windows.py) call it before a
    suite, and ci/windows.py before a card for each lock its prefetches() names. run runs each cargo
    fetch as execute() does, which it is by default; in Docker each runs in a container of its own.

    cargo fetch unpacks every crate it fetches, and with no target every platform's: offline, where the
    downloads are already there, it asks for the host's alone (in the arm64 container, 184 of yuki-core's
    383 MB of unpacked crates; the rest are Windows and wasm crates nothing there builds). Online it still
    downloads every platform's. An offline cargo metadata after it lists the build's target alone
    (check.clean(), dist.sbom()), so the host's downloads are all it needs."""
    run = run or execute
    if run([*FETCH, "--offline", "--target", "host-tuple"], cwd=cwd, env=env).returncode:
        online = {k: v for k, v in env.items() if k != "CARGO_NET_OFFLINE"}
        run(list(FETCH), cwd=cwd, env=online).check_returncode()


FETCH = ("cargo", "fetch", "--locked")


def walk(paths):
    """Logical and allocated bytes under paths, links and junctions never followed and a file with
    several names counted once, with every entry that could not be read.

    No entry is read through a link that took a directory's name. On POSIX each directory is opened
    without following a link, checked to be the one its parent showed, and its entries are read through
    that handle. Windows reads entries by name and then checks that the directory is still the one it
    listed, a link or junction counting the whole directory unreadable.

    Windows refuses an entry whose delete is pending, as one a running card removes, until it goes: a
    refusal is tried again a few times, and the entry counts as nothing once gone and as unreadable only
    while it stays refused."""
    total = {"logical": 0, "allocated": 0, "unreadable": []}
    seen, stack = set(), [(str(p), None) for p in paths]  # a path, and the lstat its parent read, if any

    def settled(read):  # read(), or None once its entry is gone
        for attempt in range(5):
            try:
                return read()
            except FileNotFoundError:
                return None
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def linked(info):
        return stat.S_ISLNK(info.st_mode) or \
            getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)

    def same(one, other):
        return (one.st_dev, one.st_ino) == (other.st_dev, other.st_ino)

    def entries(path, info):  # (path, lstat) of each entry of the directory info showed
        found = []
        if os.name != "nt":
            handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if not same(os.fstat(handle), info):
                    raise OSError(f"replaced before it was listed: {path}")
                for name in os.listdir(handle):
                    try:
                        child = settled(lambda: os.lstat(name, dir_fd=handle))
                    except OSError:
                        total["unreadable"].append(os.path.join(path, name))
                        continue
                    if child is not None:
                        found.append((os.path.join(path, name), child))
            finally:
                os.close(handle)
            return found
        for name in os.listdir(path):
            child_path = os.path.join(path, name)
            try:
                child = settled(lambda: os.lstat(child_path))
            except OSError:
                total["unreadable"].append(child_path)
                continue
            if child is not None:
                found.append((child_path, child))
        now = os.lstat(path)
        if linked(now) or not same(now, info):
            raise OSError(f"replaced while listed: {path}")
        return found

    def count(info):
        if info.st_nlink > 1:
            if (info.st_dev, info.st_ino) in seen:
                return
            seen.add((info.st_dev, info.st_ino))
        blocks = getattr(info, "st_blocks", None)
        total["logical"] += info.st_size
        total["allocated"] += info.st_size if blocks is None else blocks * 512
    while stack:
        path, info = stack.pop()
        if info is None:
            try:
                info = settled(lambda: os.lstat(path))
            except OSError:
                total["unreadable"].append(path)
                continue
            if info is None:
                continue
        if linked(info):
            continue
        if not stat.S_ISDIR(info.st_mode):
            count(info)
            continue
        try:
            listed = settled(lambda: entries(path, info))
        except OSError:
            total["unreadable"].append(path)
            continue
        for child_path, child in listed or ():
            if linked(child):
                continue
            if stat.S_ISDIR(child.st_mode):
                stack.append((child_path, child))
            else:
                count(child)
    return total

# walk() as a script for another platform's Python: each argument must be a directory there,
# reached without links.
WALK_SCRIPT = ("import json, os, stat, sys, time\n" + inspect.getsource(walk) +
               "total = walk(sys.argv[1:])\n"
               "total['unreadable'] += [p for p in sys.argv[1:]\n"
               "                        if not os.path.isdir(p) or os.path.realpath(p) != os.path.abspath(p)]\n"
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


# Runs as root in a WSL distribution with its Python. Its arguments name the distribution's CI user,
# the slot's lock as the distribution reaches it, the generation and token the caller holds, and the
# roots the targets lie under; it then empties each other argument, a directory the CI user owns under
# one of those roots, opened from / one component at a time without following any link. It skips a
# directory a process works in or holds, runs or maps a file under, and one with a mount at or below
# it or between its root and it; it reads every process and mount again for each directory, and
# removes nothing while any cannot be read. It first moves the directory's entries into a folder of
# its own inside it, checking right before each move that the lock still shows the caller's generation
# and token as the current holder, so nothing a newer holder reaches by name is touched once the slot
# changed hands. It then removes that folder, and any an earlier run left, through descriptors, never
# following a link, entering no mount (it reads the mounts again after opening each directory) and
# going on only while the slot stays the caller's, checked every half second.
EMPTY_SCRIPT = r'''
import json, os, pwd, re, stat, sys, time

PROC = "/proc"
owner, lock, generation, token = pwd.getpwnam(sys.argv[1]).pw_uid, sys.argv[2], int(sys.argv[3]), sys.argv[4]
roots = [os.path.abspath(root) for root in json.loads(sys.argv[5])]


class Lost(Exception):
    """The slot is no longer the caller's."""


def ours():
    """Whether the lock shows the caller's generation as the newest, held by its token and not ended."""
    try:
        names = set(os.listdir(lock))
        with open(os.path.join(lock, f"lease.{generation}"), encoding="utf-8") as handle:
            holder = json.load(handle)
    except (OSError, ValueError):
        return False
    newest = max((int(name[6:]) for name in names if re.fullmatch(r"lease\.[0-9]+", name)), default=None)
    return (newest == generation and isinstance(holder, dict) and holder.get("token") == token
            and not names & {f"lease.{generation}.released", f"lease.{generation}.recovered"})


checked = [0.0]


def still_ours(now=False):
    if now or time.monotonic() - checked[0] > 0.5:
        if not ours():
            raise Lost()
        checked[0] = time.monotonic()


def places():
    """Every path a live process other than this one works in, holds, runs or maps, or None if one
    cannot be read. This one holds each directory it empties open."""
    found = []
    try:
        me = os.path.basename(os.readlink(os.path.join(PROC, "self")))
    except OSError:
        return None
    for pid in filter(str.isdigit, os.listdir(PROC)):
        if pid == me:
            continue
        folder = os.path.join(PROC, pid)
        try:
            with open(os.path.join(folder, "status"), encoding="utf-8", errors="replace") as status:
                if any(line.startswith("State:") and line.split()[1:2] == ["Z"] for line in status):
                    continue
            links = [os.path.join(folder, name) for name in ("cwd", "exe")]
            links += [os.path.join(folder, "fd", fd) for fd in os.listdir(os.path.join(folder, "fd"))]
            with open(os.path.join(folder, "maps"), encoding="utf-8", errors="replace") as maps:
                found += [line.split(None, 5)[5].strip() for line in maps if len(line.split(None, 5)) == 6]
        except FileNotFoundError:
            continue  # it exited
        except OSError:
            return None
        for link in links:
            try:
                found.append(os.readlink(link))
            except FileNotFoundError:
                continue  # a descriptor closed meanwhile
            except OSError:
                return None
    return found


def mounts():
    """Every mount point, or None when they cannot be read."""
    try:
        with open(os.path.join(PROC, "self/mountinfo"), encoding="utf-8", errors="surrogateescape") as info:
            fields = [line.split() for line in info]
    except OSError:
        return None
    return [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), f[4]) for f in fields if len(f) > 4]


def opened(top):
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in [p for p in top.split("/") if p]:
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = inner
        return fd
    except BaseException:
        os.close(fd)
        raise


def below(place, top):
    return place == top or place.startswith(top.rstrip("/") + "/")


ASIDE = ".yuki-reclaim-"  # a folder of what a run moved out of a directory it empties, to be removed


def identity(fd, name=None):
    found = os.fstat(fd) if name is None else os.lstat(name, dir_fd=fd)
    return found.st_dev, found.st_ino


def mounted_below(top):
    points = mounts()
    return points is None or any(below(point, top) for point in points)


def set_aside(fd, moved):
    """Move every entry of the directory fd holds into a new folder inside it, owned as fd is, while
    the slot is the caller's, checked right before each move; moved counts the entries."""
    aside = f"{ASIDE}{generation}-{os.getpid()}"
    os.mkdir(aside, 0o700, dir_fd=fd)
    held = os.open(aside, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        os.fchown(held, owner, os.fstat(fd).st_gid)  # what a run leaves, the CI user can remove
        for name in os.listdir(fd):
            if not name.startswith(ASIDE):
                still_ours(now=True)
                os.rename(name, name, src_dir_fd=fd, dst_dir_fd=held)
                moved[0] += 1
    finally:
        os.close(held)


def clear(top, fd):
    """Remove everything in the directory fd holds, at or below top, deepest entries first. It holds
    one descriptor below fd at a time, opened without following a link, and climbs back only through
    ".." to the directory it came from, so no depth exhausts the stack or the descriptors. A mount
    found below top after it opens a directory stops it, so one that appears meanwhile is never
    entered. What is already gone, as another run removes the same leftovers, is passed over."""
    here, trail, names = fd, [], os.listdir(fd)  # trail: per level below fd, its name, parent, names left
    try:
        while names or trail:
            if not names:  # this directory is empty: climb back and remove it
                name, parent, names = trail.pop()
                gone, up = identity(here), fd if not trail else os.open("..", os.O_RDONLY | os.O_DIRECTORY,
                                                                         dir_fd=here)
                os.close(here)
                here = up
                if identity(here) != parent:
                    raise OSError("a directory moved while it was emptied")
                try:
                    if identity(here, name) == gone:
                        os.rmdir(name, dir_fd=here)
                except FileNotFoundError:
                    pass
                continue
            name = names.pop()
            still_ours()
            try:
                if not stat.S_ISDIR(os.lstat(name, dir_fd=here).st_mode):
                    os.unlink(name, dir_fd=here)
                    continue
                inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=here)
            except FileNotFoundError:
                continue
            trail.append((name, identity(here), names))
            if here != fd:
                os.close(here)
            here = inner
            if mounted_below(top):
                raise OSError("something was mounted below it while it was emptied")
            names = os.listdir(here)
    finally:
        if here != fd:
            os.close(here)


def empty(top, fd, moved):
    set_aside(fd, moved)
    for name in os.listdir(fd):
        if not name.startswith(ASIDE):
            continue
        try:
            if not stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                os.unlink(name, dir_fd=fd)
                continue
            held = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        except FileNotFoundError:
            continue
        try:
            if mounted_below(top):
                raise OSError("something was mounted below it while it was emptied")
            clear(top, held)
        finally:
            os.close(held)
        try:
            os.rmdir(name, dir_fd=fd)
        except FileNotFoundError:
            pass


report = {}
for top in map(os.path.abspath, sys.argv[6:]):
    try:
        still_ours(now=True)
    except Lost:
        report[top] = {"skipped": "the lock no longer shows the slot as the caller's"}
        continue
    root = next((root for root in roots if below(top, root) and top != root), None)
    if root is None:
        report[top] = {"skipped": "under none of the roots it was given"}
        continue
    try:
        fd = opened(top)
    except FileNotFoundError:
        report[top] = {"removed": 0}
        continue
    except OSError:
        report[top] = {"skipped": "not a directory reached without links"}
        continue
    removed = [0]
    try:
        seen, mounted = places(), mounts()
        if os.fstat(fd).st_uid != owner:
            report[top] = {"skipped": "not owned by the CI user"}
        elif seen is None or mounted is None:
            report[top] = {"skipped": "a process or the mounts could not be read"}
        elif any(below(point, top) or (below(top, point) and below(point, root) and point != root)
                 for point in mounted):
            report[top] = {"skipped": "something is mounted at or below it, or between its root and it"}
        elif any(below(place, top) for place in seen):
            report[top] = {"skipped": "a process works in it or holds, runs or maps a file under it"}
        else:
            empty(top, fd, removed)
            report[top] = {"removed": removed[0]}
    except Lost:
        report[top] = {"removed": removed[0], "skipped": "the lock no longer shows the slot as the caller's"}
    except OSError as error:
        report[top] = {"removed": removed[0], "skipped": str(error)}
    finally:
        os.close(fd)
print(json.dumps(report))
'''


def empty_in_wsl(cfg, distribution, paths, lock, generation, token, roots):
    """EMPTY_SCRIPT run as root inside a WSL distribution of this host, for roots Windows cannot reach,
    while generation and token of the slot at lock (as the distribution reaches it) are the caller's."""
    spec = next(s for s in cfg["platforms"].values() if s.get("wsl_distribution") == distribution)
    done = subprocess.run([spec["wsl_exe"], "--distribution", distribution, "--user", "root", "--exec",
                           "python3.12", "-", spec["wsl_user"], lock, str(generation), token, json.dumps(roots),
                           *paths], input=EMPTY_SCRIPT.encode(), capture_output=True, timeout=900)
    if done.returncode:
        raise OSError(f"cannot empty {paths} in {distribution}: "
                      + done.stderr.decode("utf-8", errors="replace").strip()[-300:])
    return json.loads(done.stdout.decode("utf-8").strip().splitlines()[-1])


OBSERVER = "YUKI_V4_OBSERVER"  # in a container, where its holder answers for the host it cannot see
# A question's suffix and its answer's, by who answers: the slot holder outside, for the host a container cannot
# see (HOST), or the container, for its cargo target in a tmpfs, which no walk outside reaches (MEMORY).
HOST, MEMORY = (".ask", ".answer"), (".memory-ask", ".memory-answer")
UNANSWERED = {HOST: "the slot holder did not observe the host",
              MEMORY: "the container did not measure its memory-backed mounts"}
CARGO_SEED = "/yuki-v41/cargo-home"  # in the arm64 container: the bind-mounted cargo downloads, read-only
SEED_SKIPS = ("registry/src", "git/checkouts")  # what cargo unpacks again from the downloads it keeps
CARGO_LINKED = ("registry/cache", "registry/index")  # the downloads cargo only reads offline


def observe_host(cfg):
    """One complete observation of the host: each controlled root and transfer directory in
    cfg["measured"], reached once from this side, plus every ignored, untracked and linked-worktree
    path of its repositories. Tracked source and .git are not build output. A root that cannot be
    reached without links, a registered repository git cannot read, a directory git cannot open or
    any unreadable entry fails the observation; nothing is counted as zero, and a repository is
    left out only by leaving it out of repos. In a container its slot holder started, the host is
    the one outside, which the holder observes on request (OBSERVER)."""
    if os.environ.get(OBSERVER) and cfg["name"] == current_host():
        return ask(Path(os.environ[OBSERVER]))["bytes"]
    paths, elsewhere = [], {}
    for top in cfg["measured"]:
        if top.startswith(WSL):
            distribution, _, inside = top[len(WSL):].partition("/")
            elsewhere.setdefault(distribution, []).append("/" + inside)
        else:
            paths.append(real_dir(top))
    for name, repo in cfg["repos"].items():
        if not (repo / ".git").exists():
            raise OSError(f"the registered repository {name} has no .git at {repo}")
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


def ask(directory, kind=HOST, timeout=1800, gone=None):
    """Bytes measured on the other side of a container's walls: a question of kind (HOST or MEMORY) left in
    directory, answered with {"bytes": N}, and for MEMORY each mount's bytes under "mounts", and why one could not
    be read under "incomplete" (larger()); or with why they could not be measured, which this raises. gone, when
    given, says whether anyone is left to answer, asked each second without an answer: once no one is, and no
    answer came while it asked, this returns None, which no measurement is: a container's tmpfs ends with it, and
    what it held after its last answer is in the record it leaves (contain())."""
    asked = directory / (uuid.uuid4().hex + kind[0])
    answer = asked.with_suffix(kind[1])
    exclusive(asked, b"")
    deadline = checked = time.monotonic()
    deadline += timeout
    try:
        while not answer.exists():
            if gone and time.monotonic() - checked >= 1:
                checked = time.monotonic()
                if gone() and not answer.exists():
                    return None
            if time.monotonic() > deadline:
                raise OSError(f"{UNANSWERED[kind]} within {timeout} seconds")
            time.sleep(0.1)
        value = json.loads(answer.read_bytes())
    finally:
        asked.unlink(missing_ok=True)
        answer.unlink(missing_ok=True)
    if "error" in value:
        raise OSError(value["error"])
    return value


def answer_observations(directory, measure, stop, kind=HOST, delivered=None):
    """The answering side of ask(): until stop is set, answer each question of kind in directory with one
    measurement, written whole. measure returns bytes, or a dict of them under "bytes" with its parts. delivered,
    when given, receives what measure returned once an answer holding it is written; an answer that could not be
    written leaves its question to be answered again."""
    while not stop.wait(0.1):
        for asked in sorted(directory.glob("*" + kind[0])):
            answer = asked.with_suffix(kind[1])
            # A client removes its question before its reply. A stale glob entry
            # must not consume the next observation after both files disappear.
            if answer.exists() or not asked.exists():
                continue
            got = None
            try:
                got = measure()
                value = dict(got, bytes=int(got["bytes"])) if isinstance(got, dict) else {"bytes": int(got)}
            except Exception as error:  # the asker fails its measurement, never counts it as zero
                value = {"error": portable(str(error))}
            if not asked.exists():  # an asker that gave up takes no answer
                continue
            try:
                write_json(answer, value)
            except OSError:  # the question stays, to be answered again
                continue
            if delivered and got is not None:
                delivered(got)


def mount_type(path, table=Path("/proc/self/mounts")):
    """The type of the filesystem path lies on, by the deepest mount point at or above it in Linux's mount
    table, a later mount on the same point hiding an earlier one; None where there is no such table."""
    try:
        lines = Path(table).read_bytes().splitlines()
    except FileNotFoundError:
        return None
    wanted, found = os.fsencode(os.path.abspath(path)), (b"", None)
    for line in lines:
        fields = line.split()
        if len(fields) < 3:
            continue
        point = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[1])  # the table's escapes
        if (wanted == point or wanted.startswith(point.rstrip(b"/") + b"/")) and len(point) >= len(found[0]):
            found = (point, fields[2].decode("utf-8", errors="replace"))
    return found[1]


def memory_backed(target):
    """The bytes a tmpfs at target holds: the most of its files' logical and allocated bytes and of the
    blocks the filesystem says are used, which also holds a file deleted while still open. An entry that
    cannot be read fails the measurement."""
    total = walk([target])
    if total["unreadable"]:
        raise OSError(f"{len(total['unreadable'])} entries could not be read, first {total['unreadable'][0]}")
    return max(total["logical"], total["allocated"], blocks_used(target))


def blocks_used(target):
    """The bytes of the blocks the filesystem at target says are used."""
    used = os.statvfs(target)
    return (used.f_blocks - used.f_bfree) * used.f_frsize


def larger(*values):
    """Of values, each what memory mounts held, {"bytes": N, "mounts": {name: N}}, or None where nothing was measured,
    the measured one whose mounts held the most together, with why one is incomplete, under "incomplete", when any is:
    a mount one of them could not read may have held more than it shows. None only when none was measured."""
    values = [value for value in values if value is not None]
    if not values:
        return None
    kept = {key: part for key, part in max(values, key=lambda value: value["bytes"]).items() if key != "incomplete"}
    why = next((value["incomplete"] for value in values if value.get("incomplete")), None)
    return dict(kept, incomplete=why) if why else kept


def cgroup_memory(folder=Path("/sys/fs/cgroup")):
    """This container's memory as its cgroup counts it, tmpfs pages and page cache included: the peak since
    it started, its limit, and how many processes the kernel killed for it; or why it cannot be read."""
    try:
        events = dict(line.split() for line in (folder / "memory.events").read_text().splitlines())
        return {"peak": int((folder / "memory.peak").read_text()),
                "max": (folder / "memory.max").read_text().strip(), "oom_kill": int(events["oom_kill"])}
    except (OSError, ValueError, KeyError) as error:
        return {"error": portable(str(error))}


def link_downloads(source, target):
    """Make target, a tmpfs's cargo home, reach the downloads in the cargo home at source, which the container
    mounts read-only: each folder in CARGO_LINKED becomes a link to source's, since cargo only reads it offline
    (ci-arm64/f/cargo-readonly-downloads-evidence.txt), so those bytes are counted once, on disk. Everything else
    is copied (links as links), but for what cargo unpacks again from the downloads (SEED_SKIPS) and the state it
    keeps at the top of its home (dot-files), which it makes again. target itself, a tmpfs's root that root owns,
    keeps its own mode and times. Returns the paths linked and the files copied, relative to target."""
    source, target, done = Path(source), Path(target), {"linked": [], "copied": []}

    def place(entry, inside):
        if inside in SEED_SKIPS or (entry.parent == source and entry.name.startswith(".")):
            return
        if inside in CARGO_LINKED:
            os.symlink(entry, target / inside)
            done["linked"].append(inside)
        elif entry.is_symlink():
            os.symlink(os.readlink(entry), target / inside)
            done["copied"].append(inside)
        elif entry.is_dir():
            (target / inside).mkdir()
            shutil.copystat(entry, target / inside)
            for child in sorted(entry.iterdir()):
                place(child, inside + "/" + child.name)
        else:
            shutil.copy2(entry, target / inside, follow_symlinks=False)
            done["copied"].append(inside)
    for entry in sorted(source.iterdir()):
        place(entry, entry.name)
    return done


def contain(observer, command, memory=None, downloads=None, mounts=Path("/proc/self/mounts")):
    """In a linux-aarch64 container: run command and, until it exits, answer each MEMORY question its slot
    holder leaves in observer with the bytes of each tmpfs in memory ({name: path}), which no walk outside the
    container reaches; a container without one answers that it holds nothing. An answer holds each mount's bytes
    now, or, when they held more together at one sample since the previous answer, or in an earlier answer not
    yet written, what each held then: the holder asks every few seconds, and a card's temporaries rise and fall in
    between. A value stays the container's to tell until an answer holding it is written. A mount a sample or an
    answer could not read leaves that value incomplete, with what the others held (larger()). Each tmpfs named
    in downloads ({name: source}) is first made to reach the cargo downloads at source (link_downloads()).
    Returns the command's exit code. On every way out but a kill it leaves <hostname>.memory.json in observer,
    written whole: under "final", what one more answer would tell once the command has ended, so what the mounts
    held since the last answer written, which the holder judges once the container is gone; that code; each
    mount's most bytes, as answered and as sampled every tenth of a second; what each tmpfs linked and copied;
    and the container's memory (cgroup_memory). A path that is not a tmpfs runs nothing: the holder already walks
    it on disk, and answering too would count it twice."""
    memory = {name: Path(path) for name, path in (memory or {}).items()}
    downloads = {name: Path(path) for name, path in (downloads or {}).items()}
    left = Path(observer) / (socket.gethostname() + ".memory.json")
    refused = [name for name, path in memory.items() if mount_type(path, mounts) != "tmpfs"]
    refused += [name for name in downloads if name not in memory]
    if refused:
        print(f"budget.py contain: {', '.join(refused)} is not a tmpfs, so nothing runs", file=sys.stderr)
        write_json(left, {"exit_code": 2, "final": {"bytes": 0, "mounts": {}}, "refused": refused})  # nothing ran
        return 2
    peaks = {name: {"answered_peak": 0, "sampled_peak": 0} for name in memory}
    # What the next answer tells besides the mounts now: since, the sample whose mounts held the most together since
    # the last answer measured; unsent, that answer's value until it is written; None for no such value. An answer
    # opens the next interval under lock, and a sample reads and keeps under it, so what a sample read is in the
    # interval it was read in.
    held, lock = {"since": None, "unsent": None}, threading.Lock()

    def read(bytes_of):  # each mount's bytes, and why one could not be read
        parts, why = {}, []
        for name, path in memory.items():
            try:
                parts[name] = bytes_of(path)
            except OSError as error:
                why.append(f"{name}: {portable(str(error))}")
        value = {"bytes": sum(parts.values()), "mounts": parts}
        return dict(value, incomplete="; ".join(why)) if why else value

    def measure():  # the time the next answer covers opens here
        now = read(memory_backed)
        with lock:
            value = held["unsent"] = larger(held["unsent"], held["since"], now)
            held["since"] = None
        return value

    def sent(value):  # an answer holding value is written: it is the holder's
        with lock:
            held["unsent"] = None
        for name, part in value["mounts"].items():
            peaks[name]["answered_peak"] = max(peaks[name]["answered_peak"], part)

    def sample():  # the used blocks only, which a walk between two answers could miss
        while not stop.wait(0.1):
            with lock:  # statvfs alone, so an answer waits no longer than one read of each mount
                now = read(blocks_used)
                held["since"] = larger(held["since"], now)
            for name, part in now["mounts"].items():
                peaks[name]["sampled_peak"] = max(peaks[name]["sampled_peak"], part)
    stop = threading.Event()
    threads = [threading.Thread(target=answer_observations, args=(Path(observer), measure, stop, MEMORY, sent),
                                daemon=True), threading.Thread(target=sample, daemon=True)]
    for thread in threads:
        thread.start()
    forwarded, reached, code = {}, {}, None
    try:
        try:
            for name, source in downloads.items():
                reached[name] = link_downloads(source, memory[name])
        except OSError as error:  # the command needs what it was to find there
            reached["error"] = portable(str(error))
            print(f"budget.py contain: the downloads are out of reach, so nothing runs: {reached['error']}",
                  file=sys.stderr)
            code = 2
        else:
            child = subprocess.Popen(command)
            if threading.current_thread() is threading.main_thread():  # docker stop, or Ctrl-C through docker run
                for number in (signal.SIGINT, signal.SIGTERM):
                    forwarded[number] = signal.signal(number, lambda number, frame: child.send_signal(number))
            code = child.wait()
            code = code if code >= 0 else 128 - code
    finally:
        for number, handler in forwarded.items():
            signal.signal(number, handler)
        stop.set()
        for thread in threads:
            thread.join()
        # No answer comes now: what an answer would tell is the holder's to judge.
        write_json(left, {"exit_code": code, "final": measure(), "mounts": peaks, "downloads": reached,
                          "cgroup": cgroup_memory()})
    return code


def precheck(cfg, planned_bytes, policy, out=None, measure=None):
    """Refuse a stage that knows the logical size it is about to create before it creates anything:
    when the host's total now plus planned_bytes exceeds H, or the total cannot be measured, raise
    Refused with a failing stage record. The record, passing or failing, is written to out, else
    added to the host's lease log. DESK-005's packaging calls this, through `budget.py precheck`,
    with the sparseimage's size before electron-builder makes the dmg; the stage itself still runs
    in the slot under stage(), which this does not replace."""
    planned = int(planned_bytes)
    if planned < 0:
        raise ValueError("planned_bytes must not be negative")
    h = policy["hard_limit_bytes"]
    record = {"stage": cfg["name"] + ":precheck", "h_bytes": h, "warning_bytes": policy["warning_bytes"],
              "started": now(), "planned_bytes": planned, "pre_stage": None, "problems": []}
    try:
        record["pre_stage"] = int((measure or (lambda: observe_host(cfg)))())
    except Exception as error:  # a failed measurement is recorded, never read as zero
        record["problems"].append(f"missing pre_stage: {error}")
    if record["pre_stage"] is not None and record["pre_stage"] + planned > h:
        record["problems"].append(f"over H with the planned output: {record['pre_stage']} + {planned} > {h}; "
                                  "the stage did not run")
    record["problems"] = [portable(problem) for problem in record["problems"]]
    record["status"] = "fail" if record["problems"] else "pass"
    record["finished"] = now()
    if out is not None:
        write_json(Path(out), record)
    else:
        make_real_dir(cfg["lock"])
        with open(Path(cfg["lock"]) / "lease-log.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": now(), "event": "precheck", "platform": platform_name(), **record}) + "\n")
    if record["problems"]:
        raise Refused(record)
    return record


def main():
    if sys.argv[1:2] == ["contain"]:
        parser = argparse.ArgumentParser(prog="budget.py contain", description=contain.__doc__)
        parser.add_argument("observer", type=Path)
        parser.add_argument("--tmpfs", action="append", default=[], metavar="NAME=PATH")
        parser.add_argument("--downloads", action="append", default=[], metavar="NAME=FROM")
        at = sys.argv.index("--") if "--" in sys.argv else len(sys.argv)
        args, command = parser.parse_args(sys.argv[2:at]), sys.argv[at + 1:]
        if not command:
            parser.error("contain needs a command after --")
        pairs = {option: dict(item.split("=", 1) for item in getattr(args, option))
                 for option in ("tmpfs", "downloads")}
        return contain(args.observer, command, memory=pairs["tmpfs"], downloads=pairs["downloads"])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["observe", "env", "precheck"])
    parser.add_argument("--host")
    parser.add_argument("--planned-bytes", type=int, help="precheck: the logical size the stage will create")
    parser.add_argument("--out", type=Path, help="precheck: where to write the stage record")
    args = parser.parse_args()
    if args.command == "precheck" and (args.planned_bytes is None or args.out is None):
        parser.error("precheck needs --planned-bytes and --out")
    policy, cfg = load_policy(), host(load_roots(), args.host)
    if args.command == "precheck":
        try:
            record = precheck(cfg, args.planned_bytes, policy, out=args.out)
        except Refused as refused:
            record = refused.record
        print(json.dumps({key: record[key] for key in ("status", "pre_stage", "planned_bytes", "problems")}))
        return 0 if record["status"] == "pass" else 1
    if args.command == "env":
        print(json.dumps(controlled_env(policy, cfg["controlled_root"], cfg["env_root"]), indent=2))
        return 0
    started = time.monotonic()
    total = observe_host(cfg)
    print(json.dumps({"host": cfg["name"], "bytes": total, "h_bytes": policy["hard_limit_bytes"],
                      "over_h": total > policy["hard_limit_bytes"], "seconds": round(time.monotonic() - started, 1)}))
    return 0


if __name__ == "__main__":
    with contextlib.suppress(BrokenPipeError):
        sys.exit(main())
