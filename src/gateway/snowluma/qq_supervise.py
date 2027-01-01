#!/usr/bin/env python3
"""Linux PR_SET_CHILD_SUBREAPER wrapper for QQ under supervisord.

Prevents Electron app.relaunch() + setsid() from causing supervisor dual-process
fights or FATAL states, cleans stale Chromium Singleton* locks per HOME, and
guarantees full descendant shutdown within supervisord's 10s stopwaitsecs.
"""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36
RELAUNCH_GRACE_CLEAN_SECONDS = 2.0
RELAUNCH_GRACE_CRASH_SECONDS = 0.5
STOP_SIGTERM_WAIT_SECONDS = 6.0
STOP_SIGKILL_WAIT_SECONDS = 2.0
POLL_INTERVAL_SECONDS = 0.1
SINGLETON_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def _log(message: str) -> None:
    sys.stderr.write(f"[yuki-qq-supervise] {message}\n")
    sys.stderr.flush()


def _resolve_real_qq() -> str:
    self_real = os.path.realpath(__file__)
    candidates: list[str] = []
    override = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip()
    if override:
        candidates.append(override)
    candidates.extend(("/opt/QQ/qq", "/usr/bin/qq"))
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            if os.path.realpath(candidate) != self_real:
                return candidate
    raise RuntimeError("real qq executable not found")


def _proc_entries() -> dict[int, tuple[int, str]]:
    """Return {pid: (ppid, state)} for all numeric /proc entries."""
    result: dict[int, tuple[int, str]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 2:
            continue
        state = fields[0]
        try:
            ppid = int(fields[1])
        except ValueError:
            continue
        result[pid] = (ppid, state)
    return result


def _descendants(root_pid: int) -> list[int]:
    """Return all live (non-zombie) descendant PIDs of root_pid via full tree walk."""
    table = _proc_entries()
    children_by_parent: dict[int, list[int]] = {}
    for pid, (ppid, _state) in table.items():
        children_by_parent.setdefault(ppid, []).append(pid)
    found: list[int] = []
    stack = list(children_by_parent.get(root_pid, ()))
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen or pid == root_pid:
            continue
        seen.add(pid)
        entry = table.get(pid)
        if entry is None:
            continue
        _ppid, state = entry
        if state != "Z":
            found.append(pid)
        stack.extend(children_by_parent.get(pid, ()))
    return found


def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def _read_exe(pid: int) -> str:
    try:
        return os.path.realpath(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _read_home(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    for item in raw.split(b"\x00"):
        if item.startswith(b"HOME="):
            return item[5:].decode("utf-8", errors="replace")
    return ""


def _is_main_qq_process(pid: int, real_qq_real: str, real_qq_name: str) -> bool:
    cmdline = _read_cmdline(pid)
    if not cmdline:
        return False
    if any(arg.startswith("--type=") for arg in cmdline[1:]):
        return False
    exe = _read_exe(pid)
    if exe and exe == real_qq_real:
        return True
    # Support script-based executables (e.g. isolated test harnesses) where /proc/pid/exe
    # is the interpreter while argv[0] or argv[1] is the target script.
    for token in cmdline[:2]:
        if token == real_qq_real or os.path.basename(token) == real_qq_name:
            if os.path.realpath(token) == real_qq_real:
                return True
    return False


def _same_home_external_main_qqs(
    my_pid: int, home: str, real_qq_real: str, real_qq_name: str
) -> list[int]:
    if not home:
        return []
    table = _proc_entries()
    matches: list[int] = []
    for pid, (_ppid, state) in table.items():
        if pid == my_pid or state == "Z":
            continue
        if _is_main_qq_process(pid, real_qq_real, real_qq_name) and _read_home(pid) == home:
            matches.append(pid)
    return matches


def _clean_singleton_locks(home: str) -> None:
    if not home:
        return
    qq_config = Path(home) / ".config" / "QQ"
    for name in SINGLETON_FILES:
        target = qq_config / name
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def _clean_dead_hook_sockets(dead_pids: set[int]) -> None:
    runtime_dir = os.environ.get("SNOWLUMA_HOOK_RUNTIME_DIR") or os.environ.get(
        "XDG_RUNTIME_DIR", ""
    )
    if not runtime_dir or not dead_pids:
        return
    root = Path(runtime_dir)
    if not root.is_dir():
        return
    for pid in dead_pids:
        for sock in root.glob(f"mojo.{pid}.*.sock"):
            try:
                sock.unlink(missing_ok=True)
            except OSError:
                pass


def _reap_children(dead_pids: set[int]) -> dict[int, int]:
    exited: dict[int, int] = {}
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError as exc:
            if exc.errno == errno.ECHILD:
                break
            break
        if pid <= 0:
            break
        dead_pids.add(pid)
        if os.WIFEXITED(status):
            exited[pid] = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            exited[pid] = 128 + os.WTERMSIG(status)
        else:
            exited[pid] = 1
    return exited


def _signal_pids(pids: list[int], sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            continue
        except PermissionError:
            continue


def _terminate_subtree(
    my_pid: int, dead_pids: set[int], *, term_wait: float, kill_wait: float
) -> None:
    live = _descendants(my_pid)
    if not live:
        return
    _signal_pids(live, signal.SIGTERM)
    deadline = time.monotonic() + term_wait
    while time.monotonic() < deadline:
        _reap_children(dead_pids)
        live = _descendants(my_pid)
        if not live:
            return
        time.sleep(POLL_INTERVAL_SECONDS)
    live = _descendants(my_pid)
    if live:
        _signal_pids(live, signal.SIGKILL)
        kill_deadline = time.monotonic() + kill_wait
        while time.monotonic() < kill_deadline:
            _reap_children(dead_pids)
            if not _descendants(my_pid):
                return
            time.sleep(POLL_INTERVAL_SECONDS)


def _enable_subreaper() -> None:
    try:
        try:
            libc = ctypes.CDLL("libc.so.6")
        except OSError:
            libc = ctypes.CDLL(None)
        libc.prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        libc.prctl.restype = ctypes.c_int
        rc = libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
        if rc != 0:
            _log(f"warning: prctl(PR_SET_CHILD_SUBREAPER) returned {rc}")
    except (OSError, AttributeError) as exc:
        _log(f"warning: cannot enable child subreaper: {exc}")


def main() -> int:
    real_qq = _resolve_real_qq()
    real_qq_real = os.path.realpath(real_qq)
    real_qq_name = os.path.basename(real_qq_real)
    home = os.environ.get("HOME", "")
    my_pid = os.getpid()

    # Clear any stale same-HOME orphan left over from a prior SIGKILL before launching.
    orphans = _same_home_external_main_qqs(my_pid, home, real_qq_real, real_qq_name)
    if orphans:
        _log(f"clearing stale same-HOME qq orphan(s) home={home} pids={orphans}")
        _signal_pids(orphans, signal.SIGTERM)
        orphan_deadline = time.monotonic() + 3.0
        while time.monotonic() < orphan_deadline:
            if not _same_home_external_main_qqs(my_pid, home, real_qq_real, real_qq_name):
                break
            time.sleep(POLL_INTERVAL_SECONDS)
        remaining = _same_home_external_main_qqs(my_pid, home, real_qq_real, real_qq_name)
        if remaining:
            _signal_pids(remaining, signal.SIGKILL)
            time.sleep(0.2)

    _clean_singleton_locks(home)
    _enable_subreaper()

    stop_requested = False

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    dead_pids: set[int] = set()
    proc = subprocess.Popen([real_qq, *sys.argv[1:]])
    tracked_main_pid = proc.pid
    _log(f"started home={home} pid={tracked_main_pid} bin={real_qq}")

    last_main_exit_code = 0
    relaunch_deadline: float | None = None

    while True:
        if stop_requested:
            _log(f"stopping home={home} main_pid={tracked_main_pid}")
            _terminate_subtree(
                my_pid,
                dead_pids,
                term_wait=STOP_SIGTERM_WAIT_SECONDS,
                kill_wait=STOP_SIGKILL_WAIT_SECONDS,
            )
            _clean_dead_hook_sockets(dead_pids)
            _clean_singleton_locks(home)
            return 0

        exited = _reap_children(dead_pids)
        if tracked_main_pid in exited:
            last_main_exit_code = exited[tracked_main_pid]
            dead_pids.add(tracked_main_pid)

        live_descendants = _descendants(my_pid)
        live_mains = [
            pid
            for pid in live_descendants
            if _is_main_qq_process(pid, real_qq_real, real_qq_name)
        ]

        if live_mains:
            if tracked_main_pid not in live_mains:
                new_main = min(live_mains)
                _log(
                    f"qq_relaunch_adopted home={home} old_pid={tracked_main_pid} new_pid={new_main}"
                )
                tracked_main_pid = new_main
            relaunch_deadline = None
        else:
            now = time.monotonic()
            if relaunch_deadline is None:
                grace = (
                    RELAUNCH_GRACE_CLEAN_SECONDS
                    if last_main_exit_code == 0
                    else RELAUNCH_GRACE_CRASH_SECONDS
                )
                relaunch_deadline = now + grace
            elif now >= relaunch_deadline:
                _log(
                    f"qq_exited home={home} last_pid={tracked_main_pid} code={last_main_exit_code}"
                )
                _terminate_subtree(my_pid, dead_pids, term_wait=1.5, kill_wait=0.5)
                _clean_dead_hook_sockets(dead_pids)
                _clean_singleton_locks(home)
                return last_main_exit_code

        if dead_pids:
            _clean_dead_hook_sockets(dead_pids)
            dead_pids.clear()

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
