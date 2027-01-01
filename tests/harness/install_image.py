"""What upstream's deployment bundle asks of the core binary, and of the image built around it."""
import hashlib
import http.client
import json
import os
import queue
import re
import socket
import stat
import subprocess
import sys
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


INSTALLED = """schema_version = 3
[profiles.primary_agent]
provider = "openai_compatible"
protocol = "chat_completions"
base_url_env = "LLM_BASE_URL"
api_key_env = "LLM_API_KEY"
model_env = "LLM_MODEL"
timeout_seconds = 600.0
max_retries = 2
default_temperature = 0.7
default_max_output_tokens = 32768
capabilities = ["tools"]
[routes]
chat_agent = "primary_agent"
memory_extraction = "primary_agent"
memory_self_reflection = "primary_agent"
memory_dream = "primary_agent"
plugin_agent_session = "primary_agent"
utility_structured = "primary_agent"
"""
PROFILE = ('profile_task = "{}"\nendpoint = "http://127.0.0.1:9/v1/chat/completions"\nmodel = "model-profiles"\n'
           'name = "Yuki"\nmerge_ms = 450\nroot_slots = 64\nmax_input_units = 4000000\nmax_output = 32768\n'
           'allow_remote = true\n')
INSTALLED_HOST = ('format_version = 1\nlisten = "0.0.0.0:8080"\nmodel_profiles_file = "../model_profiles.toml"\n'
                  'operator_registry_file = "../operators.toml"\n[memory]\nmode = "lexical-only"\n[main]\n'
                  + PROFILE.format("chat_agent") + '[extraction]\nmode = "function_tool"\n[extraction.profile]\n'
                  + PROFILE.format("memory_extraction"))


def checked_install(ctx):
    """check-install reads all a start would and says which file and field contradict the installer's answers."""
    root = ctx.working / "install-check"
    data = root / "data"
    data.mkdir(parents=True)
    binary = Service(ctx, data).checked_argv()[0]
    settings, models = data / "yuki.toml", root / "model_profiles.toml"
    operators, secrets = root / "operators.toml", root / "model_profiles.secrets.json"
    environment = {**os.environ, "MODEL_PROFILES_FILE": str(models), "CONTROL_OPERATORS_FILE": str(operators),
                   "LLM_BASE_URL": "https://api.example/v1", "LLM_API_KEY": "synthetic-new-key", "LLM_MODEL": "main"}
    answers = {"protocol": "chat_completions", "provider": "openai_compatible", "base_url": "https://api.example/v1",
               "api_key": "synthetic-new-key", "model": "main"}

    def fresh():
        settings.write_text(INSTALLED_HOST, encoding="utf-8")
        models.write_text(INSTALLED, encoding="utf-8")
        operators.write_text("", encoding="utf-8")
        secrets.unlink(missing_ok=True)

    def report(**changed):
        done = subprocess.run([binary, "--data", str(data), "check-install"], input=json.dumps({**answers, **changed}),
                              env=environment, capture_output=True, text=True, timeout=20)
        ctx.equal("check-install reports and repeats no key", (done.returncode, "synthetic-" in done.stdout + done.stderr),
                  (0, False))
        found = json.loads(done.stdout)
        return found["ok"] or (found["file"], found["field"])

    def saved(key):
        secrets.write_text(json.dumps({"version": 1, "keys": {"LLM_API_KEY": key}}), encoding="utf-8")
        secrets.chmod(0o600)

    fresh()
    ctx.equal("a complete installation that agrees with the answers is accepted", report(), True)
    saved("synthetic-new-key")
    ctx.equal("a saved key equal to the answer is accepted", report(), True)
    saved("synthetic-old-key")
    ctx.equal("a saved key that would win over the answer is found", report(), ("secrets", "api_key"))
    secrets.write_text("{")
    ctx.equal("an unreadable secrets file is named", report(), ("secrets", "content"))
    for label, target, old, new, expected in (
            ("a model file without one of the six routes", models, 'memory_dream = "primary_agent"\n', "",
             ("models", "content")),
            ("another protocol", models, "chat_completions", "gemini", ("models", "protocol")),
            ("another provider", models, "openai_compatible", "deepseek", ("models", "provider")),
            ("another model", models, 'model_env = "LLM_MODEL"', 'model = "other"', ("models", "model")),
            ("another address", models, 'base_url_env = "LLM_BASE_URL"', 'base_url = "https://old.example/v1"',
             ("models", "base_url")),
            ("another key", models, 'api_key_env = "LLM_API_KEY"', 'api_key_env = ""', ("models", "api_key")),
            ("settings that name another model file", settings, "../model_profiles.toml", "../operators.toml",
             ("settings", "model_profiles_file")),
            ("settings without memory extraction", settings, "[extraction]", "[ignored]", ("settings", "content")),
            ("settings that are no TOML", settings, "[main]", "[main", ("settings", "content"))):
        fresh()
        text = target.read_text(encoding="utf-8")
        ctx.check(f"the fixture has what {label} changes", old in text)
        target.write_text(text.replace(old, new), encoding="utf-8")
        ctx.equal(f"{label}: the file and the field are named", report(), expected)
    fresh()
    operators.write_text("[[operators]]\nprincipal_id = 1\n")
    ctx.equal("an operator file a start would refuse is named", report(), ("operators", "content"))
    fresh()
    settings.write_text("private-word = [", encoding="utf-8")
    refusal = Service(ctx, data).command("doctor", accepted=False, name="unreadable settings are refused")
    ctx.check("the refusal of unreadable settings does not quote them", "private-word" not in refusal)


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


def character(ctx):
    """The installer's character name counts before the first start only."""
    def named(owner, *name):
        return owner.command("migrate", *(("--character-name", *name) if name else ()))

    def shown(owner):
        with owner.running():
            return fetch(owner.address, "/client/v1/meta")[1]["character"]["display_name"]

    owner = Service(ctx, ctx.working / "install-character")
    owner.command("init", "--memory-mode", "lexical-only")
    first = named(owner, "Mio")["character"]
    ctx.equal("a new deployment's character takes the installer's name", (first["display_name"], first["revision"]),
              ("Mio", 1))
    ctx.equal("a second migration keeps the character and its name", named(owner, "Rin")["character"], first)
    ctx.equal("the first start shows the installer's name", shown(owner), "Mio")
    ctx.equal("a later migration names nothing", "character" in named(owner), False)
    ctx.equal("a restart keeps the name", shown(owner), "Mio")
    ctx.check("a blank name is refused", bool(owner.command("migrate", "--character-name", " ", accepted=False,
                                                            name="a blank character name is refused by migrate")))
    started = Service(ctx, ctx.working / "install-character-started")
    started.command("init", "--memory-mode", "lexical-only")
    ctx.equal("a deployment started without a name is called Yuki", shown(started), "Yuki")
    ctx.equal("a character that has started keeps its own name", named(started, "Rin")["character"]["display_name"],
              "Yuki")


# Each stand-in adds its command line to $TRACE. chown needs root, so it only records, and fails below $READONLY as on
# a read-only mount. setpriv runs its command, but answers a `test` itself: with the modes that are there and the
# owners that $OWNERS (lines of uid, gid and path) and the recorded chowns say. All else is root's.
# yuki-core runs the real binary, except that `run` records what the Host would inherit.
STAND_INS = {
    "chown": 'for last; do :; done\n[ -z "${READONLY-}" ] || case "$last/" in "$READONLY"/*) echo "Read-only" >&2; exit 1 ;; esac\n'
             'printf "chown %s\\n" "$*" >> "$TRACE"',
    "setpriv": 'case " $* " in *" --clear-groups test "*) exec "$REAL_PYTHON" "$REACH" "$@" ;; esac\n'
               'printf "setpriv %s\\n" "$*" >> "$TRACE"\nwhile [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"',
    "python": 'printf "python\\n" >> "$TRACE"\nexec "$REAL_PYTHON" "$@"',
    "yuki-core": """printf "yuki-core %s\\n" "$*" >> "$TRACE"
for last; do :; done
if [ "$last" = run ]; then
    printf "%s\\n" "${HTTP_PROXY-unset}|${NO_PROXY-unset}|${PRIVATE_WORD-unset}|${SNOWLUMA_CONFIG_OUTPUT-unset}" > "$INHERITED"
    printf "%s" "${YUKI_COMMAND_SECRETS_BESIDE-unset}|${MODEL_PROFILES_FILE-unset}" > "$INHERITED.models"
    exit 0
fi
exec "$REAL_CORE" "$@\"""",
}
REACH = """import os, re, sys
uid, gid = (int(word.partition("=")[2]) for word in sys.argv[1:3])
way, path = sys.argv[-2:]
app, path = os.path.realpath(os.environ["APP"]), os.path.realpath(path)
rules = []
if os.environ.get("OWNERS"):
    rules = [(*line.split(" ", 2), False) for line in open(os.environ["OWNERS"]).read().splitlines()]
for line in open(os.environ["TRACE"]):
    if found := re.fullmatch(r"chown (-R )?([0-9]*)(?::([0-9]*))? (/.*)", line.rstrip()):
        for name in found[4].split():
            rules.append((found[2] or None, found[3] or None, name, bool(found[1])))
def allowed(item, bit):
    owner = [0, 0]
    for user, group, name, below in rules:
        name = os.path.realpath(name)
        if item == name or below and item.startswith(name + "/"):
            owner = [int(new) if new else old for new, old in zip((user, group), owner)]
    shift = 6 if uid == owner[0] else 3 if gid == owner[1] else 0
    return os.stat(item).st_mode >> shift & bit
steps, item = [], path
while item not in (app, "/"):
    item = os.path.dirname(item)
    steps.append(item)
if item == "/":
    # A place outside: only what holds it is looked at.
    steps = steps[:1]
ok = os.path.exists(path) and all(allowed(step, 1) for step in steps if step != app)
sys.exit(not (ok and allowed(path, {"-r": 4, "-w": 2, "-x": 1}[way])))
"""
# The extension repository owns the rule itself. This one takes the fixture's two names, one of them awkward to quote.
PROXY_MODULE = """import os
def load_http_environment():
    for line in open(".env", encoding="utf-8"):
        name, _, value = line.rstrip().partition("=")
        if name in ("HTTP_PROXY", "NO_PROXY") and name not in os.environ:
            os.environ[name] = value
"""


class Container:
    """deploy/start.sh in a root of its own, where stand-ins answer for the commands it calls."""

    def __init__(self, ctx, name):
        self.ctx, self.root = ctx, ctx.working / name
        self.app, self.scripts = self.root / "app", self.root / "gateway-scripts"
        self.trace, self.inherited = self.root / "trace", self.root / "inherited"
        commands, modules, bundled = self.root / "bin", self.root / "modules" / "yuki", self.root / "bundled"
        for directory in (self.app, commands, modules, bundled):
            directory.mkdir(parents=True)
        for command, body in STAND_INS.items():
            (commands / command).write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            (commands / command).chmod(0o755)
        (self.root / "reach.py").write_text(REACH, encoding="utf-8")
        (modules / "__init__.py").write_text("")
        (modules / "http_environment.py").write_text(PROXY_MODULE, encoding="utf-8")
        (bundled / "SOUL.md").write_text("Bundled persona.\n", encoding="utf-8")
        script = (ctx.root / "deploy/start.sh").read_text(encoding="utf-8")
        for variable, value in (("app", self.app), ("bundled", bundled), ("gateway_scripts", self.scripts)):
            script, found = re.subn(rf"(?m)^{variable}=/\S+$", lambda _: f"{variable}='{value}'", script)
            ctx.equal(f"the start script names {variable} once", found, 1)
        self.script = self.root / "start.sh"
        self.script.write_text(script, encoding="utf-8")
        self.binary = Service(ctx, self.app / "data").checked_argv()[0]
        kept = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY") and not k.startswith(
            ("SNOWLUMA_", "ONEBOT_", "COMPOSE_", "YUKI_", "MODEL_", "CONTROL_", "DEFAULT_"))}
        self.environment = {**kept, "PATH": f"{commands}{os.pathsep}{kept['PATH']}", "TRACE": str(self.trace),
                            "INHERITED": str(self.inherited), "REAL_PYTHON": sys.executable,
                            "REACH": str(self.root / "reach.py"), "APP": str(self.app),
                            "REAL_CORE": self.binary, "PYTHONPATH": str(modules.parent)}

    def start(self, **settings):
        """The exit code, the commands called with this root written as ROOT, and standard error. What the start
        gives away inside data/ is kept in `given`, and its call reads as if it had named data/*."""
        self.trace.write_text("")
        self.inherited.write_text("")
        done = subprocess.run(["sh", str(self.script)], env={**self.environment, **settings}, capture_output=True,
                              text=True, timeout=60)
        self.output = done.stdout
        calls = self.trace.read_text(encoding="utf-8").replace(str(self.root), "ROOT").splitlines()
        self.given, inside = [], re.compile(r"(chown -R \S+)((?: ROOT/app/data/\S+)+)")
        for index, line in enumerate(calls):
            if found := inside.fullmatch(line):
                self.given = [name.removeprefix("ROOT/app/data/") for name in found.group(2).split()]
                calls[index] = found.group(1) + " ROOT/app/data/*"
        return done.returncode, calls, done.stderr

    def files(self):
        return {p.relative_to(self.app).as_posix(): p.read_bytes() for p in sorted(self.app.rglob("*"))
                if p.is_file() and not p.name.startswith(("core.sqlite", ".owner"))}


def host(uid, gid, *command):
    """The two records of one command run as the Host's account."""
    line = " ".join(("yuki-core --data ROOT/app/data", *command))
    return [f"setpriv --reuid={uid} --regid={gid} --clear-groups {line}", line]


def start_script(ctx):
    plain = Container(ctx, "start-plain")
    owned = ["chown -R 10001:10001 ROOT/app/character", "chown 10001 ROOT/app/webui-config",
             "chown 10001:10001 ROOT/app/workspace ROOT/app/social-transfer", "chown 10001:10001 ROOT/app/data",
             "chown -R 10001:10001 ROOT/app/data/*"]
    expected = [*owned, *host(10001, 10001, "migrate"), *host(10001, 10001, "run")]
    code, calls, errors = plain.start()
    ctx.equal("an empty deployment gets its owners, its database, then its Host", (code, calls, errors),
              (0, expected, ""))
    settings = tomllib.loads((plain.app / "data/yuki.toml").read_text(encoding="utf-8"))
    ctx.equal("the Host of an empty deployment listens where Compose looks for it", settings,
              {"format_version": 1, "listen": "0.0.0.0:8080", "memory": {"mode": "lexical-only"}})
    ctx.equal("an empty deployment takes the image's persona", (plain.app / "data/SOUL.md").read_text(),
              "Bundled persona.\n")
    ctx.equal("the shared directories keep upstream's modes",
              [stat.S_IMODE((plain.app / name).stat().st_mode) for name in ("character", "social-transfer")],
              [0o750, 0o755])
    (plain.app / "data/SOUL.md").write_text("Edited persona.\n")
    before = plain.files()
    ctx.equal("a second start makes the same calls", plain.start(), (0, expected, ""))
    ctx.equal("a second start changes no file", plain.files(), before)

    full = Container(ctx, "start-full")
    full.scripts.mkdir()
    for name in ("character", "webui-config"):
        (full.app / name).mkdir()
    (full.app / "character/SOUL.md").write_text("Installed persona.\n")
    (full.app / "webui-config/model_profiles.toml").write_text("schema_version = 3\n")
    (full.app / ".env").write_text("HTTP_PROXY=http://proxy.test:1/?a='b c'\nNO_PROXY=from-file\nPRIVATE_WORD=x\n")
    output = full.app / "snowluma-data/config/onebot.json"
    given = {"YUKI_RUNTIME_UID": "1234", "YUKI_RUNTIME_GID": "2345", "YUKI_CHARACTER_NAME": "Mio Two",
             "COMPOSE_PROFILES": "calendar,snowluma", "SNOWLUMA_CONFIG_OUTPUT": str(output), "SNOWLUMA_UID": "3456",
             "ONEBOT_ACCESS_TOKEN": "synthetic-start-token", "NO_PROXY": "",
             "MODEL_PROFILES_FILE": str(full.app / "webui-config/model_profiles.toml"),
             "CONTROL_OPERATORS_FILE": "config/control-operators.toml", "DEFAULT_TIMEZONE": "Asia/Tokyo"}
    code, calls, errors = full.start(**given)
    ctx.equal("a configured deployment starts", (code, errors), (0, ""))
    ctx.equal("proxies come first, the gateway's files are rendered as root, the character is named, the Host is last",
              calls, ["python", "yuki-core --data ROOT/app/data upgrade --deployment-root ROOT/app", "python",
                      *(call.replace("10001:10001", "1234:2345").replace("10001", "1234") for call in owned),
                      "yuki-core render-snowluma-runtime --output ROOT/gateway-scripts",
                      "yuki-core render-snowluma-config --output ROOT/app/snowluma-data/config/onebot.json",
                      "chown -R 3456:1000 ROOT/app/snowluma-data/config",
                      *host(1234, 2345, "migrate", "--character-name=Mio Two"), *host(1234, 2345, "run")])
    ctx.equal("the Host inherits the file's proxy, keeps an explicit empty value, and gets neither the file's other "
              "settings nor the gateway's file", full.inherited.read_text(),
              "http://proxy.test:1/?a='b c'||unset|unset\n")
    ctx.equal("the gateway's scripts are in the shared volume", sorted(p.name for p in full.scripts.iterdir()),
              sorted(GATEWAY_SCRIPTS))
    client, = json.loads(output.read_text())["networks"]["wsClients"]
    ctx.equal("the gateway's settings hold the token and are private",
              (client["accessToken"], stat.S_IMODE(output.stat().st_mode)), ("synthetic-start-token", 0o600))
    settings = tomllib.loads((full.app / "data/yuki.toml").read_text(encoding="utf-8"))
    ctx.equal("the Host is pointed at the deployment's model and operator files",
              (settings["model_profiles_file"], settings["operator_registry_file"], settings["main"]["profile_task"],
               settings["extraction"]["profile"]["profile_task"], settings["main"]["timezone"]),
              (given["MODEL_PROFILES_FILE"], "../config/control-operators.toml", "chat_agent", "memory_extraction",
               "Asia/Tokyo"))
    ctx.equal("an installed persona is used", (full.app / "data/SOUL.md").read_text(), "Installed persona.\n")
    data = str(full.app / "data")
    ctx.equal("the real Host reads those settings", Service(ctx, full.app / "data").command(
        "doctor", name="doctor reads the settings the start script wrote")["configured"], True)
    named = subprocess.run([full.binary, "--data", data, "migrate", "--character-name", "Other"], capture_output=True,
                           text=True, timeout=20)
    ctx.equal("the character has the installer's name before its first start",
              json.loads(named.stdout)["character"]["display_name"], "Mio Two")

    quiet = {**given, "NO_PROXY": "", "COMPOSE_PROFILES": "calendar,snowluma2"}
    for label, changes in (("a profile that only begins with snowluma", quiet),
                           ("the snowluma profile without an output", {**given, "SNOWLUMA_CONFIG_OUTPUT": ""})):
        code, calls, _ = full.start(**changes)
        ctx.equal(f"{label} renders no gateway settings",
                  (code, any("render-snowluma-config" in call for call in calls)), (0, False))
    for field, message in (("SNOWLUMA_UID", "Invalid SnowLuma UID"), ("SNOWLUMA_GID", "Invalid SnowLuma GID")):
        kept = output.read_bytes()
        code, calls, errors = full.start(**{**given, field: "12a"})
        ctx.equal(f"{field} that is no number stops the start before the gateway's settings and the Host",
                  (code, errors.strip(), output.read_bytes() == kept,
                   any("render-snowluma-config" in call or call.startswith("setpriv") for call in calls)),
                  (1, message, True, False))

    reaches(ctx)

    python = Container(ctx, "start-python-deployment")
    (python.app / "data").mkdir()
    (python.app / "data/yuki.db").write_bytes(b"an upstream database")
    code, calls, errors = python.start()
    ctx.equal("a Python deployment's data is refused before anything is called or written",
              (code, calls, python.files(), "has not been taken over" in errors),
              (1, ["yuki-core --data ROOT/app/data upgrade --deployment-root ROOT/app"],
               # The lock a Python Bot would need, which it makes itself when it starts.
               {"data/yuki.db": b"an upstream database", "data/yuki.db.application.lock": b""}, True))


def reaches(ctx):
    """The start gives the Host what it cannot reach, and nothing else. The account that ran Yuki before, here 501:20,
    keeps its files and its way to them."""
    def deployment(name, files, folders=()):
        made = Container(ctx, name)
        for file, mode in files.items():
            path = made.app / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(INSTALLED if file.endswith("model_profiles.toml") else "{}" if file.endswith(".json") else "")
            path.chmod(mode)
        for folder, mode in dict(folders).items():
            (made.app / folder).chmod(mode)
        owners = made.root / "owners"
        owners.write_text("".join(f"501 20 {made.app / name}\n" for name in [*files, *dict(folders)]))
        made.environment["OWNERS"] = str(owners)
        return made

    def able(made, uid, way, path):
        words = [sys.executable, str(made.root / "reach.py"), f"--reuid={uid}", f"--regid={20 if uid == 501 else uid}",
                 "--clear-groups", "test", way, str(made.app / path)]
        return subprocess.run(words, env=made.environment, timeout=20).returncode == 0

    def changed(calls, *folders):
        return [call for call in calls if call.startswith("chown") and any(f"app/{folder}" in call for folder in folders)]

    hosts = [f"webui-config/{name}" for name in
             ("platforms.toml", "platforms.secrets.json", "command.secrets.json", ".command.secrets.lock")]
    mine = [f"webui-config/{name}" for name in ("model_profiles.toml", "model_profiles.secrets.json", "notes.txt")]
    operators = "private/models/operators.toml"
    upgraded = deployment("start-upgraded", {**dict.fromkeys([*hosts, *mine, operators], 0o600),
                                             "webui-config/yuki-core/model_profiles.toml": 0o600},
                          {"webui-config": 0o700, "private": 0o700})
    before = upgraded.files()
    code, calls, errors = upgraded.start(CONTROL_OPERATORS_FILE=operators)
    ctx.equal("after an upgrade the Host gets the directory it writes in and its own files there, and no other's",
              (code, errors, changed(calls, "webui-config")),
              (0, "", ["chown 10001 ROOT/app/webui-config", *(f"chown 10001 ROOT/app/{name}" for name in hosts),
                       "chown -R 10001:10001 ROOT/app/webui-config/yuki-core"]))
    ctx.equal("it may pass through to a file it only reads, whose owner stays",
              (changed(calls, "private"), stat.S_IMODE((upgraded.app / "private").stat().st_mode),
               stat.S_IMODE((upgraded.app / operators).stat().st_mode)),
              (["chown :10001 ROOT/app/private", f"chown :10001 ROOT/app/{operators}"], 0o710, 0o640))
    ctx.equal("no file the start found is changed", {name: upgraded.files().get(name) for name in before}, before)
    ctx.equal("the Host reads its files, and the account before it still reads its own",
              ([able(upgraded, 10001, "-r", name) for name in [*hosts, operators]],
               [able(upgraded, 501, "-r", name) for name in [*mine, operators]],
               [able(upgraded, 10001, "-r", name) for name in mine]), ([True] * 5, [True] * 4, [False] * 3))
    # Only the folder's owner is asked of the file system, where no chown happened.
    ctx.equal("a second start finds that the Host reaches all of it",
              changed(upgraded.start(CONTROL_OPERATORS_FILE=operators, OWNERS=owned_after(upgraded))[1], "webui-config", "private"),
              ["chown 10001 ROOT/app/webui-config", "chown -R 10001:10001 ROOT/app/webui-config/yuki-core"])

    apart = deployment("start-apart", dict.fromkeys(["models/model_profiles.toml", "models/model_profiles.secrets.json",
                                                     "models/platforms.secrets.json", "shared/platforms.toml",
                                                     "shared/model_profiles.secrets.json"], 0o600),
                       {"models": 0o700, "shared": 0o700})
    calls = apart.start(MODEL_PROFILES_FILE="models/model_profiles.toml", PLATFORMS_FILE="shared/platforms.toml")[1]
    ctx.equal("in a folder a setting names, only the files of that setting become the Host's", changed(calls, "models", "shared"),
              [f"chown 10001 ROOT/app/{name}" for name in ("models", "models/model_profiles.toml",
               "models/model_profiles.secrets.json", "shared", "shared/platforms.toml")])

    linked = deployment("start-linked", {"plain/x": 0o600})
    outside_it = linked.root / "elsewhere"
    outside_it.mkdir()
    for name in ("platforms.toml", "operators.toml", "command.secrets.json"):
        (outside_it / name).write_text("")
        (outside_it / name).chmod(0o600)
    outside_it.chmod(0o700)
    (linked.app / "webui-config").mkdir()
    (linked.app / "webui-config/command.secrets.json").symlink_to(outside_it / "command.secrets.json")
    (linked.app / "far").symlink_to(outside_it)
    code, calls, errors = linked.start(PLATFORMS_FILE="far/platforms.toml", CONTROL_OPERATORS_FILE="far/operators.toml")
    ctx.equal("nothing behind a link that leaves the deployment is changed",
              (code, [call for call in calls if "elsewhere" in call or "far" in call or "command.secrets" in call],
               [stat.S_IMODE(path.stat().st_mode) for path in (outside_it, *sorted(outside_it.iterdir()))]),
              (0, [], [0o700, 0o600, 0o600, 0o600]))
    ctx.equal("and the log names each place that was left alone",
              [f"{linked.app}/{name} is outside the deployment, at {outside_it.resolve()}{rest}. Its owner and mode are left alone."
               in errors for name, rest in (("far", ""), ("webui-config/command.secrets.json", "/command.secrets.json"))]
              + [f"far/operators.toml is outside the deployment, at {outside_it.resolve()}/operators.toml." in errors],
              [True] * 3)

    for name, group, mode, told in (("start-readable", 10001, 0o640, False), ("start-unreadable", 20, 0o640, True)):
        fixed = deployment(name, {"config/operators.toml": mode}, {"config": 0o750})
        (fixed.root / "owners").write_text(f"0 {group} {fixed.app}/config\n0 {group} {fixed.app}/config/operators.toml\n")
        code, calls, errors = fixed.start(CONTROL_OPERATORS_FILE="config/operators.toml", READONLY=str(fixed.app / "config"))
        ctx.equal(f"{name}: a read-only mount does not end the start, and only a file the Host cannot read is named",
                  (code, calls[-1], changed(calls, "config"), errors),
                  (0, "yuki-core --data ROOT/app/data run", [],
                   "The Host cannot read config/operators.toml. Make it readable for UID 10001 or GID 10001 on the machine"
                   " that holds it, then start again.\n" if told else ""))
    beside = deployment("start-operators-beside", {"webui-config/operators.toml": 0o600,
                                                   "webui-config/yuki-core/model_profiles.toml": 0o600},
                        {"webui-config": 0o700})
    calls = beside.start(CONTROL_OPERATORS_FILE="webui-config/operators.toml")[1]
    ctx.equal("a file a setting names is looked at also where its folder was handled",
              (changed(calls, "webui-config/operators"), able(beside, 10001, "-r", "webui-config/operators.toml"),
               able(beside, 501, "-r", "webui-config/operators.toml")),
              (["chown :10001 ROOT/app/webui-config/operators.toml"], True, True))

    named = deployment("start-named-in-settings", {"mine/command.secrets.json": 0o600, "data/yuki.toml": 0o600})
    (named.app / "data/yuki.toml").write_text('format_version = 1\nmodel_profiles_file = "../mine/models.toml"\n')
    ctx.equal("command credentials beside the model file yuki.toml names become the Host's",
              changed(named.start()[1], "mine"),
              ["chown 10001 ROOT/app/mine", "chown 10001 ROOT/app/mine/command.secrets.json"])

    taken = deployment("start-custom-models", {"mine/models.toml": 0o600, "mine/command.secrets.json": 0o600,
                                               "webui-config/yuki-core/model_profiles.toml": 0o600}, {"mine": 0o700})
    code, calls, errors = taken.start(MODEL_PROFILES_FILE="mine/models.toml")
    ctx.equal("after an upgrade from a custom model folder the Host is told where the command credentials stayed",
              (code, errors, taken.inherited.with_name("inherited.models").read_text()),
              (0, "", f"mine/models.toml|{taken.app}/webui-config/yuki-core/model_profiles.toml"))
    ctx.equal("and can write them there, and no other file of that folder", changed(calls, "mine"),
              ["chown 10001 ROOT/app/mine", "chown 10001 ROOT/app/mine/command.secrets.json"])

    for status, stops in (("complete", False), ("data_directory_busy", True), ("waiting_for_the_python_bot_to_stop", True)):
        asked = deployment(f"start-{status}", {"webui-config/model_profiles.toml": 0o644})
        answer = {"character_name": "data_directory_busy", "left_out": ["waiting_for_the_python_bot_to_stop"],
                  "nested": {"status": "data_directory_busy"}, "status": status,
                  "live": {"tables": {"persons": {"rows": 3, "taken_over": {"kept": 2, "left": 1}, "first": {"left": ["id-7"]}},
                                      "chat_events": {"rows": 5, "taken_over": {"kept": 5}},
                                      "alarms": {"rows": 1, "disposition": "history", "reason": "none"}}}}
        core = asked.root / "answering-core"
        core.write_text(f"""#!/bin/sh\ncase " $* " in *" upgrade "*) echo '{json.dumps(answer)}'; exit 0 ;; esac\n"""
                        f"""exec "{asked.binary}" "$@"\n""")
        core.chmod(0o755)
        code, calls, errors = asked.start(REAL_CORE=str(core))
        ctx.equal(f"only the status of the upgrade's own answer decides: {status}",
                  (code, calls[-1] == "yuki-core --data ROOT/app/data run", "then start this one" in errors),
                  (int(stops), not stops, stops))
        ctx.equal(f"the log has the status and the counts of the answer, and none of its names: {status}",
                  json.loads(asked.output.splitlines()[0]),
                  {"status": status, "left_out": 1, "tables": 3, "rows": 9, "taken_over": {"kept": 7, "left": 1}})

    kept = deployment("start-read-only-persona", {"character/SOUL.md": 0o600}, {"character": 0o755})
    code, calls, errors = kept.start(SOUL_FILE="character/SOUL.md", READONLY=str(kept.app / "character"))
    ctx.equal("a persona on a read-only mount that the Host cannot read is named, and the start goes on",
              (code, calls[-1], "The Host cannot read character/SOUL.md." in errors),
              (0, "yuki-core --data ROOT/app/data run", True))


def owned_after(made):
    """The owners a start left, for the next one."""
    owners, after = made.root / "owners", made.root / "owners-after"
    lines = owners.read_text().splitlines()
    for line in made.trace.read_text().splitlines():
        if found := re.fullmatch(r"chown (\d*)(?::(\d*))? (/\S+)", line):
            old = next((known.split(" ", 2) for known in reversed(lines) if known.endswith(" " + found[3])), ["0", "0"])
            lines.append(f"{found[1] or old[0]} {found[2] or old[1]} {found[3]}")
    after.write_text("\n".join(lines) + "\n")
    return str(after)


def outside(ctx):
    """What yuki-setup asks of this binary, because it has no TLS and no model client of its own."""
    binary = Service(ctx, ctx.working / "install-outside").checked_argv()[0]

    def ask(command, request):
        return subprocess.run([binary, command], input=json.dumps(request), capture_output=True, text=True, timeout=30)

    chosen = {"protocol": "chat_completions", "provider": "openai_compatible", "api_key": KEY, "model": "chosen"}
    untested = ["tools", "image_input", "video_input", "embedding", "asr"]
    for name, status, body, expected in (
            ("answers", 200, {"choices": [{"message": {"role": "assistant", "content": "OK"},
                                           "finish_reason": "stop"}], "usage": {"total_tokens": 7}},
             {"answered": True, "total_tokens": 7, "error": None, "untested": untested}),
            ("refuses the key", 401, {"error": {"message": KEY}},
             {"answered": False, "total_tokens": None, "error": "LLMAuthenticationError", "untested": untested})):
        with Recorder() as model:
            done = {}
            url = f"http://127.0.0.1:{model.server.server_port}/v1"
            asking = threading.Thread(target=lambda: done.update(
                result=ask("check-model", {**chosen, "base_url": url})), daemon=True)
            asking.start()
            _, raw, answer = model.wires.get(timeout=12)
            answer.put((body, 0, status))
            asking.join(timeout=30)
            request = json.loads(raw)
            ctx.equal(f"a model that {name} is asked once with upstream's question",
                      (request["model"], request["messages"][-1]["content"], model.header_shapes[0]["bearer"],
                       model.wires.empty()), ("chosen", "Reply OK.", True, True))
            ctx.equal(f"a model that {name} gets upstream's report",
                      (done["result"].returncode, json.loads(done["result"].stdout)), (0, expected))
            ctx.check(f"the report of a model that {name} does not hold the key",
                      KEY not in done["result"].stdout + done["result"].stderr)

    # A listener that speaks no TLS sees the first bytes of whatever is sent to it.
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(12)
        seen = []

        def peer():
            connection, _ = listener.accept()
            with connection:
                seen.append(connection.recv(65536))

        waiting = threading.Thread(target=peer, daemon=True)
        waiting.start()
        done = ask("https-request", {"method": "POST", "url": f"https://127.0.0.1:{listener.getsockname()[1]}/admin",
                                     "bearer": KEY, "body": "{}", "timeout_seconds": 5.0})
        waiting.join(timeout=12)
    ctx.equal("an HTTPS request to a peer without TLS fails", (done.returncode, done.stdout), (1, ""))
    ctx.check("nothing but a TLS greeting left, and the error does not repeat the credential",
              seen[0][:1] == b"\x16" and KEY.encode() not in seen[0] and KEY not in done.stderr)


def pins(ctx):
    """Every base image is pinned by digest and every wheel by hash, as in deploy/core.Dockerfile."""
    recipe = (ctx.root / "deploy/yuki.Dockerfile").read_text(encoding="utf-8")
    images = re.findall(r"(?m)^FROM (\S+)", recipe)
    ctx.check("every base of the deployment image is pinned by digest",
              len(images) == 4 and all(re.search(r"@sha256:[0-9a-f]{64}$", image) for image in images))
    lines = [line for line in (ctx.root / "deploy/yuki.requirements.txt").read_text(encoding="utf-8").splitlines()
             if not line.startswith("#")]
    ctx.check("every wheel of the deployment image is pinned by version and hash",
              bool(lines) and all(re.fullmatch(r"[a-z0-9-]+==[0-9.]+( --hash=sha256:[0-9a-f]{64})+", line)
                                  for line in lines))


def scenes(ctx):
    version(ctx)
    addresses(ctx)
    checked_install(ctx)
    gateway_scripts(ctx)
    character(ctx)
    outside(ctx)
    pins(ctx)
    if os.name == "posix":
        start_script(ctx)
