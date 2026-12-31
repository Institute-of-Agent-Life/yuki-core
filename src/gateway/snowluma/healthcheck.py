#!/usr/bin/env python3
"""Read-only healthcheck and lifecycle status probe for the SnowLuma container."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SUPERVISOR_CONF = "/etc/supervisord.conf"
LIFECYCLE_STATE_PATH = Path("/tmp/yuki-snowluma-lifecycle.json")


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _supervisor_programs() -> tuple[bool, dict[str, str]]:
    try:
        completed = subprocess.run(
            ["supervisorctl", "-c", SUPERVISOR_CONF, "status"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False, {}
    statuses: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            statuses[parts[0]] = parts[1]
    return bool(statuses), statuses


def _tcp_port_states(port: int) -> tuple[bool, int]:
    """Return (listening, established_count) for IPv4+IPv6 TCP port from /proc/net/tcp*."""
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
            if len(fields) < 4:
                continue
            local = fields[1]
            state = fields[3]
            if ":" not in local:
                continue
            local_port = local.rsplit(":", 1)[1].upper()
            if local_port != target_hex:
                continue
            if state == "0A":
                listening = True
            elif state == "01":
                established += 1
    return listening, established


def _x11_socket_ready() -> bool:
    display = os.environ.get("DISPLAY", ":1")
    num = display.lstrip(":").split(".", 1)[0] or "1"
    return Path(f"/tmp/.X11-unix/X{num}").is_socket()


def _webui_ok(port: int) -> bool:
    opener = _no_proxy_opener()
    for path in ("/api/auth/state", "/robots.txt", "/"):
        url = f"http://127.0.0.1:{port}{path}"
        try:
            with opener.open(url, timeout=2.5) as response:
                if 200 <= int(getattr(response, "status", 200)) < 400:
                    return True
        except urllib.error.HTTPError as exc:
            if 200 <= exc.code < 400:
                return True
        except (OSError, urllib.error.URLError):
            continue
    return False


def _resolve_real_qq() -> str:
    override = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip()
    for candidate in ([override] if override else []) + ["/opt/QQ/qq", "/usr/bin/qq"]:
        if os.path.isfile(candidate):
            return os.path.realpath(candidate)
    return "/opt/QQ/qq"


def _qq_mains_by_home() -> dict[str, list[int]]:
    real_qq = _resolve_real_qq()
    real_qq_name = os.path.basename(real_qq)
    by_home: dict[str, list[int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return by_home
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            state = stat_text[rparen + 2 :].split()[0]
            if state == "Z":
                continue
            raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmd = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
            if not cmd or any(arg.startswith("--type=") for arg in cmd[1:]):
                continue
            exe = os.path.realpath(f"/proc/{pid}/exe")
            is_qq = exe == real_qq
            if not is_qq:
                for token in cmd[:2]:
                    if (
                        os.path.basename(token) == real_qq_name
                        and os.path.realpath(token) == real_qq
                    ):
                        is_qq = True
                        break
            if not is_qq:
                continue
            raw_env = Path(f"/proc/{pid}/environ").read_bytes()
            home = "/app"
            for item in raw_env.split(b"\x00"):
                if item.startswith(b"HOME="):
                    home = item[5:].decode("utf-8", errors="replace") or "/app"
                    break
            by_home.setdefault(home, []).append(pid)
        except OSError:
            continue
    return by_home


def _managed_rss_mib() -> float:
    total_kb = 0
    markers = ["/opt/qq/qq", "/usr/bin/qq", "/app/runtime/index.mjs"]
    override_qq = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip().lower()
    if override_qq:
        markers.append(override_qq)
    try:
        names = os.listdir("/proc")
    except OSError:
        return 0.0
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmd_text = raw_cmd.decode("utf-8", errors="replace").lower()
            if not any(marker in cmd_text for marker in markers):
                continue
            for line in Path(f"/proc/{pid}/status").read_text(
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


def collect() -> dict[str, object]:
    sup_ok, programs = _supervisor_programs()
    required_programs = ["qq", "snowluma"] + sorted(
        name for name in programs if name.startswith("qq-extra-")
    )
    missing_or_down = [
        name for name in required_programs if programs.get(name) != "RUNNING"
    ]
    x11_ok = _x11_socket_ready()
    vnc_listening, vnc_clients = _tcp_port_states(5900)
    webui_port = int(os.environ.get("SNOWLUMA_WEBUI_PORT", "5099") or 5099)
    webui_ok = _webui_ok(webui_port)
    qq_by_home = _qq_mains_by_home()
    duplicate_homes = {home: pids for home, pids in qq_by_home.items() if len(pids) > 1}
    lifecycle_state: dict[str, object] = {}
    if LIFECYCLE_STATE_PATH.is_file():
        try:
            loaded = json.loads(LIFECYCLE_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                lifecycle_state = loaded
        except (OSError, json.JSONDecodeError):
            pass
    reasons: list[str] = []
    if not sup_ok:
        reasons.append("supervisord_unavailable")
    if missing_or_down:
        reasons.append("programs_not_running:" + ",".join(missing_or_down))
    if not x11_ok:
        reasons.append("xvfb_socket_missing")
    if not vnc_listening:
        reasons.append("x11vnc_not_listening")
    if not webui_ok:
        reasons.append("webui_unreachable")
    if duplicate_homes:
        reasons.append("duplicate_qq_process")
    return {
        "healthy": not reasons,
        "reasons": reasons,
        "supervisor_programs": programs,
        "x11_socket": x11_ok,
        "vnc_listening": vnc_listening,
        "vnc_clients": vnc_clients,
        "webui_port": webui_port,
        "webui_ok": webui_ok,
        "qq_mains_by_home": qq_by_home,
        "managed_rss_mib": _managed_rss_mib(),
        "lifecycle": lifecycle_state,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    snapshot = collect()
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False))
    elif not snapshot["healthy"]:
        sys.stderr.write("unhealthy: " + "; ".join(snapshot["reasons"]) + "\n")
    return 0 if snapshot["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
