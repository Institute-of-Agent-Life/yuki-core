#!/usr/bin/env python3
"""SnowLuma container lifecycle watchdog: display recovery, RSS limit, safe periodic restart."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

SUPERVISOR_CONF = "/etc/supervisord.conf"
STATE_PATH = Path("/tmp/yuki-snowluma-lifecycle.json")


def _log(message: str) -> None:
    sys.stderr.write(f"[yuki-snowluma-lifecycle] {message}\n")
    sys.stderr.flush()


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _supervisorctl(*args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    cmd = ["supervisorctl", "-c", SUPERVISOR_CONF, *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"supervisorctl_failed args={args} error={type(exc).__name__}")
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def _reap_children() -> None:
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError:
            break
        if pid <= 0:
            break


def _tcp_port_states(port: int) -> tuple[bool, int]:
    target_hex = f"{port:04X}"
    listening = False
    established = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 4 or ":" not in fields[1]:
                continue
            if fields[1].rsplit(":", 1)[1].upper() != target_hex:
                continue
            if fields[3] == "0A":
                listening = True
            elif fields[3] == "01":
                established += 1
    return listening, established


def _find_process_cmdline(name_substr: str) -> list[str] | None:
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            stat_text = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen < 0 or stat_text[rparen + 2 :].split()[0] == "Z":
                continue
            raw = Path(f"/proc/{entry}/cmdline").read_bytes()
            if not raw:
                continue
            cmd = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
            if cmd and name_substr in os.path.basename(cmd[0]):
                return cmd
        except OSError:
            continue
    return None


def _x11_socket_ready() -> bool:
    display = os.environ.get("DISPLAY", ":1")
    num = display.lstrip(":").split(".", 1)[0] or "1"
    return Path(f"/tmp/.X11-unix/X{num}").is_socket()


def _managed_rss_mib() -> float:
    total_kb = 0
    markers = ["/opt/qq/qq", "/usr/bin/qq", "/app/runtime/index.mjs"]
    override_qq = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip().lower()
    if override_qq:
        markers.append(override_qq)
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0.0
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            raw_cmd = Path(f"/proc/{entry}/cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmd_text = raw_cmd.decode("utf-8", errors="replace").lower()
            if not any(marker in cmd_text for marker in markers):
                continue
            for line in Path(f"/proc/{entry}/status").read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        total_kb += int(parts[1])
                    break
        except OSError:
            continue
    return round(total_kb / 1024.0, 2)


def _bot_lifecycle_endpoint() -> tuple[str, str] | None:
    data_dir = Path(os.environ.get("SNOWLUMA_DATA", "/app/data"))
    config_path = data_dir / "config" / "onebot.json"
    if not config_path.is_file():
        return None
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    clients = (payload.get("networks") or {}).get("wsClients") or []
    for item in clients:
        if not isinstance(item, dict) or item.get("name") != "yuki":
            continue
        ws_url = str(item.get("url", "")).strip()
        token = str(item.get("accessToken", "")).strip()
        if not ws_url or not token:
            return None
        parsed = urllib.parse.urlsplit(ws_url)
        scheme = "https" if parsed.scheme == "wss" else "http"
        base_path = parsed.path.rstrip("/")
        if base_path.endswith("/ws"):
            state_path = base_path[:-3] + "/lifecycle-state"
        else:
            state_path = "/onebot/v11/snowluma/lifecycle-state"
        url = urllib.parse.urlunsplit((scheme, parsed.netloc, state_path, "", ""))
        return url, token
    return None


def _query_bot_state() -> dict[str, object] | None:
    endpoint = _bot_lifecycle_endpoint()
    if endpoint is None:
        return None
    url, token = endpoint
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with _no_proxy_opener().open(request, timeout=3.0) as response:
            if int(getattr(response, "status", 200)) != 200:
                return None
            payload = json.loads(response.read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None


def _qq_program_names() -> list[str]:
    completed = _supervisorctl("status", timeout=5.0)
    names = ["qq"]
    for line in completed.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("qq-extra-"):
            names.append(parts[0])
    return names


def _clean_stale_hook_sockets() -> None:
    uid = os.environ.get("SNOWLUMA_UID", "1000").strip() or "1000"
    runtime_dir = (
        os.environ.get("SNOWLUMA_HOOK_RUNTIME_DIR")
        or os.environ.get("XDG_RUNTIME_DIR")
        or f"/tmp/runtime-{uid}"
    )
    if not runtime_dir:
        return
    root = Path(runtime_dir)
    if not root.is_dir():
        return
    for sock in root.glob("mojo.*.*.sock"):
        parts = sock.name.split(".")
        if len(parts) >= 3 and parts[1].isdigit():
            if not Path(f"/proc/{parts[1]}").exists():
                try:
                    sock.unlink(missing_ok=True)
                except OSError:
                    pass


def _write_state(state: dict[str, object]) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError:
        pass


def _perform_ordered_restart(reason: str, state: dict[str, object]) -> None:
    _log(f"safe_restart_begin reason={reason}")
    state["status"] = "restarting"
    state["deferred_reason"] = None
    state["pending_reason"] = reason
    _write_state(state)

    qq_programs = _qq_program_names()
    steps = [_supervisorctl("stop", "snowluma", timeout=25.0)]
    try:
        steps.extend(_supervisorctl("stop", prog) for prog in qq_programs)
        _clean_stale_hook_sockets()
    finally:
        steps.extend(_supervisorctl("start", prog) for prog in qq_programs)
        time.sleep(2.0)
        steps.append(_supervisorctl("start", "snowluma"))
    state["pending_reason"] = None
    failed = [step.args[-1] for step in steps if step.returncode]
    if failed:
        state["status"] = "restart_failed"
        _log(f"safe_restart_failed reason={reason} services={failed}")
    else:
        state["status"] = "running"
        state["last_restart_at"] = datetime.now(UTC).isoformat()
        state["last_restart_reason"] = reason
        state["restart_count"] = int(state.get("restart_count", 0)) + 1
        _log(f"safe_restart_complete reason={reason} count={state['restart_count']}")
    _write_state(state)


def main() -> int:
    tick_seconds = max(0.5, _float_env("SNOWLUMA_LIFECYCLE_TICK_SECONDS", 15.0))
    soft_limit_mib = _int_env("SNOWLUMA_MEMORY_SOFT_LIMIT_MIB", 0)
    interval_hours = _float_env("SNOWLUMA_RESTART_INTERVAL_HOURS", 0.0)
    interval_seconds = interval_hours * 3600.0
    quiet_seconds_required = _int_env("SNOWLUMA_RESTART_QUIET_SECONDS", 120)
    cooldown_seconds = _int_env("SNOWLUMA_RESTART_COOLDOWN_SECONDS", 600)
    breach_samples_required = max(1, _int_env("SNOWLUMA_MEMORY_BREACH_SAMPLES", 3))

    running = True

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    started_mono = time.monotonic()
    last_attempt_mono: float | None = None
    memory_breaches = 0
    saved_x11vnc_cmd: list[str] | None = None
    xvfb_seen = False

    state: dict[str, object] = {
        "status": "running",
        "started_at": datetime.now(UTC).isoformat(),
        "last_restart_at": None,
        "last_restart_reason": None,
        "restart_count": 0,
        "pending_reason": None,
        "deferred_reason": None,
        "managed_rss_mib": 0.0,
        "soft_limit_mib": soft_limit_mib,
        "restart_interval_hours": interval_hours,
        "x11vnc_recoveries": 0,
    }
    _write_state(state)

    while running:
        _reap_children()
        now = time.monotonic()

        # 1. Display infrastructure liveness (Xvfb + x11vnc).
        if _x11_socket_ready():
            xvfb_seen = True
            vnc_listening, vnc_clients = _tcp_port_states(5900)
            if vnc_listening:
                if saved_x11vnc_cmd is None:
                    saved_x11vnc_cmd = _find_process_cmdline("x11vnc")
            elif saved_x11vnc_cmd:
                _log("x11vnc_not_listening recovering with captured cmdline")
                try:
                    subprocess.Popen(
                        saved_x11vnc_cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    state["x11vnc_recoveries"] = int(state.get("x11vnc_recoveries", 0)) + 1
                except OSError as exc:
                    _log(f"x11vnc_recovery_failed error={exc}")
        else:
            vnc_listening, vnc_clients = False, 0
            if xvfb_seen:
                _log("xvfb_socket_lost shutting_down_supervisord_for_container_recovery")
                _supervisorctl("shutdown", timeout=10.0)
                return 0

        # 2. Memory RSS sampling (excludes page cache).
        rss_mib = _managed_rss_mib()
        state["managed_rss_mib"] = rss_mib
        if soft_limit_mib > 0 and rss_mib >= soft_limit_mib:
            memory_breaches += 1
        else:
            memory_breaches = 0

        # 3. Determine whether a safe restart is due.
        in_cooldown = (
            last_attempt_mono is not None and (now - last_attempt_mono) < cooldown_seconds
        )
        periodic_base = last_attempt_mono if last_attempt_mono is not None else started_mono
        pending_reason = None
        if not in_cooldown:
            if memory_breaches >= breach_samples_required:
                pending_reason = "memory_soft_limit"
            elif interval_seconds > 0 and (now - periodic_base) >= interval_seconds:
                pending_reason = "periodic"

        # Only current evidence of an idle Bot allows an opt-in restart.
        deferred_reason: str | None = None
        if pending_reason is not None:
            bot_state = _query_bot_state()
            if vnc_clients > 0:
                deferred_reason = "vnc_client_connected"
            elif bot_state is None or not {
                "display_active", "in_flight_count", "quiet_seconds"
            } <= bot_state.keys():
                deferred_reason = "bot_state_unknown"
            elif bot_state["display_active"] is not False:
                deferred_reason = "bot_display_active"
            elif bot_state["in_flight_count"] != 0:
                deferred_reason = "bot_in_flight"
            elif not isinstance(bot_state["quiet_seconds"], (int, float)) or not (
                bot_state["quiet_seconds"] >= quiet_seconds_required
            ):
                deferred_reason = "quiet_window"

            if deferred_reason is None:
                _perform_ordered_restart(pending_reason, state)
                last_attempt_mono = time.monotonic()
                memory_breaches = 0
            else:
                state["pending_reason"] = pending_reason
                state["deferred_reason"] = deferred_reason
                _write_state(state)
        else:
            state["pending_reason"] = None
            state["deferred_reason"] = None
            _write_state(state)

        deadline = time.monotonic() + tick_seconds
        while running and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
