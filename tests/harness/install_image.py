"""What upstream's deployment bundle asks of the core binary, and of the image built around it."""
import hashlib
import http.client
import json
import os
import queue
import stat
import subprocess
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.harness.compact import Owner, reply
from tests.harness.service import Service
from tests.peers.chat.recorder import Recorder

KEY = "synthetic-address-key"
# SHA-256 of each script upstream 704dd0bb48d25cd2997aa7cb1deb61aa456221d8 writes (RUNTIME_FILES in
# src/yuki/deployment_setup/snowluma_runtime.py).
GATEWAY_SCRIPTS = {
    "entrypoint.sh": "5df7debfa70eb9c4bc20ae95475deeb36c21d97c7d1f40d337550e86fd0b2156",
    "healthcheck.py": "0858169b00ef30835be6aae35f15a6af09276020b1da21a49cb6f215167e6744",
    "lifecycle_watchdog.py": "a7cd6cb2bf5344564e8cf8ea00110f4f921239e2576ad33b73c78345c6b08a4b",
    "qq_supervise.py": "532fe0390464a7de6753a22a2096348babc984e1f0b9956a868f694e38193962",
}


def fetch(address, path):
    connection = http.client.HTTPConnection(address, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def version(ctx):
    """`yuki setup verify` holds /healthz to the deployment's release. This build carries no release stamp."""
    crate = tomllib.loads((ctx.root / "Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
    owner = Service(ctx, ctx.working / "install-version")
    owner.command("init", "--memory-mode", "lexical-only")
    with owner.running():
        status, health = fetch(owner.address, "/healthz")
        ctx.equal("the health report names this build's own version beside its state",
                  (status, health["status"], health["database"], health["version"]), (200, "ok", "ok", crate))
        status, meta = fetch(owner.address, "/client/v1/meta")
        ctx.equal("a client and the health report are told one version", (status, meta["server_version"]),
                  (200, crate))


class Redirector:
    """Answers every request with a 307 to target, and keeps the credential each one brought."""

    def __init__(self, target):
        self.credentials = credentials = queue.Queue()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                credentials.put(self.headers.get("Authorization"))
                self.send_response(307)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/chat/completions"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def configured(ctx):
    """Which model addresses the configuration takes. Nothing is contacted: `doctor` only reads the file."""
    owner = Service(ctx, ctx.working / "install-addresses")
    owner.data.mkdir()
    settings = owner.data / "yuki.toml"

    def main(address, extra="allow_remote=true\n"):
        return (f'[memory]\nmode="lexical-only"\n[main]\nendpoint="{address}/chat/completions{{}}"\nmodel="m"\n'
                f'name="Yuki"\nmerge_ms=2\nroot_slots=8\nmax_input_units=4000\nmax_output=128\n{extra}')

    def embedding(address):
        return (f'[memory]\nmode="hybrid"\n[memory.embedding]\nprovider="openai_compatible"\nmodel="m"\n'
                f'dimensions=2\nbase_url="{address}{{}}"\n')

    def read(body, accepted, name):
        settings.write_text('format_version=1\nlisten="127.0.0.1:0"\n' + body, encoding="utf-8")
        return owner.command("doctor", accepted=accepted, name=name)

    for purpose, section in (("chat", main), ("embedding", embedding)):
        for address in ("http://host.docker.internal:12345/v1", "http://192.168.1.20:11434/v1",
                        "http://localhost:1234/v1", "https://api.example/v1"):
            read(section(address).format(""), True, f"the {purpose} model address {address} is accepted")
        for label, address, tail in (("a credential", "http://user:private-word@host.docker.internal/v1", ""),
                                     ("a query", "http://host.docker.internal/v1", "?key=private-word"),
                                     ("a fragment", "http://host.docker.internal/v1", "#private-word"),
                                     ("another scheme", "ftp://host.docker.internal/v1", "")):
            refusal = read(section(address).format(tail), False, f"a {purpose} model address with {label} is refused")
            ctx.check(f"the refusal of a {purpose} address with {label} does not repeat it",
                      bool(refusal) and "private-word" not in refusal)
    for address in ("http://host.docker.internal:12345/v1", "https://api.example/v1"):
        read(main(address, "").format(""), False,
             f"without allow_remote the chat model address {address} is refused")


def addresses(ctx):
    """A model behind a host name is called over plain http, and a redirect takes the key nowhere."""
    configured(ctx)
    environment = {**os.environ, "ADDRESS_FIXTURE_KEY": KEY}
    fields = 'allow_remote=true\nkey_env="ADDRESS_FIXTURE_KEY"\n'
    owner = Owner(ctx, "install-host-name")
    with Recorder() as model:
        owner.config(model, fields)
        settings = owner.svc.data / "yuki.toml"
        named = f'\nendpoint="http://localhost:{model.server.server_port}{model.path}"'
        text = settings.read_text(encoding="utf-8")
        ctx.check("the fixture's endpoint is written once", text.count(f'\nendpoint="{model.url}"') == 1)
        settings.write_text(text.replace(f'\nendpoint="{model.url}"', named), encoding="utf-8")
        with owner.svc.running(environment=environment):
            event = owner.human("a model behind a host name")
            body, answer = owner.wire(model)
            ctx.check("a model behind a host name receives the turn over plain http",
                      "a model behind a host name" in json.dumps(body["messages"], ensure_ascii=False))
            reply(answer, "ok")
            owner.finished(event)
    owner = Owner(ctx, "install-redirect")
    with Recorder() as elsewhere, Redirector(elsewhere.url) as model:
        owner.config(model, fields, binding=False)
        with owner.svc.running(environment=environment):
            owner.human("a model that redirects")
            ctx.equal("the configured model address receives its key", model.credentials.get(timeout=12),
                      "Bearer " + KEY)
            owner.until(lambda: owner.rows("SELECT 1 FROM model_attempts WHERE state!='dispatched'"))
            ctx.check("a redirect is not followed, so the key and the request reach no other address",
                      elsewhere.wires.empty() and not elsewhere.header_shapes)


def gateway_scripts(ctx):
    """render-snowluma-runtime writes upstream's four scripts, and writes them whole again over what is there."""
    binary = Service(ctx, ctx.working / "install-scripts-data").checked_argv()[0]
    directory = ctx.working / "install-scripts" / "volume"

    def render(output, umask):
        shell = {"umask": umask} if os.name == "posix" else {}
        return subprocess.run([binary, "render-snowluma-runtime", "--output", str(output)], capture_output=True,
                              text=True, timeout=20, **shell)

    def written():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir()}

    done = render(directory, 0o077)
    ctx.equal("the gateway scripts are written without a data directory", (done.returncode, done.stderr), (0, ""))
    ctx.equal("the gateway scripts are upstream's, byte for byte, and nothing else is left", written(), GATEWAY_SCRIPTS)
    if os.name == "posix":
        ctx.equal("the directory and its scripts are 0755 under a private umask",
                  {stat.S_IMODE(p.stat().st_mode) for p in (directory, *directory.iterdir())}, {0o755})
    (directory / "entrypoint.sh").write_bytes(b"an older release")
    if os.name == "posix":
        (directory / "entrypoint.sh").chmod(0o600)
    ctx.equal("a second run succeeds", render(directory, 0o022).returncode, 0)
    ctx.equal("a second run replaces an older script", written(), GATEWAY_SCRIPTS)
    if os.name == "posix":
        ctx.equal("a replaced script is 0755 again", stat.S_IMODE((directory / "entrypoint.sh").stat().st_mode), 0o755)
    blocked = ctx.working / "install-scripts" / "file"
    blocked.write_bytes(b"kept")
    ctx.equal("an output that is a file is refused and kept", (render(blocked, 0o022).returncode, blocked.read_bytes()),
              (1, b"kept"))


def scenes(ctx):
    version(ctx)
    addresses(ctx)
    gateway_scripts(ctx)
