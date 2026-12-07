"""Run released extension plugins, and a peer with no SDK, on the released Plugin Base 1.4 Host.

Each run is one Host data directory on the stable base: one [[plugins]] row made from the plugin's own
plugin.toml, its child started through relay.py so every frame is recorded, the Host started until the plugin is
online and has made its one business call, then stopped and started cold once more. What a plugin or the Host
reaches upstream (Telegram's API, the main model, web-fetch's HTTP proxy) is a fake on loopback. On macOS the
Host and every child it starts run under sandbox-exec, outbound connections and binds limited to loopback;
elsewhere nothing confines them but the loopback upstreams they are given."""

from contextlib import contextmanager
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import stat
import subprocess
import sys
import threading
import time
import tomllib
import uuid
import zipfile

from tests.peers.base.joint import free_address, wait_until

RELAY = Path(__file__).with_name("relay.py")
SANDBOX = """(version 1)
(allow default)
(deny network-outbound)
(allow network-outbound (remote ip "localhost:*"))
(allow network-outbound (remote unix-socket))
(deny network-bind)
(allow network-bind (local ip "localhost:*"))
(allow network-bind (local unix-socket))
"""
CONFINED = platform.system() == "Darwin"
NETWORK = ("sandbox-exec: the Host and its children connect and bind on loopback only" if CONFINED
           else "not confined by the OS: every upstream the Host and plugins are given is on loopback")
# web-fetch's one business call. The main model asks for this document at joint.py's fixed public address, since
# web-fetch reads no private one; only the loopback proxy answers for it, through CONNECT.
DOCUMENT = "http://93.184.216.34:8100/document"
PAGE = ("CORE-074 fixed document\n" + "released web-fetch on the released 1.4 Host\n" * 4).encode()
PROXIED = [["CONNECT", "93.184.216.34:8100"], ["GET", "/document", "93.184.216.34:8100"]]
# memory-maintenance's one business call: a scan job under scope "own", which allows maintenance.audit only.
JOB = {"action": "scan", "scope": "own", "purpose": "quality"}
# The plugin.toml keys a [[plugins]] row carries; any other would be dropped unseen.
MANIFEST = {"id", "version", "program", "args", "erasure_args", "platform", "grants", "env", "tools"}
EXECUTABLE = ".exe" if os.name == "nt" else ""


def toml(value):
    """value as a TOML value: JSON's strings, numbers and booleans are TOML's; tables go inline."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(key)} = {toml(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(toml, value)) + "]"
    return json.dumps(value)


def table(header, entry):
    return f"\n[[{header}]]\n" + "".join(f"{key} = {toml(value)}\n" for key, value in entry.items())


def confined(command):
    return ["sandbox-exec", "-p", SANDBOX, *command] if CONFINED else command


def frames(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()] if path.is_file() else []


def negotiated(rows):
    """The method names of each initialize the Host accepted, in order: only an initialize result carries them."""
    return [sorted(m["name"] for m in row["frame"]["result"]["method_revisions"]) for row in rows
            if row["direction"] == "from_host" and "method_revisions" in (row["frame"].get("result") or {})]


class Host:
    """One data directory of the released Host binary, every command run with env."""

    def __init__(self, binary, folder, env, log):
        self.binary, self.folder, self.env, self.log = binary, folder, env, log
        self.data = folder / "d"  # short: the operator socket's path is capped at 103 bytes on macOS
        self.base = None

    def command(self, *args):
        return confined([str(self.binary), "--plugin-base-1", "--data", str(self.data), *map(str, args)])

    def cli(self, *args, check=True):
        done = subprocess.run(self.command(*args), cwd=self.folder, env=self.env, capture_output=True, timeout=30)
        if done.returncode:
            if check:
                raise RuntimeError(f"{' '.join(map(str, args[:4]))}: {done.stderr.decode('utf-8', 'replace')[-800:]}")
            return None
        return json.loads(done.stdout) if done.stdout.strip() else None

    def init(self):
        self.cli("init", "--memory-mode", "lexical-only")
        config = self.data / "yuki.toml"
        self.base = config.read_text(encoding="utf-8").replace('"127.0.0.1:0"', json.dumps(free_address()))
        config.write_text(self.base, encoding="utf-8")

    def install(self, *rows):
        text = self.base
        for entry, tools in rows:
            text += table("plugins", entry) + "".join(table("plugins.tools", tool) for tool in tools)
        (self.data / "yuki.toml").write_text(text, encoding="utf-8")

    @contextmanager
    def running(self):
        log = self.log
        with log.open("ab") as sink:
            process = subprocess.Popen(self.command("run"), cwd=self.folder, env=self.env, stdout=sink, stderr=sink)
        try:
            def ready():
                if process.poll() is not None:
                    raise RuntimeError("the Host exited: " + log.read_text(encoding="utf-8", errors="replace")[-900:])
                return self.cli("operator", "database-info", check=False)

            wait_until(ready, 30)
            yield
        finally:
            if process.poll() is None:
                self.cli("operator", "shutdown", check=False)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def online(self, plugin):
        """plugin's row in the Host's status once it is online, else None."""
        return next((row for row in self.cli("operator", "host", "status")["plugins"]
                     if row["plugin"] == plugin and row["online"]), None)


def admit(data, pinned, folder):
    """The plugin.toml and executable of the released zip whose bytes are data, unpacked into folder once the zip
    is found to hold them as released: every member at its top level, its plugin.toml byte for byte the pinned
    one, and the program that plugin.toml names a regular file. Nothing is unpacked before all three hold, so
    nothing it holds can run."""
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        members = {info.filename: info for info in bundle.infolist()}
        if any(PurePosixPath(name).name != name or "\\" in name for name in members):
            raise ValueError("the zip holds a member outside its top level")
        if "plugin.toml" not in members or bundle.read("plugin.toml") != pinned:
            raise ValueError("the zip's plugin.toml is not the one at the extensions pin")
        manifest = tomllib.loads(pinned.decode("utf-8"))
        if set(manifest) - MANIFEST:
            raise ValueError(f"plugin.toml has keys no row carries: {sorted(set(manifest) - MANIFEST)}")
        program = manifest["program"] + EXECUTABLE
        info = members.get(program)
        mode = info.external_attr >> 16 if info else 0
        # A zip made on Windows may record no mode at all; one that records any must record a regular file.
        if info is None or info.is_dir() or (mode and not stat.S_ISREG(mode)):
            raise ValueError(f"the zip holds no regular file {program} for plugin.toml's program")
        bundle.extractall(folder)
    binary = folder / program
    binary.chmod(0o755)
    return manifest, binary


def row(manifest, binary, log, state, namespace, proxy=None, **identity):
    """The [[plugins]] row plugin.toml gives, its child started through relay.py, and its [[tools]]. Given proxy,
    relay.py starts the child only once the Host has handed it that proxy and an empty NO_PROXY."""
    relay = [str(RELAY), *(["--web-fetch-proxy", proxy] if proxy else []), str(binary), str(log), str(state), "none"]
    entry = {"id": manifest["id"], "namespace": namespace, "program": sys.executable,
             "args": relay + manifest.get("args", []), "env": manifest.get("env", []), "grants": manifest["grants"],
             **identity}
    if "erasure_args" in manifest:
        entry["erasure_args"] = relay + manifest["erasure_args"]
    return entry, manifest.get("tools", [])


class Telegram(BaseHTTPRequestHandler):
    """Telegram's Bot API for bot 101: one private update 41 from user 8 until it is acknowledged."""

    def log_message(self, *args):
        pass

    def reply(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.do_POST()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/bot101:fixture/getMe":
            return self.reply({"ok": True, "result": {"id": 101, "username": "OriginalBot", "is_bot": True}})
        if self.path == "/bot101:fixture/getUpdates":
            offset = int(body.get("offset", 0))
            self.server.offsets.append(offset)
            if offset > 41:
                time.sleep(0.08)
            update = {"update_id": 41, "message": {"message_id": 9, "date": int(time.time()), "from": {"id": 8},
                                                   "chat": {"id": 8, "type": "private"}, "text": "released bytes"}}
            return self.reply({"ok": True, "result": [] if offset > 41 else [update]})
        self.server.faults.append(self.path)
        self.send_error(404)


class Upstream(BaseHTTPRequestHandler):
    """The main model and web-fetch's HTTP proxy, faked on loopback as joint.py fakes them: the model asks once for
    web_fetch of DOCUMENT, then answers; the proxy opens a CONNECT tunnel to DOCUMENT's address only and serves
    PAGE there."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def respond(self, body, mime="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_CONNECT(self):
        self.server.proxied.append(["CONNECT", self.path])
        if self.path != PROXIED[0][1]:
            return self.send_error(403)
        self.send_response(200)
        self.end_headers()
        self.close_connection = False

    def do_GET(self):
        self.server.proxied.append(["GET", self.path, self.headers.get("Host")])
        if [self.path, self.headers.get("Host")] != PROXIED[1][1:]:
            return self.send_error(404)
        self.respond(PAGE, "text/plain; charset=utf-8")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/model":
            return self.send_error(404)
        self.server.models.append(body)
        message = {"role": "assistant", "content": "done"}
        if len(self.server.models) == 1:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "fetch-1", "type": "function",
                "function": {"name": "web_fetch", "arguments": json.dumps({"url": DOCUMENT})}}]}
        finish = "tool_calls" if "tool_calls" in message else "stop"
        self.respond({"id": "fixture", "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                      "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}})


def web_fetch(host, unpacked, output, work):
    """The released web-fetch plugin's one tool call: an inbound message the operator records starts the main
    model, which asks for web_fetch of DOCUMENT; the Host sends the plugin tool.call, the plugin reads the page
    through the loopback proxy, and the Host hands its answer back to the model. Then a cold restart has it
    online again."""
    manifest, binary = unpacked
    log = output / "transcript.jsonl"
    (work / "state").mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        server.models, server.proxied = [], []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        api = f"http://127.0.0.1:{server.server_port}"
        host.env.update(YUKI_WEB_FETCH_HTTP_PROXY=api, YUKI_WEB_FETCH_NO_PROXY="")
        try:
            host.init()
            host.base += ("\n[main]\n" + "".join(f"{key} = {toml(value)}\n" for key, value in {
                "endpoint": api + "/model", "model": "fixture", "name": "Yuki", "max_output": 12000, "root_slots": 8,
                "root_tool_calls": 8, "merge_ms": 1, "max_input_units": 1200000}.items()))
            with host.running():
                person = str(uuid.uuid4())
                host.cli("operator", "person", "create", person)
                account = host.cli("operator", "account", "open", "fixture", "fixture.gateway", "8", 1,
                                   "--person", person, "--start", 1)["account"]
                bot = host.cli("operator", "account", "open", "fixture", "fixture.gateway", "101", 1,
                               "--start", 1)["assignment"]
            host.install(row(manifest, binary, log, work / "state", "official." + manifest["id"], proxy=api))
            starts = []
            with host.running():
                starts.append(wait_until(lambda: host.online(manifest["id"]), 30))
                now = int(time.time() * 1000)
                inbound = {"source": "fixture-fetch-1", "account": account, "bot_stage": bot, "observed": now,
                           "occurred": now, "kind": "message", "reply_bot": "101",
                           "segments": [{"type": "text", "text": "read the fixed document"}]}
                recorded = host.cli("operator", "ingress", "record", json.dumps(inbound), "--accept")
                wait_until(lambda: len(server.models) >= 2, 40)
            with host.running():
                starts.append(wait_until(lambda: host.online(manifest["id"]), 30))
            (output / "upstream.json").write_text(json.dumps(
                {"model_requests": server.models, "proxied": server.proxied}, indent=1), encoding="utf-8")
            return {"starts": starts, "transcript": log, "inbound": recorded, "model_requests": server.models,
                    "proxied": server.proxied}
        finally:
            server.shutdown()


def telegram(host, unpacked, output, work):
    """The released Telegram plugin's bot 101 bound to its own account, one update taken in and acknowledged,
    then a cold restart that resumes past it without taking it in again."""
    manifest, binary = unpacked
    log = output / "transcript.jsonl"
    state = work / "state"
    state.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), Telegram) as server:
        server.offsets, server.faults = [], []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host.env.update(YUKI_TELEGRAM_API=f"http://127.0.0.1:{server.server_port}", YUKI_TELEGRAM_BOT_ID="101",
                        YUKI_TELEGRAM_TOKEN="101:fixture", YUKI_TELEGRAM_STATE=str(work / "cursor"))
        try:
            host.init()
            with host.running():
                person = str(uuid.uuid4())
                host.cli("operator", "person", "create", person)
                host.cli("operator", "account", "open", "telegram", "tg.bot101", "8", 1,
                         "--person", person, "--start", 1)
                bot = host.cli("operator", "account", "open", "telegram", "tg.bot101", "101", 1,
                               "--start", 1)["assignment"]
            host.install(row(manifest, binary, log, state, "tg.bot101", platform=manifest["platform"], bot_stage=bot))
            starts = []
            with host.running():
                starts.append(wait_until(lambda: host.online(manifest["id"]), 30))
                wait_until(lambda: 42 in server.offsets, 30)
            acknowledged = len(server.offsets)
            with host.running():
                starts.append(wait_until(lambda: host.online(manifest["id"]), 30))
                wait_until(lambda: server.offsets[acknowledged:].count(42) >= 2, 30)
            return {"starts": starts, "transcript": log, "offsets": sorted(set(server.offsets)),
                    "polls": len(server.offsets), "faults": server.faults, "resumed_at": server.offsets[acknowledged]}
        finally:
            server.shutdown()


# What a lock call that does not wait raises while another holder has the lock: flock's EWOULDBLOCK on POSIX,
# _locking's EACCES on Windows. Any other error is no reason to wait.
CONTENDED = {errno.EACCES} if os.name == "nt" else {errno.EAGAIN, errno.EWOULDBLOCK}


def unlocked(path):
    """Whether no process holds the lock on path the way the maintenance worker takes it (Rust's File::try_lock:
    flock on POSIX, LockFileEx on Windows), taken and let go at once. False only while another holder has it; any
    other failure is raised with its cause."""
    with path.open("r+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError as error:
            if error.errno in CONTENDED:
                return False
            raise
    return True


def memory_maintenance(host, unpacked, output, work):
    """The released memory-maintenance worker's one scan: a person with a private entry, a scope "own" for them
    that allows maintenance.audit only, then one scan job naming that scope and its purpose in the private job
    directory the worker requires, until it reports; then a cold restart has it online again."""
    manifest, binary = unpacked
    log = output / "transcript.jsonl"
    (work / "state").mkdir()
    jobs = work / "jobs"
    jobs.mkdir(mode=0o700)
    host.env["YUKI_MEMORY_MAINTENANCE_JOBS"] = str(jobs)
    host.init()
    with host.running():
        person = str(uuid.uuid4())
        host.cli("operator", "person", "create", person)
        account = host.cli("operator", "account", "open", "fixture", "fixture.maintenance", "200", 1,
                           "--person", person, "--start", 1)["assignment"]
        bot = host.cli("operator", "account", "open", "fixture", "fixture.maintenance", "100", 1,
                       "--start", 1)["assignment"]
        entry = host.cli("operator", "entry", "private", account, bot)["entry"]
    host.install(row(manifest, binary, log, work / "state", "official." + manifest["id"]))
    scope = {"actor": person, "entry": entry, "methods": ["maintenance.audit"], "purposes": [JOB["purpose"]]}
    # The policy table follows the plugin's [[plugins]] row, which install() wrote last.
    with (host.data / "yuki.toml").open("a", encoding="utf-8") as config:
        config.write(f"\n[plugins.maintenance.scopes.{JOB['scope']}]\n"
                     + "".join(f"{key} = {toml(value)}\n" for key, value in scope.items()))
    name, starts = "scan-1", []
    with host.running():
        starts.append(wait_until(lambda: host.online(manifest["id"]), 30))
        staged = jobs / (name + ".tmp")
        staged.write_text(json.dumps(JOB), encoding="utf-8")
        staged.rename(jobs / (name + ".job"))  # whole, as the worker requires
        wait_until(lambda: (jobs / (name + ".result")).is_file(), 30)
    report = json.loads((jobs / (name + ".result")).read_bytes())
    (output / "scan-1.result.json").write_bytes((jobs / (name + ".result")).read_bytes())
    # The released Host returns from shutdown before the worker it started exits, and a worker started while the
    # last one still holds the job directory's lock fails, not to be started again: wait for that lock.
    wait_until(lambda: unlocked(jobs / ".worker.lock"), 30)
    with host.running():
        starts.append(wait_until(lambda: host.online(manifest["id"]), 30))
    return {"starts": starts, "transcript": log, "scope": scope, "report": report}


SCENARIOS = {"telegram": telegram, "web-fetch": web_fetch, "memory-maintenance": memory_maintenance}


def run_cell(binary, unpacked, output, work, env):
    """An unpacked released plugin run on the released Host binary: what the scenario for its id saw, with every
    frame the relay recorded."""
    output.mkdir(parents=True)
    host = Host(binary, work, dict(env), output / "host.log")
    seen = SCENARIOS[unpacked[0]["id"]](host, unpacked, output, work)
    rows = frames(seen.pop("transcript"))
    return {**seen, "rows": rows}


def refusal(binary, peer, scripts, output, work, env, grants, sender):
    """The peer with no SDK on the released Host binary, once per (label, grants) in grants, each time sending
    the frames scripts[label] gives on a gateway connection bound to its own bot, sender bound to a person: every
    frame either way.
    Each label has its own data directory: the Host takes an installation's grants on its first configuration
    only, and a changed declaration waits for a fresh operator approval."""
    output.mkdir(parents=True)
    seen = {}
    for label, granted in grants:
        (work / label).mkdir(parents=True)
        host = Host(binary, work / label, dict(env), output / f"{label}-host.log")
        host.init()
        with host.running():
            person = str(uuid.uuid4())
            host.cli("operator", "person", "create", person)
            host.cli("operator", "account", "open", "fixture", "fixture.gateway", sender, 1,
                     "--person", person, "--start", 1)
            bot = host.cli("operator", "account", "open", "fixture", "fixture.gateway", "101", 1,
                           "--start", 1)["assignment"]
        script, log = output / f"{label}-script.json", output / f"{label}.jsonl"
        script.write_bytes(json.dumps(scripts[label]).encode())
        entry = {"id": "raw-peer", "namespace": "fixture.gateway", "program": sys.executable,
                 "args": [str(peer), str(script), str(log)], "grants": granted, "platform": "fixture", "bot_stage": bot}
        host.install((entry, []))
        with host.running():
            wait_until(lambda: len([r for r in frames(log) if r["direction"] == "from_host"
                                    and "method" not in r["frame"]]) > len(scripts[label]), 30)
        seen[label] = frames(log)
    return seen
