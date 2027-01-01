"""W17 E61/E62 deployment, environment and command-line items, offline in one container.

python3 -B ci/w17_deploy.py --upstream YUKI --preparation --out artifacts/ci/w17-deploy-01

The Mac packs committed sources, the locked upstream files and hash-pinned wheels. The guest builds
the candidate Host and deployment bundle, runs them, and compares each item with upstream 704dd0bb.
An item passes only when every proof is equal and one of them exercises its consumer. An environment
variable whose template line or Compose expansion alone was compared stays pending. Something upstream has and the candidate refuses or never reads is a gap.
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from uuid import uuid4
import zipfile

OUT = Path("/tmp/yuki/out")
AUDIT = ("public-coverage.json", "release-interfaces.json", "supplemental-inputs.json", "source-review.json")
COMPOSE = ("docker-compose.yml", "docker-compose.local.yml", "docker-compose.https.yml")
ORACLE = ("src/yuki/cli.py", "src/yuki/config.py", "src/yuki/sandbox/manager.py", "src/yuki/http_environment.py",
          "packages/yuki-agent-connector/src")
CORE_EXTRA = ("deploy/core.Dockerfile", "deploy/yuki.Dockerfile", "deploy/snowluma.sh")
CLIENT_WHEELS = {"anyio", "certifi", "h11", "httpcore", "httpx", "idna", "typing-extensions", "annotated-types",
                 "pydantic", "pydantic-core", "typing-inspection", "agent-client-protocol", "python-dotenv"}
CONNECTOR_WHEELS = {"anyio", "attrs", "certifi", "h11", "httpcore", "httpx", "idna", "jsonschema",
                    "jsonschema-specifications", "platformdirs", "referencing", "rpds-py",
                    "typing-extensions", "websockets"}
AGENT = "yuki-agent-connector"
CLIENT_SOURCE = "plugins/client/python"
AGENT_SOURCE = "packages/yuki-agent-connector/src"
BOOT = """
import runpy, sys
def local(event, args):
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] != "127.0.0.1":
        raise RuntimeError("only loopback connections are permitted")
sys.addaudithook(local)
sys.path[:0] = [sys.argv.pop(1), sys.argv.pop(1)]
runpy.run_module(sys.argv.pop(1), run_name="__main__", alter_sys=True)
"""


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def key():
    return str(uuid4())


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def emit(path, value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return sha(data)


# ---- Mac side -------------------------------------------------------------------------------

def download(url):
    return subprocess.run(["/usr/bin/curl", "-qfsS", "--retry", "3", "--max-time", "120", "--max-filesize",
                           "33554432", "--proto", "=https", url], capture_output=True, check=True).stdout


def wheels(ext, revision, git):
    """Resolve the candidate's own pins. Only the exact hashes in its lock files are accepted."""
    wanted = []
    text = git(ext, "show", f"{revision}:{CLIENT_SOURCE}/requirements-linux-amd64.txt").decode()
    pins = {name: (version, digest) for name, version, digest in
            re.findall(r"^([a-z0-9-]+)==(\S+) --hash=sha256:([0-9a-f]{64})", text, re.M)}
    for name in sorted(CLIENT_WHEELS):
        version, digest = pins[name]
        listing = json.loads(download(f"https://pypi.org/pypi/{name}/{version}/json"))["urls"]
        url, = [row["url"] for row in listing if row["digests"]["sha256"] == digest]
        wanted.append(("client", url, digest))
    lock = tomllib.loads(git(ext, "show", f"{revision}:packages/yuki-agent-connector/uv.lock").decode())
    packages = {item["name"]: item for item in lock["package"]}
    for name in sorted(CONNECTOR_WHEELS):
        files = {row["url"]: row["hash"].removeprefix("sha256:") for row in packages[name]["wheels"]}
        native = [url for url in files if "-cp312-cp312-manylinux" in url and "x86_64" in url]
        url, *_ = native or [url for url in files if url.endswith("-none-any.whl")]
        wanted.append(("connector", url, files[url]))

    def fetch(row):
        folder, url, digest = row
        check(url.startswith("https://files.pythonhosted.org/"), "unexpected wheel host")
        body = download(url)
        check(sha(body) == digest, "wheel digest mismatch: " + url.rsplit("/", 1)[1])
        return f"wheels/{folder}/{url.rsplit('/', 1)[1]}", body

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(fetch, wanted))


def launch():
    import win_docker as win
    # The shared drivers live in the integrated checkout. Prefer files beside this one.
    sys.path.append(str(win.ROOT.parent / "core-main-integrated/ci"))
    import win_backend_focus as backend
    from v4.intake_main import BOOK, verify_book

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--core", type=Path, default=win.ROOT.parent / "core-main-final186")
    p.add_argument("--desk", type=Path, default=win.ROOT.parent / "desk-main-044-locked")
    p.add_argument("--ext", type=Path, default=win.ROOT.parent / "ext-main-046-check")
    p.add_argument("--upstream", type=Path, required=True)
    p.add_argument("--items", type=Path,
                   default=Path.home() / ".yuki-v41/operator/evidence/nodes/deploy-items.json")
    p.add_argument("--preparation", action="store_true")
    args = p.parse_args()
    verify_book(BOOK)
    args.carry_uv = False
    args.ext_tree = args.ext.resolve()
    args.host_commit, args.cards, args.delta = "HEAD", [], False
    git = backend.git

    def tree(root, commit, *paths):
        rows = {}
        for row in git(root, "ls-tree", "-rz", commit, "--", *paths).decode().split("\0"):
            if row:
                meta, name = row.split("\t", 1)
                rows[name] = meta.split()[2]
        check(rows, "missing pinned input")
        return dict(backend.committed(root, commit, rows))

    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        source = backend.pack(args.core.resolve(), args, stream)
        check(not source["extension"]["dirty"], "expected a clean EXT candidate")
        candidate = dict(CORE=source["host_commit"], EXT=source["extension"]["commit"],
                         DESK=git(args.desk, "rev-parse", "HEAD^{commit}").decode().strip())
        extra = {}
        for name in AUDIT:
            raw = (BOOK / "audit" / name).read_bytes()
            check(raw == git(args.core, "show", f"{candidate['CORE']}:docs/taskbook/main/audit/{name}"),
                  "unmatched contract " + name)
            extra["audit/" + name] = raw
        extra["items.json"] = args.items.read_bytes()
        pins = json.loads(git(args.ext, "show", candidate["EXT"] + ":ci/v4/release-source.lock.json"))
        for name, body in backend.committed(args.upstream, backend.YUKI, pins):
            extra["release/" + name] = body
        for name, body in tree(args.upstream, backend.YUKI, *ORACLE).items():
            extra["oracle/" + name] = body
        for name, body in tree(args.core, candidate["CORE"], *CORE_EXTRA).items():
            extra["core-extra/" + name] = body
        extra.update(wheels(args.ext, candidate["EXT"], git))
        extra["w17_deploy.py"] = Path(__file__).read_bytes()
        with zipfile.ZipFile(stream, "a", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, body in extra.items():
                archive.writestr(name, body)
            archive.writestr("deploy-source.json", json.dumps(dict(
                candidate=candidate, upstream=backend.YUKI, files={n: sha(b) for n, b in extra.items()})))
        digest = sha(stream.getvalue())
        extract = ("import hashlib,io,sys,zipfile; data=sys.stdin.buffer.read(); "
                   "hashlib.sha256(data).hexdigest()==sys.argv[1] or sys.exit('transfer digest mismatch'); "
                   "zipfile.ZipFile(io.BytesIO(data)).extractall()")
        command = ("set -eu\nmkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out\ncd /tmp/yuki/work\n"
                   f"python3 -B -c {shlex.quote(extract)} {digest}\nexec python3 -B w17_deploy.py --guest {digest}")
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        return win.run(image, args.out.resolve(), stream, history, command=command, stage_name="W17:deploy")


# ---- ledger ---------------------------------------------------------------------------------

class Ledger:
    """Proofs per item. An unequal proof is a gap only where the source difference is known."""

    def __init__(self, items, guard):
        self.items, self.guard = items, guard
        self.proofs = {name: [] for name in items}
        self.notes, self.failures = {}, {}

    def prove(self, item, *, given, candidate, actual, expected, scope, upstream, consumer=True, gap=None,
              status="passed"):
        if item not in self.items:
            return  # Verified earlier or owned by another driver.
        row = dict(input=given, candidate=candidate, actual=actual, expected=expected, scope=scope,
                   upstream=upstream, consumer=consumer, equal=actual == expected, status=status)
        if gap:
            row["difference"] = gap
        self.proofs[item].append(row)

    def lack(self, item, *, given, candidate, actual, expected, upstream, reason):
        if item in self.items:
            self.proofs[item].append(dict(input=given, candidate=candidate, actual=actual, expected=expected,
                                          upstream=upstream, equal=False, consumer=True, difference=reason))

    def pend(self, item, reason):
        if item in self.items:
            self.notes[item] = reason

    @contextmanager
    def group(self, name):
        self.guard()
        before = {item: len(rows) for item, rows in self.proofs.items()}
        try:
            yield
        except Exception as exc:
            trace = exc.__traceback__
            while trace.tb_next and trace.tb_next.tb_frame.f_code is not check.__code__:
                trace = trace.tb_next
            self.failures[name] = dict(error=type(exc).__name__, line=trace.tb_lineno,
                                       detail=str(exc)[:160] if type(exc) is ValueError else None)
            for item, count in before.items():
                del self.proofs[item][count:]
            print("deployment check failed", name, self.failures[name], flush=True)
        self.guard()

    def verdict(self, item):
        rows = self.proofs[item]
        wrong = [row for row in rows if not row["equal"]]
        if any("difference" not in row for row in wrong):
            return "failed", "candidate differs from the locked upstream value"
        if wrong:
            return "gap", wrong[0]["difference"]
        if any(row["consumer"] for row in rows):
            return rows[0]["status"], None
        return "pending", self.notes.get(item, "no execution or comparison reached this item")


def run(cmd, *, env=None, cwd=None, stdin="", timeout=40):
    base = dict(PATH=os.defpath, LANG="C.UTF-8", HOME=str(cwd or "/tmp/yuki/home"),
                TMPDIR=os.environ["TMPDIR"])
    return subprocess.run([str(v) for v in cmd], env={**base, **(env or {})}, cwd=cwd, input=stdin.encode(),
                          capture_output=True, timeout=timeout)


# ---- bundle and Compose ---------------------------------------------------------------------

def dotenv(text):
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = re.split(r"\s#", value)[0].rstrip()
        values[name.strip()] = value
    return values


def template(text):
    """First assignment of each name, active or commented out, as release-interfaces counts it."""
    found = {}
    for line in text.splitlines():
        match = re.match(r"(# )?([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match and (match[2] not in found or not found[match[2]]["enabled"] and not match[1]):
            found[match[2]] = dict(enabled=not match[1], value=match[3])
    return found


class Missing(Exception):
    pass


def resolve(expression, env):
    match = re.fullmatch(r"([A-Za-z_]\w*)(?:(:?)([-?+])(.*))?", expression, re.S)
    check(match, "unsupported Compose expression")
    name, colon, operator, rest = match.groups()
    present = name in env and not (colon and not env[name])
    if operator == "-":
        return env[name] if present else interpolate(rest, env)
    if operator == "?":
        if not present:
            raise Missing(name)
    if operator == "+":
        return interpolate(rest, env) if present else ""
    return env.get(name, "")


def interpolate(text, env):
    result, at = [], 0
    while at < len(text):
        if text.startswith("$$", at):
            result.append("$")
            at += 2
        elif text.startswith("${", at):
            depth, end = 1, at + 2
            while depth:
                if text.startswith("${", end):
                    depth, end = depth + 1, end + 2
                    continue
                depth -= text[end] == "}"
                end += 1
            result.append(resolve(text[at + 2:end - 1], env))
            at = end
        else:
            check(text[at] != "$", "unsupported Compose variable form")
            result.append(text[at])
            at += 1
    return "".join(result)


def sites(folder):
    """Every interpolated scalar with the service and block that own it."""
    found = []
    for file in COMPOSE:
        path = ["", "", ""]
        for number, line in enumerate((folder / file).read_text().splitlines(), 1):
            body = line.strip()
            if not body or body.startswith("#"):
                continue
            depth = (len(line) - len(line.lstrip())) // 2
            if re.match(r"[\w-]+:", body) and depth < 3:
                path[depth:] = [body.split(":")[0], *[""] * (2 - depth)]
            if "${" in body:
                found.append(dict(file=file, line=number, owner="/".join(filter(None, path)), text=body))
    return found


def names(text):
    return set(re.findall(r"\$\{([A-Za-z_]\w*)", text))


def project(folder):
    return re.search(r"^name: (\S+)$", (folder / COMPOSE[0]).read_text(), re.M)[1]


def expand(rows, env):
    result = []
    for row in rows:
        try:
            value = interpolate(row["text"], env)
        except Missing as exc:
            value = "refused: " + str(exc)
        result.append(dict(file=row["file"], owner=row["owner"], value=value))
    return result


REQUIRED = {"YUKI_VERSION": "4.2.1", "YUKI_CADDY_IMAGE": "caddy:2-fixture", "YUKI_PUBLIC_HOST": "yuki.example.test"}


def compose_items(ledger, installed, release, wanted):
    ours, theirs = sites(installed), sites(release)
    known = set().union(*(names(row["text"]) for row in theirs))
    template_ours = dotenv((installed / ".env.example").read_text())
    template_theirs = dotenv((release / ".env.example").read_text())

    def scenarios(name):
        base = {k: v for k, v in REQUIRED.items() if k != name}
        both = dict(base, **{name: "file-value"})
        return {"unset": base, "file": both, "process": dict(base, **{name: "process-value"}),
                "process over file": {**both, name: "process-value"},
                "explicit empty over file": {**both, name: ""}}

    def compare(rows, folder, name, env):
        rows = [row for row in rows if name in names(row["text"])]
        # Compose itself supplies the project name when neither source sets it.
        return expand(rows, {"COMPOSE_PROJECT_NAME": project(folder), **env})

    for name in sorted(wanted):
        upstream_rows = [row for row in theirs if name in names(row["text"])]
        if name not in known:
            continue
        actual = {case: compare(ours, installed, name, env) for case, env in scenarios(name).items()}
        expected = {case: compare(theirs, release, name, env) for case, env in scenarios(name).items()}
        check(any("process-value" in row["value"] for row in actual["process over file"]), name + " has no effect")
        # Control: the comparison must notice a candidate that stopped reading this variable.
        altered = [dict(row, text=re.sub(r"\$\{" + name + r"\b", "${OTHER_" + name, row["text"])) for row in ours]
        broken = [row for row, before in zip(altered, ours) if name in names(before["text"])]
        control = expand(broken, {"COMPOSE_PROJECT_NAME": "yuki", **scenarios(name)["process"]})
        check(control != expected["process"], name + " comparison is insensitive")
        where = [f"{row['file']}:{row['line']}" for row in ours if name in names(row["text"])]
        refs = [f"{row['file']}#L{row['line']}" for row in upstream_rows]
        common = dict(candidate=dict(artifact="deployment bundle", at=where), upstream=refs,
                      scope="Compose interpolation of the packaged file by this driver, no Docker Engine")
        # Reaching the service definition satisfies the Compose item. The env item still needs its reader.
        for item in ("compose/" + name, "env/" + name):
            ledger.prove(item, given=dict(variable=name, cases=list(actual)), actual=actual, expected=expected,
                         consumer=item.startswith("compose/"), **common)
        ledger.pend("env/" + name, "consumer not exercised: only the Compose service definition was compared")
        ledger.prove("env/" + name, consumer=False, given=dict(variable=name, env_file=".env.example"),
                     actual=compare(ours, installed, name, {**REQUIRED, **template_ours}),
                     expected=compare(theirs, release, name, {**REQUIRED, **template_theirs}), **common)
    return ours, theirs


MANAGER = """
import asyncio, json, runpy, sys, types
record = {"settings": {}}
class Stop(Exception):
    pass
class Store:
    def __init__(self, path):
        self.path = path
class PersistentManager:
    def __init__(self, *args, **options):
        record["args"] = [str(getattr(v, "path", v)) for v in args]
        record["options"] = {k: v if isinstance(v, (int, float, type(None))) else list(v)
                             if isinstance(v, tuple) else str(v) for k, v in options.items()}
    def claim(self):
        pass
    def set_setting(self, name, value):
        record["settings"][name] = value
    async def recover(self):
        raise Stop
    async def close(self):
        pass
for name in ("yuki", "yuki.sandbox", "yuki.workspace", "yuki.workspace.store", "yuki.sandbox.persistent"):
    sys.modules[name] = types.ModuleType(name)
    sys.modules[name].__path__ = []
sys.modules["yuki.workspace.store"].WorkspaceStore = Store
sys.modules["yuki.sandbox.persistent"].PersistentManager = PersistentManager
namespace = runpy.run_path(sys.argv.pop(1))
try:
    asyncio.run(namespace["main"]())
except Stop:
    pass
print(json.dumps(record, sort_keys=True))
"""
SANDBOX = dict(PROFILE="headless", RUNTIME="runsc", MEMORY_MIB="777", SWAP_MIB="99", CPUS="1.25", PIDS="321",
               TMP_MIB="222", SHM_MIB="111", PACKAGES="jq ripgrep", PROXY="http://192.0.2.1:3128",
               RESOLV_CONF=".config/resolv.conf", DISPLAY_IDLE_MINUTES="7", SNAPSHOT_KEEP="3",
               SNAPSHOT_INTERVAL_HOURS="0", IMAGE="local/environment:fixture", BROWSER_MODE="headed")


def manager_items(ledger, root, ours, theirs):
    """Feed the Manager environment Compose produces to the packaged Manager entry point."""
    code = {"candidate": root / "ext/plugins/env/python/src/yuki/sandbox/manager.py",
            "upstream": root / "oracle/src/yuki/sandbox/manager.py"}

    def start(side, rows, env):
        values = {}
        for row in expand([r for r in rows if r["file"] == COMPOSE[0]
                           and r["owner"] == "services/manager/environment"],
                          {"COMPOSE_PROJECT_NAME": "yuki", **REQUIRED, **env}):
            name, value = row["value"].split(": ", 1) if ": " in row["value"] else (row["value"].rstrip(":"), "")
            values[name] = value.strip()
        done = run([sys.executable, "-I", "-B", "-c", MANAGER, code[side]], env=values)
        check(done.returncode == 0, side + " Manager did not reach its recorder")
        return json.loads(done.stdout)

    default = start("candidate", ours, {})
    check(default == start("upstream", theirs, {}), "Manager defaults differ")
    for suffix, value in {**SANDBOX, "": "local/pinned-environment:1"}.items():
        name = "YUKI_SANDBOX_" + suffix if suffix else "YUKI_ENVIRONMENT_IMAGE"
        actual, expected = start("candidate", ours, {name: value}), start("upstream", theirs, {name: value})
        check(actual != default, name + " did not reach the Manager")
        for item in ("compose/" + name, "env/" + name):
            ledger.prove(item, given={name: value}, actual=actual, expected=expected,
                         candidate="ext:plugins/env/python/src/yuki/sandbox/manager.py main()",
                         upstream=["src/yuki/sandbox/manager.py#L65-L112"],
                         scope="actual Manager start-up parsing, PersistentManager and Docker replaced by a recorder")


def bundle_items(ledger, root, work, public):
    sys.path.insert(0, str(root / "ext/ci/v4"))
    from deployment_bundle import deployment
    release = root / "release"
    destination = work / "deployment"
    (work / "build").mkdir()
    deployment(release, destination, work / "build",
               root / "ext" / AGENT_SOURCE / "yuki_agent_connector/__init__.py")
    prefix = "yuki-4.2.1-deploy/"
    with zipfile.ZipFile(destination / "yuki-4.2.1-deploy.zip") as archive:
        members = {info.filename.removeprefix(prefix): None if info.is_dir() else archive.read(info)
                   for info in archive.infolist()}
        modes = {info.filename.removeprefix(prefix): oct(info.external_attr >> 16) for info in archive.infolist()}
    for target, original in public["deploy"].items():
        path = release / original if (release / original).is_file() else release / target
        expected = path.read_bytes()
        scope = "bytes in the ZIP built by the candidate packager"
        if target == ".env.example":
            expected = b"".join(line for line in expected.splitlines(True) if b"tavily" not in line.lower())
            scope += ", upstream lines naming the retired Tavily service removed"
        ledger.prove("deploy/" + target, given=dict(member=prefix + target), candidate="ext:ci/v4/deployment_bundle.py",
                     actual=dict(sha256=sha(members[target]), bytes=len(members[target])),
                     expected=dict(sha256=sha(expected), bytes=len(expected)), scope=scope,
                     upstream=[path.relative_to(release).as_posix(), "scripts/build_release_bundle.py#L81-L127"])
    tree = ast.parse((release / "scripts/build_release_bundle.py").read_text())
    declared, = [ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                 and node.targets[0].id == "_EMPTY_DIRECTORIES"]
    for folder in public["empty_dirs"]:
        ledger.prove("empty_dirs/" + folder, given=dict(member=prefix + folder + "/"),
                     candidate="ext:ci/v4/deployment_bundle.py",
                     actual=dict(directory=folder + "/" in members and members[folder + "/"] is None,
                                 mode=modes.get(folder + "/")),
                     expected=dict(directory=folder in declared, mode="0o40755"),
                     scope="directory entry in the ZIP built by the candidate packager",
                     upstream=["scripts/build_release_bundle.py#L48", "scripts/build_release_bundle.py#L191-L194"])
    return work / "build/unzipped/yuki-4.2.1-deploy", destination


DOCKER = """#!%s
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["RECORD"], "a") as log:
    log.write(json.dumps(args) + "\\n")
text = " ".join(args)
if args[:1] == ["info"]:
    print({"{{.OSType}}": "linux", "{{.Architecture}}": "x86_64", "{{.MemTotal}}": "3221225472",
           "{{json .Runtimes}}": "{}"}.get(args[-1], ""))
elif args[:1] == ["inspect"]:
    sys.exit(1)
elif "desktop-configure" in args:
    sys.stdin.read()
    folder = Path(args[args.index("--volume") + 1].split(":")[0])
    (folder / ".env").write_bytes((folder / ".env.example").read_bytes())
elif "desktop-pair" in text:
    if os.environ.get("PAIR_FAILS"):
        sys.exit(1)
    print("person-fixture CODE-FIXTURE ")
""" % sys.executable


def installer_items(ledger, installed, destination, release, work):
    """The packaged install.sh with a recording docker. Three runs share one deployment."""
    tools = work / "tools"
    tools.mkdir()
    (tools / "docker").write_text(DOCKER)
    (tools / "docker").chmod(0o755)
    answers = work / "answers.json"
    answers.write_text("{}")
    env_names = ("YUKI_VERSION", "YUKI_CHARACTER_NAME", "YUKI_OWNER_NAME", "YUKI_OWNER_PERSON_ID",
                 "YUKI_SANDBOX_PROFILE", "YUKI_SANDBOX_RUNTIME")

    def attempt(side, script):
        target = work / ("install-" + side)
        trace = []
        for case, extra in (("interrupted", {"PAIR_FAILS": "1"}), ("rerun", {}), ("upgrade", {})):
            log = work / f"docker-{side}-{case}.jsonl"
            first = ["--answers", answers, "--owner-name", "Fixture Owner", "--character-name", "Fixture"]
            done = run(["sh", script, "--yes", "--dir", target, "--bundle",
                        destination / "yuki-4.2.1-deploy.tar.gz", *(first if case == "interrupted" else [])],
                       env=dict(PATH=f"{tools}:{os.defpath}", RECORD=str(log), **extra), cwd=work)
            check(done.returncode == 0, f"{side} installer {case} exit {done.returncode}")
            values = dotenv((target / ".env").read_text())
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            pairs = [arg for call in calls if any("desktop-pair" in arg for arg in call) for arg in call
                     if arg.startswith("YUKI_OWNER_")]
            identity = values["YUKI_OWNER_REQUEST_ID"]
            hidden = lambda text: text.replace(str(target), "<dir>").replace(identity, "<request>")
            trace.append(dict(case=case, request_id=identity, settings={n: values.get(n) for n in env_names},
                              pairing=[hidden(arg) for arg in pairs],
                              calls=[[hidden(arg)[:120] for arg in call] for call in calls]))
        same = len({row.pop("request_id") for row in trace}) == 1
        return dict(runs=trace, one_request_id=same)

    actual = attempt("candidate", installed / "install.sh")
    expected = attempt("upstream", release / "install.sh")
    owner = ["YUKI_OWNER_NAME=Fixture Owner", "YUKI_OWNER_REQUEST_ID=<request>"]
    check([row["pairing"] for row in actual["runs"]] == [owner, owner, []] and actual["one_request_id"],
          "interrupted pairing was not resumed once")
    recorded = [row["settings"]["YUKI_OWNER_PERSON_ID"] for row in actual["runs"]]
    check(recorded == [None, "person-fixture", "person-fixture"], "owner record")
    for name, line in (("YUKI_OWNER_NAME", 173), ("YUKI_OWNER_PERSON_ID", 247), ("YUKI_OWNER_REQUEST_ID", 248)):
        ledger.prove("input/" + name, given=["first install, pairing interrupted", "rerun", "upgrade"],
                     candidate="bundle:install.sh", actual=actual, expected=expected, upstream=[f"install.sh#L{line}"],
                     scope="install.sh executed with a recording docker, install.ps1 and the pairing command not run")

    folder = work / "snowluma-usage"
    (folder / "deploy").mkdir(parents=True)
    (folder / "deploy/snowluma.sh").write_bytes((installed / "deploy/snowluma.sh").read_bytes())
    (folder / ".env").write_text("KEEP=1\n")
    observed = []
    log = work / "docker-usage.jsonl"
    for options in ([], [""]):
        done = run(["sh", "deploy/snowluma.sh", *options], cwd=folder,
                   env=dict(PATH=f"{tools}:{os.defpath}", RECORD=str(log)))
        observed.append(dict(exit=done.returncode, usage=b"Usage:" in done.stderr, docker_called=log.exists(),
                             env=(folder / ".env").read_text()))
    ledger.prove("deploy/deploy/snowluma.sh", given=["no image", "empty image"], candidate="bundle:deploy/snowluma.sh",
                 actual=observed, expected=[dict(exit=2, usage=True, docker_called=False, env="KEEP=1\n")] * 2,
                 scope="script executed with a recording docker", upstream=["deploy/snowluma.sh#L22-L25"])


# ---- Rust command line ----------------------------------------------------------------------

RENDER = """
import ast, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
tree = ast.parse(Path(sys.argv[1]).read_text())
wanted = [n for n in tree.body if getattr(n, "name", "") in ("_render_snowluma_config", "_snowluma_reconnect_interval_ms")]
space = dict(json=json, os=os, Path=Path, uuid4=uuid4, Settings=object)
exec(compile(ast.Module(wanted, []), "upstream-cli", "exec"), space)
space["_render_snowluma_config"](SimpleNamespace(onebot_access_token=os.environ["ONEBOT_ACCESS_TOKEN"]), Path(sys.argv[2]))
"""


def gateway_items(ledger, root, yuki, installed, work, host):
    source = "core:src/gateway/snowluma.rs"
    where = "src/yuki/deployment_setup/command.py#L110-L144"

    def setup(text, *options):
        folder = work / ("gateway-" + key())
        folder.mkdir()
        (folder / ".env").write_text(text)
        done = run([yuki, "setup", "snowluma", "--deployment-root", folder, *options])
        return done.returncode, (folder / ".env").read_text()

    text = (installed / ".env.example").read_text()
    before = dotenv(text)
    code, enabled = setup(text, "--image", "registry.example.test/snowluma:1")
    after = dotenv(enabled)
    changed = {name: after[name] for name in after if after[name] != before.get(name)}
    for name in ("ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD"):
        changed[name] = "generated" if len(changed.get(name, "")) >= 32 else "not generated"
    enable = dict(given=["--deployment-root", "<bundle>", "--image", "registry.example.test/snowluma:1"],
                  candidate=source, actual=dict(exit=code, changed=changed, kept=before.keys() <= after.keys()),
                  expected=dict(exit=0, kept=True, changed=dict(
                      COMPOSE_PROFILES="snowluma", SNOWLUMA_IMAGE="registry.example.test/snowluma:1",
                      SNOWLUMA_VNC_HOST="snowluma", ONEBOT_ACCESS_TOKEN="generated",
                      SNOWLUMA_VNC_PASSWORD="generated")),
                  scope="yuki-core under its installed name yuki, on the packaged .env.example",
                  upstream=[where, "src/yuki/deployment_setup/service.py#L270-L286"])
    for item in ("arg/yuki setup/setup_action/snowluma", "arg/yuki setup/--deployment-root", "arg/yuki setup/--image",
                 "env/SNOWLUMA_IMAGE", "env/SNOWLUMA_VNC_HOST"):
        # Setup writes these two values. Compose and the display route are what read them.
        ledger.prove(item, consumer=item.startswith("arg/"), **enable)
    for options in ([], ["--image", ""]):
        code, same = setup(text, *options)
        ledger.prove("arg/yuki setup/--image", given=options or "omitted", candidate=source,
                     actual=dict(refused=code != 0, unchanged=same == text),
                     expected=dict(refused=True, unchanged=True), scope="refusal leaves .env bytes unchanged",
                     upstream=["src/yuki/deployment_setup/service.py#L270-L286"])
    code, disabled = setup(enabled.replace("COMPOSE_PROFILES=snowluma", "COMPOSE_PROFILES=snowluma,monitoring"),
                           "--disable")
    last = dotenv(disabled)
    kept = all(last[n] == after[n] for n in ("ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD", "SNOWLUMA_IMAGE"))
    ledger.prove("arg/yuki setup/--disable", given=["--disable"], candidate=source,
                 actual=dict(exit=code, profiles=last["COMPOSE_PROFILES"], vnc=last["SNOWLUMA_VNC_HOST"], kept=kept),
                 expected=dict(exit=0, profiles="monitoring", vnc="", kept=True), scope="yuki-core on a private .env",
                 upstream=["src/yuki/deployment_setup/service.py#L289-L298"])
    code, mixed = setup("COMPOSE_PROFILES=Speech,monitoring\n", "--image", "registry.example.test/snowluma:1")
    ledger.prove("env/COMPOSE_PROFILES", given="COMPOSE_PROFILES=Speech,monitoring then setup snowluma",
                 candidate=source, actual=sorted(dotenv(mixed)["COMPOSE_PROFILES"].split(",")),
                 expected=["monitoring", "snowluma"], scope="yuki-core on a private .env",
                 upstream=["src/yuki/deployment_setup/service.py#L716-L730"],
                 gap="core src/gateway/snowluma.rs:95-99 keeps the retired speech profile that upstream "
                     "src/yuki/deployment_setup/service.py:727 removes")

    existing = {"other": 1, "networks": {"wsClients": [{"name": "mine", "url": "ws://mine"}, {"name": "yuki"},
                                                       {"name": "yuki", "enabled": False}]}}

    def render(env, initial=None):
        folder = work / ("render-" + key())
        folder.mkdir()
        files = {}
        for side, cmd in (("actual", [yuki, "render-snowluma-config", "--output"]),
                          ("expected", [sys.executable, "-I", "-B", "-c", RENDER, root / "oracle/src/yuki/cli.py"])):
            path = folder / (side + ".json")
            if initial:
                path.write_text(json.dumps(initial))
            done = run([*cmd, path], env=dict(ONEBOT_ACCESS_TOKEN="fixture-token", **env))
            check(done.returncode == 0, side + " render failed")
            files[side] = dict(config=json.loads(path.read_bytes()), mode=oct(path.stat().st_mode & 0o777))
        return files

    cases = [({}, None), ({"SNOWLUMA_REVERSE_WS_URL": "wss://gateway.example.test/ws"}, existing),
             ({"SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS": "250"}, None),
             ({"SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS": "7000"}, existing),
             ({"SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS": "invalid"}, None)]
    for env, initial in cases:
        files = render(env, initial)
        items = ["cli/yuki render-snowluma-config", "arg/yuki render-snowluma-config/--output",
                 "env/ONEBOT_ACCESS_TOKEN", "compose/ONEBOT_ACCESS_TOKEN"]
        if "SNOWLUMA_REVERSE_WS_URL" in env or not env:
            items.append("input/SNOWLUMA_REVERSE_WS_URL")
        if any("INTERVAL" in name for name in env) or not env:
            items += [kind + "/SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS" for kind in ("env", "compose")]
        for item in items:
            ledger.prove(item, given=dict(env=env, existing=bool(initial)), candidate=source + " render()",
                         scope="same input rendered by yuki-core and by the locked upstream function",
                         upstream=["src/yuki/cli.py#L145-L210"], **files)

    # Bundled start-up: the Host writes the file only for the snowluma profile, before serving.
    folder = work / "bundled/config"
    folder.mkdir(parents=True)
    output = folder / "onebot.json"
    own = dict(SNOWLUMA_CONFIG_OUTPUT=str(output), ONEBOT_ACCESS_TOKEN="fixture-token",
               SNOWLUMA_REVERSE_WS_URL="ws://bot:8080/onebot/v11/snowluma/ws",
               SNOWLUMA_UID=str(os.getuid()), SNOWLUMA_GID=str(os.getgid()))
    original = dict(host.env)
    states = []
    try:
        for profiles in ("", "monitoring", "monitoring,snowluma"):
            host.env = {**original, **own, "COMPOSE_PROFILES": profiles}
            with host.running():
                states.append(json.loads(output.read_bytes()) if output.exists() else None)
        refused = {}
        for field in ("SNOWLUMA_UID", "SNOWLUMA_GID"):
            host.env = {**original, **own, "COMPOSE_PROFILES": "snowluma", field: "not-a-number"}
            refused[field] = run(host.argv("run"), env=host.env, timeout=30).returncode != 0
    finally:
        host.env = original
    expected = render({"SNOWLUMA_REVERSE_WS_URL": own["SNOWLUMA_REVERSE_WS_URL"]})["expected"]["config"]
    common = dict(candidate=source + " start()", scope="Host start-up on loopback, no gateway attached",
                  upstream=["scripts/start.sh#L25-L44", "docker-compose.yml#L42"])
    for item in ("input/SNOWLUMA_CONFIG_OUTPUT", "env/COMPOSE_PROFILES", "compose/COMPOSE_PROFILES"):
        ledger.prove(item, given=["no profile", "other profile", "snowluma profile"], actual=states,
                     expected=[None, None, expected], **common)
    for field, value in refused.items():
        for kind in ("env", "compose"):
            ledger.prove(f"{kind}/{field}", given={field: "not-a-number"}, actual=dict(refused=value),
                         expected=dict(refused=True), **common)

    def runtime(**env):
        done = run([yuki, "snowluma-runtime"], env=env)
        return json.loads(done.stdout) if done.returncode == 0 else "refused"

    fields = ("vnc_host", "vnc_port")
    actual = []
    for env in ({}, {"SNOWLUMA_VNC_HOST": "gateway"}, {"SNOWLUMA_VNC_HOST": "gateway", "SNOWLUMA_VNC_PORT": "15900"},
                {"SNOWLUMA_VNC_HOST": "gateway", "SNOWLUMA_VNC_PORT": "bad"}):
        value = runtime(**env)
        actual.append(value if value == "refused" else [value[name] for name in fields])
    for item in ("input/SNOWLUMA_VNC_PORT", "env/SNOWLUMA_VNC_HOST"):
        ledger.prove(item, given=["no host", "default port", "port 15900", "port bad"], candidate=source + " runtime()",
                     actual=actual, expected=[[None, None], ["gateway", 5900], ["gateway", 15900], "refused"],
                     scope="yuki-core snowluma-runtime, no VNC connection opened",
                     upstream=["src/yuki/client_api/snowluma_display.py#L20-L33"])
    web = [runtime(**env)["webui_host_port"] for env in ({}, {"SNOWLUMA_WEBUI_HOST_PORT": "15099"})]
    for kind in ("env", "compose"):
        ledger.prove(kind + "/SNOWLUMA_WEBUI_HOST_PORT", given=["unset", "15099"], actual=web, expected=[5099, 15099],
                     candidate=source + " runtime()", scope="yuki-core snowluma-runtime",
                     upstream=["docker-compose.yml#L166"])


# ---- legacy environment import --------------------------------------------------------------

LITERAL = dict(provider="fixture", protocol="chat_completions", base_url="http://127.0.0.1:1/v1", model="model-a",
               timeout_seconds=5, max_retries=0, default_temperature=0.21, default_max_output_tokens=301,
               thinking_mode="disabled", capabilities=["tools", "structured_output"])
TASKS = ("chat_agent", "plugin_agent_session", "memory_extraction", "memory_self_reflection", "memory_dream",
         "utility_structured")


def profile_text(**changes):
    values = {k: v for k, v in {**LITERAL, **changes}.items() if v is not None}
    rows = ["schema_version = 3", "[profiles.main]", *(f"{k} = {json.dumps(v)}" for k, v in values.items()),
            "[routes]", *(f'{task} = "main"' for task in TASKS)]
    return "\n".join(rows) + "\n"


def import_models(binary, folder, env, **changes):
    folder.mkdir(mode=0o700)
    profile, database, environment = folder / "selected.toml", folder / "legacy.db", folder / "environment.json"
    profile.write_text(profile_text(**changes))
    secrets = folder / "model_profiles.secrets.json"
    secrets.write_text(json.dumps(dict(version=1, keys={"RETAINED_KEY": "isolated"})))
    environment.write_text(json.dumps(env))
    for path in (secrets, environment):
        path.chmod(0o600)
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript("""CREATE TABLE alembic_version(version_num TEXT);
            INSERT INTO alembic_version VALUES('0156');
            CREATE TABLE runtime_config_overrides(id INTEGER PRIMARY KEY,version INTEGER,config_key TEXT,
              scope_type TEXT,value_json TEXT,apply_mode TEXT,canonical_person_id TEXT,canonical_space_id TEXT);""")
    base = [binary, "--data", folder / "bundle", "import-models", "--profile", profile, "--database", database,
            "--environment", environment, "--stopped-copy"]
    seen = run([*base, "--inspect"])
    check(seen.returncode == 0, "importer could not inspect its fixture")
    done = run([*base, "--revision", json.loads(seen.stdout)["revision"]])
    if done.returncode:
        return dict(refused=True)
    receipt = json.loads(done.stdout)
    check(receipt["ok"] and receipt["paid_requests"] == 0, "import was not reconciled")
    saved = folder / "bundle/model_profiles.secrets.json"
    return dict(document=tomllib.loads((folder / "bundle/model_profiles.toml").read_text()),
                keys=json.loads(saved.read_bytes())["keys"] if saved.exists() else {},
                raw=(folder / "bundle/model_profiles.toml").read_bytes() + (saved.read_bytes() if saved.exists() else b""),
                effective=receipt["effective_parameters"])


def defaults(path):
    cls, = [n for n in ast.parse(path.read_text()).body if isinstance(n, ast.ClassDef) and n.name == "Settings"]
    values = {}
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and node.value:
            value = node.value
            if isinstance(value, ast.Call):
                value = next((k.value for k in value.keywords if k.arg == "default"), None)
            try:
                values[node.target.id.upper()] = (ast.literal_eval(value), node.lineno)
            except (ValueError, TypeError):
                pass
    return values


def environment_items(ledger, root, binary, work):
    upstream = defaults(root / "oracle/src/yuki/config.py")
    folder = work / "imports"
    folder.mkdir()
    source = "core:src/model/profile_store/legacy/transform.rs"
    scope = "yuki-core import-models on a stopped synthetic copy, no provider and no live reload"

    def load(env, **changes):
        return import_models(binary, folder / key(), env, **changes)

    def prove(name, given, actual, expected, **kw):
        line = upstream[name][1] if name in upstream else 0
        ledger.prove("env/" + name, given=given, candidate=source, actual=actual, expected=expected, scope=scope,
                     upstream=[f"src/yuki/config.py#L{line}"], **kw)

    url, token = "http://127.0.0.1:9/v1", "isolated-fixture-key"
    embedding = dict(MEMORY_EMBEDDING_BASE_URL=url, MEMORY_EMBEDDING_API_KEY=token)
    vision = dict(VISION_BASE_URL=url, VISION_API_KEY=token)
    asr = dict(ASR_BASE_URL=url, ASR_API_KEY=token)
    # name: (section, field, companions, explicit input, value upstream would hold)
    fields = {
        "MEMORY_EMBEDDING_ENABLED": ("embedding", "enabled", embedding, "false", False),
        "MEMORY_EMBEDDING_PROVIDER": ("embedding", "provider", embedding, "openai_compatible", "openai_compatible"),
        "MEMORY_EMBEDDING_MODEL": ("embedding", "model", embedding, "fixture-embedding", "fixture-embedding"),
        "MEMORY_EMBEDDING_DIMENSIONS": ("embedding", "dimensions", embedding, "512", 512),
        "MEMORY_EMBEDDING_OUTPUT_TYPE": ("embedding", "output_type", embedding, "dense", "dense"),
        "MEMORY_EMBEDDING_DOCUMENT_TEMPLATE_VERSION": ("embedding", "document_template_version", embedding, "2", 2),
        "MEMORY_EMBEDDING_QUERY_INSTRUCT": ("embedding", "query_instruct", embedding, "Find facts", "Find facts"),
        "VISION_ENABLED": ("vision", "enabled", vision, "true", True),
        "VISION_MODEL": ("vision", "model", vision, "fixture-vision", "fixture-vision"),
        "ASR_ENABLED": ("asr", "enabled", asr, "false", False),
        "ASR_MODEL": ("asr", "model", asr, "fixture-asr", "fixture-asr"),
        "ASR_PROTOCOL": ("asr", "protocol", asr, "audio_transcriptions", "audio_transcriptions"),
    }
    template_gap = ("core src/model/profile_store/legacy/transform.rs:219 seeds version 1 from settings-defaults.json "
                    "and src/model/profile_store/boot.rs:69 refuses any other version, upstream "
                    "src/yuki/config.py:221 defaults to 2")
    for name, (section, field, companion, given, expected) in fields.items():
        with ledger.group("import " + name):
            gap = template_gap if name.endswith("TEMPLATE_VERSION") else None
            unset = load(companion)["document"][section][field]
            prove(name, "unset", unset, upstream[name][0], gap=gap)
            result = load({**companion, name: given})
            prove(name, {name: given}, result["document"][section][field] if "document" in result else "refused",
                  expected)
    for prefix, section in (("MEMORY_EMBEDDING", "embedding"), ("VISION", "vision"), ("ASR", "asr")):
        with ledger.group("import connection " + section):
            result = load({prefix + "_BASE_URL": url, prefix + "_API_KEY": token})
            connection = result["document"][section]
            prove(prefix + "_BASE_URL", url, connection["base_url"], url)
            prove(prefix + "_API_KEY", "fixture key", dict(
                private_file=result["keys"].get(connection["api_key_env"]) == token,
                in_profile=token in json.dumps(result["document"])), dict(private_file=True, in_profile=False))
    with ledger.group("import vision provider"):
        borrowed = [load(dict(vision, VISION_PROVIDER=name))["document"]["asr"].get("base_url", "")
                    for name in ("qwen", "other")]
        prove("VISION_PROVIDER", ["qwen", "other"], borrowed, [url, ""])
    with ledger.group("import web mode"):
        modes = [load(env)["document"]["search"]["mode"] for env in
                 ({}, {"WEB_ENABLED": "false"}, {"WEB_ENABLED": "true"}, {"WEB_ENABLED": "true", "WEB_MODE": "disabled"})]
        for name in ("WEB_ENABLED", "WEB_MODE"):
            prove(name, ["unset", "WEB_ENABLED=false", "WEB_ENABLED=true", "WEB_MODE over WEB_ENABLED"], modes,
                  ["native", "disabled", "native", "disabled"])
    with ledger.group("import agent parameters"):
        env = dict(LLM_TEMPERATURE="0.4", LLM_MAX_OUTPUT_TOKENS="777", LLM_THINKING_ENABLED="true")
        agent = load(env)["effective"]["chat_agent"]
        other = load({})["effective"]["chat_agent"]
        for name, field, value, before in (("LLM_TEMPERATURE", "default_temperature", 0.4, 0.21),
                                           ("LLM_MAX_OUTPUT_TOKENS", "default_max_output_tokens", 777, 301),
                                           ("LLM_THINKING_ENABLED", "thinking_enabled", True, False)):
            prove(name, ["profile value", env[name]], [other[field], agent[field]], [before, value])
    # An *_env alias must give the same resolved profile as writing the value in the file.
    aliases = (("LLM_BASE_URL", "base_url"), ("LLM_MODEL", "model"), ("LLM_REASONING_EFFORT", "reasoning_effort"),
               ("LLM_FLASH_BASE_URL", "base_url"), ("LLM_FLASH_MODEL", "model"))
    for name, field in aliases:
        with ledger.group("import alias " + name):
            value = "high" if field == "reasoning_effort" else url if field == "base_url" else "model-b"
            by_name = load({name: value}, **{field: None, field + "_env": name})
            written = load({}, **{field: value})
            plain = load({}, **({field: "low"} if field == "reasoning_effort" else {}))
            digest = lambda result: result["effective"]["memory_dream"]["effective_sha256"]
            check(digest(written) != digest(plain), "resolved profile digest is insensitive")
            prove(name, {field + "_env": name, name: value}, digest(by_name), digest(written))
    with ledger.group("import retired search key"):
        result = load({"TAVILY_API_KEY": "retired-key-canary"})
        text = (work / "build/unzipped/yuki-4.2.1-deploy/.env.example").read_text()
        ledger.prove("env/TAVILY_API_KEY", given="TAVILY_API_KEY in the captured environment", candidate=source,
                     actual=dict(copied=b"retired-key-canary" in result["raw"], template="TAVILY" in text.upper(),
                                 search=result["document"]["search"]["mode"]),
                     expected=dict(copied=False, template=False, search="native"), status="retirement_verified",
                     scope=scope + ", upstream still accepts it and EXT-074 retires it", upstream=[".env.example#L317"])
    for protocol in ("deepseek", "minimax", "xai", "gemini"):
        with ledger.group("import protocol " + protocol):
            result = load(dict(asr, ASR_PROTOCOL=protocol))
            actual = result["document"]["asr"]["protocol"] if "document" in result else "refused"
            ledger.prove("config_choice/asr.protocol/" + protocol, given={"ASR_PROTOCOL": protocol}, candidate=source,
                         actual=actual, expected=protocol, scope=scope,
                         upstream=["src/yuki/admin/config_specs_asr.py#L12", "src/yuki/config.py#L330"],
                         gap="core src/model/profile_store/catalog.rs:221 validates against a ModelDocument schema "
                             "without this protocol, upstream src/yuki/model_runtime/connections.py:42 accepts it")
    with ledger.group("search preflight"):
        sys.path.insert(0, str(root / "ext/deploy/search"))
        from preflight import preflight
        document = tomllib.loads("""[profiles.main]
protocol="responses"
api_key_env="FIXTURE"
capabilities=["native_web_search"]
search_mode="native"
[routes]
chat_agent="main"
""")
        observed = []
        for value in (None, "model", "tavily"):
            try:
                observed.append(preflight(document, {"FIXTURE": "x", **({"WEB_SEARCH_BACKEND": value} if value else {})})
                                ["mode"])
            except ValueError as error:
                observed.append(str(error))
        check(upstream["WEB_SEARCH_BACKEND"][0] == "model", "upstream default changed")
        ledger.prove("env/WEB_SEARCH_BACKEND", given=["unset", "model", "tavily"], actual=observed,
                     candidate="ext:deploy/search/preflight.py", expected=["native", "native", "search_unavailable"],
                     scope="offline preflight only, the tavily choice is retired by EXT-074",
                     upstream=["src/yuki/config.py#L289"])


# ---- Python command lines -------------------------------------------------------------------

LOAD_HTTP = """
import json, os, runpy, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
runpy.run_path(sys.argv[2])["load_http_environment"](Path(sys.argv[3]))
names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")
print(json.dumps({n: os.environ[n] for n in (*names, *(n.lower() for n in names), "UNRELATED") if n in os.environ}))
"""


def bot_entry(ledger, root, host):
    """Exercise the two images' actual launcher text against an initialized disposable store."""
    from unittest.mock import patch

    target = "/usr/local/bin/yuki-bot"
    launcher = host.work / "bin/yuki-bot"
    (launcher.parent / "yuki-core").symlink_to(host.binary)
    recipes = ["deploy/core.Dockerfile", "deploy/yuki.Dockerfile"]
    scripts = []
    for name in recipes:
        recipe = (root / "core-extra" / name).read_text()
        line, = [line for line in recipe.splitlines() if target in line]
        words = shlex.split(line)
        check(words[:3] == ["RUN", "printf", r"%s\n"] and
              words[-6:] == [">", target, "&&", "chmod", "755", target], "bot entry installation changed")
        scripts.append("\n".join(words[3:-6]) + "\n")
    check(scripts[0] == scripts[1], "bot entries differ")
    launcher.write_text(scripts[0])
    launcher.chmod(0o755)
    original = host.argv
    with patch.dict(host.env, PATH=str(launcher.parent) + os.pathsep + host.env["PATH"]), \
            patch.object(host, "argv", lambda *args: [launcher] if args == ("run",) else original(*args)):
        with host.running():
            live = host.http("/livez")["live"]
            ready = host.http("/readyz")["ready"]
    ledger.prove("cli/yuki-bot", given="initialized deployment, no arguments",
                 candidate=["core:" + name for name in recipes], actual=[live, ready], expected=[True, True],
                 scope="both launcher recipes agree, serve HTTP and shut down cleanly on the candidate Host",
                 upstream=["pyproject.toml#project.scripts", "src/yuki/main.py#L183"])


class Commands:
    def __init__(self, root, work):
        self.root, self.work = root, work
        self.site = {}
        for name in ("client", "connector"):
            self.site[name] = work / ("site-" + name)
            for wheel in sorted((root / "wheels" / name).glob("*.whl")):
                with zipfile.ZipFile(wheel) as archive:
                    check(not any(".data/" in member for member in archive.namelist()), "wheel needs an installer")
                    archive.extractall(self.site[name])

    def argv(self, name, *args, upstream=False):
        if name == "yuki":
            source, site, module = self.root / "ext" / CLIENT_SOURCE, self.site["client"], "yuki"
        else:
            base = self.root / ("oracle" if upstream else "ext")
            source, site, module = base / AGENT_SOURCE, self.site["connector"], "yuki_agent_connector"
        return [str(v) for v in (sys.executable, "-I", "-B", "-c", BOOT, source, site, module, *args)]

    def call(self, name, *args, upstream=False, **kw):
        return run(self.argv(name, *args, upstream=upstream), cwd=kw.pop("cwd", self.work), **kw)


def http_items(ledger, root, commands, work):
    path = work / "http.env"

    def load(side, text, env):
        path.write_text(text)
        file = root / ("ext/" + CLIENT_SOURCE + "/yuki" if side == "actual" else "oracle/src/yuki") / "http_environment.py"
        done = run([sys.executable, "-I", "-B", "-c", LOAD_HTTP, commands.site["client"], file, path], env=env)
        check(done.returncode == 0, side + " HTTP environment failed")
        return json.loads(done.stdout)

    def compare(items, text, env, literal, line):
        actual, expected = load("actual", text, env), load("expected", text, env)
        check(expected == literal, "upstream behaviour is not the documented one")
        for item in items:
            ledger.prove(item, given=dict(file=text, process=env), candidate="ext:" + CLIENT_SOURCE +
                         "/yuki/http_environment.py", actual=actual, expected=expected,
                         scope="load_http_environment in a fresh process", upstream=[f"src/yuki/http_environment.py#L{line}"])

    both = "SSL_CERT_FILE=/file/ca.pem\nSSL_CERT_DIR=/file/certs\nUNRELATED=secret\n"
    certs = ("input/SSL_CERT_FILE", "input/SSL_CERT_DIR")
    compare(certs, both, {}, {"SSL_CERT_FILE": "/file/ca.pem", "SSL_CERT_DIR": "/file/certs"}, 14)
    compare(certs, both, {"SSL_CERT_DIR": "/process"}, {"SSL_CERT_DIR": "/process"}, 14)
    compare(certs, both, {"SSL_CERT_FILE": "/process.pem"}, {"SSL_CERT_FILE": "/process.pem"}, 14)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        low = name.lower()
        items = [f"{kind}/{spelling}" for kind in ("env", "compose") for spelling in (name, low)]
        text = f"{name}=upper\n{low}=lower\nUNRELATED=secret\n"
        compare(items, text, {}, {name: "lower"}, 13)
        compare(items, text, {low: ""}, {low: ""}, 13)
        compare(items, text, {name: "process"}, {name: "process"}, 13)
        compare(items, f"{name}=\n", {}, {name: ""}, 13)


def client_items(ledger, commands, host, person, url, work):
    scope = "packaged client against the candidate Host on loopback"
    where = "ext:" + CLIENT_SOURCE + "/yuki/"

    def prove(name, given, actual, expected, line, file="client_sdk/cli.py", items=None):
        for item in items or ["input/" + name]:
            ledger.prove(item, given=given, candidate=where + file, actual=actual, expected=expected, scope=scope,
                         upstream=[f"src/yuki/{file}#L{line}"])

    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        dead = "http://127.0.0.1:" + str(unused.getsockname()[1])
    code = host.op("personal", "issue", person, key(), "chat")["code"]
    missing = commands.call("yuki", "client", "pair", "--label", "fixture", env=dict(YUKI_CLIENT_URL=url))
    paired = commands.call("yuki", "client", "pair", "--label", "fixture",
                           env=dict(YUKI_CLIENT_URL=url, YUKI_CLIENT_CODE=code))
    check(paired.returncode == 0, "pairing from the environment failed")
    token = json.loads(paired.stdout)["token"]
    me = host.http("/client/v1/me", token)
    prove("YUKI_CLIENT_CODE", ["unset", "issued code"],
          [json.loads(missing.stdout)["problem"], me["person_id"] == person], ["pairing_code_missing", True], 36)
    state = work / "client-state/outbox.sqlite3"
    env = dict(YUKI_CLIENT_URL=url, YUKI_CLIENT_TOKEN=token, YUKI_CLIENT_ENTRY_BINDING=me["binding_id"],
               YUKI_CLIENT_STATE=str(state))

    def ask(change=None, *flags):
        values = {k: v for k, v in {**env, **(change or {})}.items() if v is not None}
        done = commands.call("yuki", "client", *flags, "me", env=values)
        value = json.loads(done.stdout)
        problem = value.get("problem")
        return [done.returncode, value.get("binding_id") == me["binding_id"] if not problem else
                problem["code"] if isinstance(problem, dict) else problem]

    good = [0, True]
    prove("YUKI_CLIENT_URL", ["environment", "flag over environment", "dead address"],
          [ask(), ask({"YUKI_CLIENT_URL": dead}, "--url", url), ask({"YUKI_CLIENT_URL": dead})],
          [good, good, [2, "transport_unknown"]], 22)
    prove("YUKI_CLIENT_TOKEN", ["environment", "unset", "other token"],
          [ask(), ask({"YUKI_CLIENT_TOKEN": None}), ask({"YUKI_CLIENT_TOKEN": key()})],
          [good, [1, "device_token_missing"], [1, "unauthenticated"]], 23)
    refused = ask({"YUKI_CLIENT_ENTRY_BINDING": key()})
    prove("YUKI_CLIENT_ENTRY_BINDING", ["own entry", "flag over environment", "foreign entry refused"],
          [ask(), ask({"YUKI_CLIENT_ENTRY_BINDING": key()}, "--entry-binding", me["binding_id"]), refused[0]],
          [good, good, 1], 24)
    second = work / "flag-state/outbox.sqlite3"
    flagged = ask({"YUKI_CLIENT_STATE": str(work / "unused/outbox.sqlite3")}, "--state", str(second))
    prove("YUKI_CLIENT_STATE", ["environment", "flag over environment"],
          [state.is_file(), flagged, second.is_file(), (work / "unused").exists()], [True, good, True, False], 29)
    acp_items(ledger, commands, work, url, dead, token, me["binding_id"], prove)


def acp_items(ledger, commands, work, url, dead, token, binding, prove):
    def session(args, env, method="session/new", **extra):
        """Return the second reply, or the exit code when the adapter refuses to start."""
        params = dict(cwd=str(work), mcpServers=[], **extra)
        lines = [dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion=1, clientCapabilities={})),
                 dict(jsonrpc="2.0", id=2, method=method, params=params)]
        base = dict(PATH=os.defpath, LANG="C.UTF-8", HOME=str(work / "acp-home"), TMPDIR=os.environ["TMPDIR"])
        with subprocess.Popen(commands.argv("yuki", "acp", *args), cwd=work, env={**base, **env},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                for line in lines:
                    try:
                        process.stdin.write(json.dumps(line).encode() + b"\n")
                        process.stdin.flush()
                    except BrokenPipeError:
                        return dict(exit=process.wait(timeout=10))
                    while True:
                        check(select.select([process.stdout], [], [], 25)[0], "ACP did not reply")
                        raw = process.stdout.readline()
                        if not raw:
                            return dict(exit=process.wait(timeout=10))
                        reply = json.loads(raw)
                        if reply.get("id") == line["id"]:
                            break
                return dict(session=reply["result"].get("sessionId", True)) if "result" in reply else dict(error=True)
            finally:
                process.kill()
                process.wait(timeout=10)

    (work / "acp-home").mkdir()
    folder, inherited = work / "acp-flag", work / "acp-env"
    flags = ["--url", url, "--token-env", "FIXTURE_DEVICE", "--entry-binding", binding, "--state-dir", folder]
    wrong = dict(YUKI_CLIENT_URL=dead, YUKI_CLIENT_ENTRY_BINDING=key(), YUKI_ACP_STATE=str(work / "acp-unused"))
    device = dict(wrong, FIXTURE_DEVICE=token)
    opened = session(flags, device)
    check("session" in opened, "ACP session did not open")
    names = ["--url", "--token-env", "--entry-binding", "--state-dir"]
    file = "acp_adapter/cli.py"
    store = [(folder / "sessions.sqlite3").is_file(), (work / "acp-unused").exists()]
    prove("", "all four flags over a wrong environment", dict(opened=True, state=store),
          dict(opened=True, state=[True, False]), "20-L28", file, ["arg/yuki acp/" + n for n in names])

    def without(name):
        at = flags.index(name)
        return "session" in session(flags[:at] + flags[at + 2:], device)

    prove("", "flag removed, wrong environment value used", [without("--url"), without("--entry-binding")],
          [False, False], "21-L23", file, ["arg/yuki acp/--url", "arg/yuki acp/--entry-binding"])
    prove("", "named variable unset", session(flags, wrong), dict(exit=1), 22, file, ["arg/yuki acp/--token-env"])
    prove("", "adapter reopened on the same state directory",
          "session" in session(flags, device, "session/load", sessionId=opened["session"]), True, 27, file,
          ["arg/yuki acp/--state-dir"])
    env = dict(YUKI_CLIENT_URL=url, YUKI_CLIENT_TOKEN=token, YUKI_CLIENT_ENTRY_BINDING=binding,
               YUKI_ACP_STATE=str(inherited))
    first = session([], env)
    again = "session" in session([], env, "session/load", sessionId=first.get("session", ""))
    prove("", "no flags, all values from the environment, then reopened",
          dict(opened="session" in first, state=(inherited / "sessions.sqlite3").is_file(), reopened=again),
          dict(opened=True, state=True, reopened=True), "21-L27", file,
          ["input/" + n for n in ("YUKI_ACP_STATE", "YUKI_CLIENT_URL", "YUKI_CLIENT_TOKEN", "YUKI_CLIENT_ENTRY_BINDING")])


def connector_items(ledger, commands, host, person, url, work):
    where = "ext:" + AGENT_SOURCE + "/yuki_agent_connector/"
    refs = "packages/yuki-agent-connector/src/yuki_agent_connector/cli.py#L"

    def prove(items, given, actual, expected, line, scope):
        for item in items:
            ledger.prove(item, given=given, candidate=where + "cli.py", actual=actual, expected=expected, scope=scope,
                         upstream=[refs + str(line)])

    def issue():
        return host.op("personal", "issue", person, key(), "connector")["code"]

    def options(data):
        return ["--data-dir", data, "--config", data / "config.json"]

    data = work / "connector-env"
    pair = ["pair", "--url", url, "--label", "fixture"]
    with ledger.group("connector pairing code"):
        done = commands.call(AGENT, *options(data), *pair, env=dict(YUKI_CONNECTOR_CODE=issue()))
        check(done.returncode == 0, "pairing from YUKI_CONNECTOR_CODE failed")
        saved = (data / "config.json").read_bytes()
        repeated = commands.call(AGENT, *options(data), *pair, env=dict(YUKI_CONNECTOR_CODE=issue()))
        other = work / "connector-stdin"
        piped = commands.call(AGENT, *options(other), *pair, "--code-stdin", stdin=issue() + "\n",
                              env=dict(YUKI_CONNECTOR_CODE="wrong-code"))
        prove(["input/YUKI_CONNECTOR_CODE"], ["environment", "repeat on a paired directory", "stdin over environment"],
              [done.returncode, repeated.returncode, (data / "config.json").read_bytes() == saved, piped.returncode],
              [0, 1, True, 0], 234, "packaged Connector against the candidate Host, interactive prompt not run")
    if not (data / "config.json").exists():
        return
    path = data / "config.json"
    with ledger.group("connector access"):
        done = commands.call(AGENT, *options(data), "full-access", "--enabled", "true", "--json")
        value = [json.loads(done.stdout), json.loads(path.read_bytes())["full_access"]]
        check(commands.call(AGENT, *options(data), "full-access", "--enabled", "false").returncode == 0, "access reset")
        prove(["arg/yuki-agent-connector full-access/--enabled/true"], "true", value, [{"full_access": True}, True], 67,
              "local setting saved, no agent started, switched off again")

    ids = [key(), key()]
    for identity in ids:
        done = commands.call(AGENT, *options(data), "instance", "add", "--id", identity, "--driver", "codex",
                             "--label", "fixture", "--command", "/bin/false", "--cwd", data)
        check(done.returncode == 0, "fixture instance")

    def inspect(upstream, *args):
        done = commands.call(AGENT, *options(data), *args, upstream=upstream, timeout=100)
        return dict(exit=done.returncode, output=json.loads(done.stdout))

    refusal = "refusal path only: the native executable is /bin/false, no agent handshake was available"
    with ledger.group("connector doctor"):
        every, one = inspect(False, "doctor"), inspect(False, "doctor", "--instance", ids[1])
        check([row["id"] for row in every["output"]] == ids and [row["id"] for row in one["output"]] == ids[1:]
              and not any(row["available"] for row in every["output"]), "doctor selected the wrong instance")
        prove(["cli/yuki-agent-connector doctor"], "two unavailable instances", every, inspect(True, "doctor"), 61, refusal)
        prove(["arg/yuki-agent-connector doctor/--instance"], "second instance", one,
              inspect(True, "doctor", "--instance", ids[1]), 64, refusal)
    with ledger.group("connector diagnose"):
        known, unknown = [inspect(False, "diagnose", "--instance", name) for name in (ids[0], key())]
        check(known["output"]["id"] == ids[0] and known["output"]["available"] is False and unknown["exit"] == 1,
              "diagnose result")
        expected = [inspect(True, "diagnose", "--instance", name) for name in (ids[0], key())]
        prove(["cli/yuki-agent-connector diagnose", "arg/yuki-agent-connector diagnose/--instance"],
              ["unavailable instance", "unknown instance"], [known, unknown], expected, 76, refusal)
    with ledger.group("connector desktop run"):
        def desktop(upstream):
            with subprocess.Popen(commands.argv(AGENT, *options(data), "run", "--desktop-stdin", upstream=upstream),
                                  cwd=work, env=dict(PATH=os.defpath, HOME=str(work), LANG="C.UTF-8",
                                                     TMPDIR=os.environ["TMPDIR"]),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                try:
                    check(select.select([process.stdout], [], [], 30)[0], "no state line for Desktop")
                    line = json.loads(process.stdout.readline())
                    alive = process.poll() is None
                    process.stdin.close()
                    return dict(first_line=sorted(line), running=alive, exit=process.wait(timeout=30))
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()

        actual = desktop(False)
        check(actual["running"] and actual["exit"] == 0, "Desktop-owned run did not stop with its stdin")
        prove(["cli/yuki-agent-connector run", "arg/yuki-agent-connector run/--desktop-stdin"],
              "stdin closed after the first state line", actual, desktop(True), 78,
              "paired Connector process, both agent instances unavailable")
    with ledger.group("connector service"):
        tools = work / "service-tools"
        tools.mkdir()
        (tools / "systemctl").write_text(f"#!{sys.executable}\nimport json,os,sys\n"
                                         "open(os.environ['RECORD'],'a').write(json.dumps(sys.argv[1:])+'\\n')\n")
        (tools / "systemctl").chmod(0o755)
        name = "yuki-agent-connector-" + sha(str(data.resolve()).encode())[:12]
        unit = work / f"service-home/.config/systemd/user/{name}.service"
        unit.parent.mkdir(parents=True)

        def lifecycle(upstream):
            result = {}
            log = work / f"systemctl-{upstream}.jsonl"
            for operation in ("install", "start", "status", "stop", "uninstall"):
                log.write_text("")
                done = commands.call(AGENT, *options(data), "service", operation, upstream=upstream,
                                     env=dict(PATH=f"{tools}:{os.defpath}", HOME=str(work / "service-home"),
                                              RECORD=str(log)))
                text = unit.read_text() if unit.exists() else ""
                result[operation] = dict(exit=done.returncode, unit=sha(text.encode()) if text else None,
                                         runs='"run"' in text and "Restart=on-failure" in text,
                                         calls=[json.loads(row) for row in log.read_text().splitlines()])
            return result

        actual, expected = lifecycle(False), lifecycle(True)
        literal = dict(install=[["daemon-reload"], ["enable", name]], start=[["start", name]],
                       status=[["status", name, "--no-pager"]], stop=[["stop", name]],
                       uninstall=[["stop", name], ["disable", name], ["daemon-reload"]])
        check(actual["install"]["runs"] and actual["uninstall"]["unit"] is None, "unit file lifecycle")
        for operation, calls in literal.items():
            check(actual[operation]["calls"] == [["--user", *row] for row in calls], "systemctl calls " + operation)
            prove(["cli/yuki-agent-connector service", "arg/yuki-agent-connector service/operation",
                   "arg/yuki-agent-connector service/operation/" + operation], operation, actual[operation],
                  expected[operation], 84, "Linux user unit with a recording systemctl, no macOS or Windows service")


# ---- what the candidate does not have -------------------------------------------------------

def initialize_items(ledger, commands, yuki, interfaces):
    """Use a fresh, stopped Host. Check the persisted character independently of the CLI output."""
    folder = commands.work / "initialize"
    folder.mkdir()
    data = folder / "data"
    env = dict(YUKI_CORE_BIN=str(yuki), YUKI_CORE_DATA=str(data))

    def initialize(*args):
        done = commands.call("yuki", "init-db", *args, env=env, cwd=folder)
        check(done.returncode == 0, "init-db failed in the isolated deployment")
        return done.stdout

    spec = interfaces["commands"]["yuki init-db"]
    candidate = ["ext:plugins/client/python/yuki/deployment_cli.py", "core:src/main.rs",
                 "core:src/operator/domain/character.rs"]
    output = initialize()
    database = data / "core.sqlite"
    check(not output.strip() and database.is_file() and (data / "yuki.toml").is_file(),
          "bare init-db must initialize an empty directory silently")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        check(db.execute("PRAGMA quick_check").fetchall() == [("ok",)] and
              db.execute("SELECT count(*) FROM core_meta").fetchone() is not None, "unusable initialized database")
    ledger.prove("cli/yuki init-db", given="empty directory", candidate=candidate,
                 actual=dict(stdout=output.decode(), database="ok"), expected=dict(stdout="", database="ok"),
                 scope="Python CLI and Rust Host create a readable migrated SQLite store", upstream=[spec["source"]])

    first = json.loads(initialize("--character-name", "小雪"))
    second = json.loads(initialize("--character-name", "另一個"))
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        stored = json.loads(db.execute("SELECT value FROM core_meta WHERE key='character-profile'").fetchone()[0])
    fields = ("id", "display_name", "revision", "avatar_revision")
    check(first == second == {name: stored[name] for name in fields} and first["id"]
          and first["display_name"] == "小雪", "init-db did not preserve the original character")
    ledger.prove("arg/yuki init-db/--character-name", given=["小雪", "另一個"], candidate=candidate,
                 actual=[first["display_name"], second["display_name"], stored["display_name"]],
                 expected=["小雪"] * 3, scope="first assignment, second invocation and durable profile agree",
                 upstream=[spec["source"], spec["arguments"][0]["source"]])


def command_items(ledger, commands, yuki, interfaces):
    """Probe parser paths without executing management operations. Help alone is never acceptance."""
    folder = commands.work / "commands"
    folder.mkdir()
    present = {"yuki client", "yuki acp", "yuki render-snowluma-config", "yuki setup", "yuki init-db"}
    wanted = {name: spec for name, spec in interfaces["commands"].items()
              if name.startswith("yuki ") and not any(name == p or name.startswith(p + " ") for p in present)}

    def attempt(name):
        words = [*name.split()[1:], "--help"]
        python = commands.call("yuki", *words, cwd=folder)
        rust = run([yuki, *words], cwd=folder)
        return dict(python=dict(exit=python.returncode, unknown=b"invalid choice" in python.stderr,
                                help=b"usage:" in python.stdout.lower()),
                    rust=dict(exit=rust.returncode, unknown=b"unrecognized subcommand" in rust.stderr,
                              help=b"usage:" in rust.stdout.lower()))

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(zip(wanted, pool.map(attempt, wanted)))
    refused = dict(exit=2, unknown=True, help=False)
    recognized = dict(exit=0, unknown=False, help=True)
    for name, result in results.items():
        check(all(value in (refused, recognized) for value in result.values()), "unexpected CLI probe: " + name)
        spec = wanted[name]
        entries = ["cli/" + name] if spec["leaf"] else []
        entries += [item for item in ledger.items if item.startswith("arg/" + name + "/")]
        programs = [program for program, value in result.items() if value == recognized]
        for item in entries:
            if programs:
                ledger.pend(item, f"{name} recognized by {', '.join(programs)}; behavior not exercised")
            else:
                ledger.lack(item, given=name + " --help", actual=result, expected="command accepted",
                            upstream=[spec["source"]], candidate=["ext:plugins/client/python/yuki/__main__.py",
                            "core:src/main.rs"], reason=f"neither candidate yuki parser recognizes {name}")

    # The Python entry point delegates these actions to yuki-setup. The bare Rust Host's
    # snowluma-only parser cannot establish which of them the deployment program implements.
    actions = {"configure", "validate", "apply-pending", "verify", "environment-check", "desktop-configure",
               "desktop-pair", "provider-presets", "platforms-migrate"}
    setup = "arg/yuki setup/"
    for action in sorted(actions):
        # Pin an absent executable inside the empty probe directory: no setup action can run.
        done = commands.call("yuki", "setup", action, "--help", cwd=folder,
                             env={"YUKI_SETUP_BIN": str(folder / "unbuilt-yuki-setup")})
        check(done.returncode == 1 and b"unbuilt-yuki-setup" in done.stderr,
              "setup delegation not observed for " + action)
        ledger.pend(setup + "setup_action/" + action, "forwarded to yuki-setup; action not exercised")
    for suffix in ("setup_action", "--no-color", "--health-url", "--timeout", "--json", "--network", "--url"):
        ledger.pend(setup + suffix, "deployment setup program not exercised for this option")
    ledger.pend("cli/yuki setup", "only the snowluma action was exercised")


PROFILE_ALIASES = {"LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_REASONING_EFFORT", "LLM_FLASH_BASE_URL",
                   "LLM_FLASH_MODEL", "LLM_FLASH_API_KEY"}


def absent_readers(ledger, root, interfaces, review, compose_names):
    """A setting nobody reads cannot take effect. Presence of a reader proves nothing."""
    text = {}
    places = [("host/src", "core:src"), ("ext/plugins", "ext:plugins"), ("ext/packages", "ext:packages"),
              ("ext/tools", "ext:tools"), ("ext/connector", "ext:connector"), ("ext/deploy", "ext:deploy")]
    for folder, label in places:
        for path in sorted((root / folder).rglob("*")):
            relative = path.relative_to(root / folder)
            if path.is_file() and path.suffix in {".rs", ".py", ".sh", ".toml", ".json"} and "tests" not in relative.parts:
                text[f"{label}/{relative}"] = path.read_text(errors="replace")
    check(len(text) > 100 and "ext:plugins/memory-maintenance/python/workflow.py" in text,
          "candidate sources missing")
    for item in ledger.items:
        kind, _, name = item.partition("/")
        if kind != "env" or name in compose_names or name == "TAVILY_API_KEY":
            continue
        found = [f"{path}:{body[:match.start()].count(chr(10)) + 1}" for path, body in text.items()
                 if (match := re.search(rf"\b{name}\b", body))]
        # A model profile may name any variable in its *_env fields, so no scan can rule these out.
        if found or name in PROFILE_ALIASES:
            ledger.pend(item, "a candidate reader exists but was not exercised: " + ", ".join(found[:3] or
                        ["model profile api_key_env"]))
            continue
        ledger.lack(item, given=name, actual="no reader in candidate sources", expected="setting takes effect",
                    candidate=["core:src/config.rs", f"{len(text)} non-test source files scanned"],
                    upstream=review.get(item, []), reason="no candidate program reads this environment variable, "
                    "an equivalent under another name was not looked for")


def template_items(ledger, installed, release, interfaces):
    ours, theirs = [template((folder / ".env.example").read_text()) for folder in (installed, release)]
    for item in ledger.items:
        kind, _, name = item.partition("/")
        spec = interfaces["settings"].get(name, {})
        if kind != "env" or "template_line" not in spec or name == "TAVILY_API_KEY":
            continue
        ledger.prove(item, given=".env.example entry", candidate="bundle:.env.example", actual=ours.get(name),
                     expected=theirs[name], consumer=False, scope="template line only",
                     upstream=[f".env.example#L{spec['template_line']}"])


def scenarios(root, source, lease):
    import driver
    sys.path[:0] = [str(root / "ext/ci/v4"), str(root / "ext/ci")]
    from assembled_backend import Candidate

    pin = json.loads((root / "deploy-source.json").read_bytes())
    check(pin["candidate"]["EXT"] == source["extension"]["commit"] and pin["candidate"]["CORE"] == source["host_commit"]
          and pin["upstream"] == driver.YUKI, "mixed deployment candidate")
    for name, digest in pin.pop("files").items():
        check(sha((root / name).read_bytes()) == digest, "changed input " + name)
    pin.update(image=os.environ["YUKI_WIN_IMAGE"], snapshot=os.environ["YUKI_SOURCE_SNAPSHOT_SHA256"],
               driver_sha256=sha(Path(__file__).read_bytes()), items_sha256=sha((root / "items.json").read_bytes()))
    public, interfaces, supplemental, review = [json.loads((root / "audit" / name).read_bytes()) for name in AUDIT]
    check({public["commit"], interfaces["commit"], review["commit"]} == {driver.YUKI}, "wrong contract baseline")
    selected = json.loads((root / "items.json").read_bytes())
    items = {item: owner for owners in selected.values() for owner, rows in owners.items() for item in rows}
    check(items and items.keys() <= review["items"].keys(), "unknown acceptance item")

    def guard():
        check(lease.still_held(), "lost deployment lease")

    ledger = Ledger(items, guard)
    # The offline queue puts its registry in /tmp/yuki/work/.cargo. Leave Cargo untouched then.
    if not (root / ".cargo/config.toml").is_file():
        (Path(os.environ["CARGO_HOME"]) / "config.toml").write_text(
            '[source.crates-io]\nreplace-with = "rsproxy-sparse"\n[source.rsproxy-sparse]\n'
            'registry = "sparse+https://rsproxy.cn/index/"\n')
    driver.build_host(root, source["host_commit"])
    pin["host_sha256"] = os.environ["YUKI_HOST_SHA256"]
    guard()
    compose_names = set().union(*(names(row["text"]) for row in sites(root / "release")))
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        work = Path(tmp).resolve()
        installed, destination = bundle_items(ledger, root, work, public)
        dockerfile = (root / "core-extra/deploy/core.Dockerfile").read_text()
        check("ln -s /usr/local/bin/yuki-core /usr/local/bin/yuki\n" in dockerfile, "installed command name changed")
        (work / "bin").mkdir()
        yuki = work / "bin/yuki"
        yuki.symlink_to(os.environ["YUKI_HOST_BINARY"])
        with ledger.group("template"):
            template_items(ledger, installed, root / "release", interfaces)
        with ledger.group("compose"):
            wanted = {item.split("/", 1)[1] for item in items if item.startswith(("compose/", "env/"))}
            ours, theirs = compose_items(ledger, installed, root / "release", wanted)
            manager_items(ledger, root, ours, theirs)
        with ledger.group("installer"):
            installer_items(ledger, installed, destination, root / "release", work)
        host = Candidate(work)
        with ledger.group("gateway"):
            gateway_items(ledger, root, yuki, installed, work, host)
        environment_items(ledger, root, yuki, work)
        commands = Commands(root, work)
        with ledger.group("http environment"):
            http_items(ledger, root, commands, work)
        with ledger.group("init-db"):
            initialize_items(ledger, commands, yuki, interfaces)
        with ledger.group("command paths"):
            command_items(ledger, commands, yuki, interfaces)
        with ledger.group("absent readers"):
            absent_readers(ledger, root, interfaces, review["items"], compose_names)
        with ledger.group("host"):
            person = key()
            with host.running():
                host.op("person", "create", person)
                url = f"http://127.0.0.1:{host.port}"
                with ledger.group("client"):
                    client_items(ledger, commands, host, person, url, work)
                connector_items(ledger, commands, host, person, url, work)
        with ledger.group("bot entry"):
            bot_entry(ledger, root, host)
        for name, reader in (("YUKI_RUNTIME_UID", "tools/yuki-setup/src/deploy.rs"),
                             ("YUKI_CONTROL_CREDENTIAL", "plugins/client/python/yuki/admin_api/client.py"),
                             ("YUKI_CONTROL_OPERATOR_TOKEN", "tools/yuki-setup/src/deploy.rs")):
            ledger.pend("input/" + name, f"ext:{reader} input behavior not exercised")
    guard()
    check(sha(Path(os.environ["YUKI_HOST_BINARY"]).read_bytes()) == pin["host_sha256"], "Host changed during checks")
    records = {}
    for item, owner in items.items():
        status, reason = ledger.verdict(item)
        records.setdefault(item.split("/", 1)[0], {})[item] = dict(
            id=item, owner=owner, status=status, reason=reason, contract=supplemental.get(item, {}).get("check"),
            upstream_refs=review["items"][item], proofs=ledger.proofs[item])
    results, counts = {}, {}
    for kind, rows in records.items():
        path = f"deploy/{kind}.json"
        digest = emit(OUT / path, dict(**pin, records=rows))
        counts[kind] = {}
        for item, row in rows.items():
            counts[kind][row["status"]] = counts[kind].get(row["status"], 0) + 1
            if row["status"] in ("passed", "retirement_verified"):
                results[item] = dict(owner=row["owner"], status=row["status"], file=path, sha256=digest,
                                     candidate=pin["candidate"], upstream=pin["upstream"],
                                     scope=sorted({proof["scope"] for proof in row["proofs"] if proof["consumer"]}))
    left = {status: {item: row["reason"] for rows in records.values() for item, row in rows.items()
                     if row["status"] == status} for status in ("gap", "pending", "failed")}
    broken = bool(ledger.failures or left["failed"])
    emit(OUT / "deploy-summary.json", dict(**pin, counts=counts, verified=len(results), total=len(items),
         failures=ledger.failures, **left, status="FAILED" if broken else
         "PREPARATION_ONLY" if left["gap"] or left["pending"] else "PASS"))
    emit(OUT / "deploy-results.json", dict(**pin, results=results))
    print("deployment items", json.dumps(counts, sort_keys=True), flush=True)
    check(not broken, "one or more deployment checks failed")
    check(source["preparation"] or len(results) == len(items), "incomplete deployment acceptance")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        import driver
        driver.scenarios = scenarios
        sys.exit(driver.guest(sys.argv[2]))
    sys.exit(launch())
