"""Phase 0 Rust profiles and prepared-build reuse: CI builds with the taskbook's profiles in a
controlled environment, a prepared build is reused only under an identical build key that covers
every compiler input, a binary is the one cargo reported with the bytes it had then, a card answers
for the assertions ci/assertions.json requires of it on a shared build, expired build generations are
emptied under cargo's own locks and never through a link, and the footprint card measures its cold and
warm prepare stage by stage, with the warning-line reclaim, in every run that verifies it."""

import argparse
import ast
import contextlib
import fnmatch
import hashlib
import importlib.util
import json
import os
import platform
import re
import runpy
import shutil
import stat
import subprocess
import sys
import threading
import time
import tomllib
import types
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.harness import CaseFailure

# check.py's required Rust cleanup-boundary tests, which a fixture toolchain reports as passed.
REQUIRED = ("r01_cancel_rollback_failure_keeps_writer_until_physical_close",
            "r01_unknown_close_stops_new_writers_while_reader_works",
            "root_commit_hints_exclude_savepoint_release_and_rollback")
# The taskbook's minimum build key (§5.4): source tree hash and dirty state, Cargo.lock, rustc's
# full version, target triple, features, profile, RUSTFLAGS, build-script inputs, SDK source hash.
KEY_FIELDS = {"source_tree_sha256", "source_dirty", "cargo_lock_sha256", "rustc", "target", "features", "profile",
              "rustflags", "build_script_inputs_sha256", "sdk_source_sha256"}
# What else cargo and the native toolchain read that changes their output.
COMPILER_INPUTS = {"native_toolchain_sha256", "cargo_config_sha256"}
COMPILES = ("clippy", "test", "build")
EXE = ".exe" if os.name == "nt" else ""
TRIPLE = "x86_64-unknown-linux-gnu"  # an explicit target, never the fixture toolchain's host
NATIVE = "aarch64-apple-darwin"  # the fixture toolchain's host, named outright as an explicit target
FIXTURE_ASSERTIONS = ["fixture assertion one", "fixture assertion two",
                      "the fixture owner starts the service binary cargo reported"]
PLATFORMS = ("linux-aarch64", "linux-x86_64", "macos", "windows")  # Linux by its architecture
LOCKS = [".cargo-artifact-lock", ".cargo-build-lock", ".cargo-lock"]  # cargo 1.96's, by name
# Every hit of `grep -rn "target/debug\|/debug/" ci bench tests` that never names the yuki-core binary.
DEBUG_PATHS = {
    "tests/cases/CORE-059.py": "fixture build trees the inventory sorts",
    "tests/cases/CORE-060.py": "fixture build trees the cleaner sorts",
    "tests/cases/CORE-032.py": "an external SDK consumer crate's own dev build",
    "tests/harness/control_sdk.py": "an external SDK consumer crate's own dev build",
    "tests/harness/handshake.py": "the installed SDK peer crate's own dev build",
    "ci/consume-ext015.py": "a witness pinned to a snapshot whose harness reads that folder",
    "ci/assertions.json": "the names of required checks, one saying where the EXT-031 witness's harness looks",
}

# A stand-in for cargo and rustc that answers as they do, writes what a build would leave in
# CARGO_TARGET_DIR, and logs each call. fake.json beside it sets the toolchain's commit and host,
# the tests a test run reports, a delay per call, litter, and faults. Like cargo, it judges a local
# package fresh by its fingerprint alone, never by its source's content, and honours the target a
# configuration names.
FAKE_TOOL = r'''
import hashlib, json, os, shutil, sys, time, tomllib
from pathlib import Path
here = Path(__file__).resolve().parent
config = json.loads((here / "fake.json").read_text(encoding="utf-8"))
tool, args = sys.argv[1], sys.argv[2:]
with open(here / "calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps([tool, *args]) + "\n")
time.sleep(config.get("delay", 0))
if config.get("litter") and os.environ.get("YUKI_E2E_OUTPUT"):
    litter = Path(os.environ["YUKI_E2E_OUTPUT"])
    litter.mkdir(parents=True, exist_ok=True)
    (litter / ("left-" + str(time.time_ns()))).write_bytes(b"x" * 64)
exe = ".exe" if os.name == "nt" else ""
selected = Path("rustc-commit")  # the toolchain a checkout selects for its own directory, as rustup does
commit = selected.read_text(encoding="utf-8").strip() if selected.is_file() else config["commit"]
if tool == "rustc":
    line = "rustc 1.96.0 (" + commit[:9] + " 2026-05-25)"
    if "-vV" in args:
        line += ("\nbinary: rustc\ncommit-hash: " + commit + "\ncommit-date: 2026-05-25\nhost: "
                 + config["host"] + "\nrelease: 1.96.0\nLLVM version: 22.1.2")
    print(line)
    sys.exit(0)
if args[:1] in (["--version"], ["-V"]):
    print("cargo 1.96.0 (fixture 2026-05-25)")
    sys.exit(0)
if args[0] in ("fmt", "fetch"):
    sys.exit(0)
if args[0] == "metadata":
    print(json.dumps({"packages": [{"name": "yuki-core", "source": None},
                                   {"name": "serde", "source": "registry+https://github.com/rust-lang/crates.io-index"}]}))
    sys.exit(0)


def configured(key):
    for path in (Path(".cargo/config.toml"), Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo") / "config.toml"):
        if path.is_file():
            value = tomllib.loads(path.read_text(encoding="utf-8")).get("build", {}).get(key)
            if value is not None:
                return value
    return None


target = Path(os.environ.get("CARGO_TARGET_DIR") or "target")
profile = "release" if "--release" in args else args[args.index("--profile") + 1] if "--profile" in args else "dev"
name = {"dev": "debug", "test": "debug"}.get(profile, profile)
triple = args[args.index("--target") + 1] if "--target" in args else configured("target")
folder = target / triple / name if triple else target / name
for place in {target / name, folder}:
    place.mkdir(parents=True, exist_ok=True)
    for lock in (".cargo-lock", ".cargo-build-lock"):
        if not (place / lock).exists():
            (place / lock).write_bytes(b"")
if args[0] == "clean":
    for package in [args[i + 1] for i, a in enumerate(args) if a == "-p"]:
        stem = package.replace("-", "_")
        for path in [folder / (package + exe), *folder.glob("deps/" + stem + "-*"), *folder.glob("deps/lib" + stem + "-*"),
                     *folder.glob(".fingerprint/" + package + "-*")]:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    sys.exit(0)
settings = ({"opt_level": "s", "debuginfo": 0, "debug_assertions": False, "overflow_checks": False}
            if profile == "release" else
            {"opt_level": "0", "debuginfo": 0, "debug_assertions": True, "overflow_checks": True})
version = commit.encode()
main = Path("src/main.rs")
source = b" " + hashlib.sha256(main.read_bytes()).hexdigest()[:12].encode() if main.is_file() else b""
(folder / "deps").mkdir(parents=True, exist_ok=True)
(folder / ".fingerprint/dep-fixture").mkdir(parents=True, exist_ok=True)
(folder / ".fingerprint/dep-fixture/stamp").write_bytes(version)
mark = folder / ".fingerprint/yuki-core-fixture"


def emit(kind, test, path, data):
    fresh = path.is_file() and (mark / path.name).is_file()
    if not fresh:
        path.write_bytes(data)
        mark.mkdir(parents=True, exist_ok=True)
        (mark / path.name).write_bytes(b"")
    print(json.dumps({"reason": "compiler-artifact", "package_id": "path+file:///fixture#yuki-core@0.1.0-dev",
                      "target": {"kind": kind, "name": "yuki-core"}, "profile": dict(settings, test=test),
                      "features": [], "filenames": [str(path)],
                      "executable": None if path.suffix == ".rmeta" else str(path), "fresh": fresh},
                     separators=(",", ":")))


harness = folder / "deps" / ("yuki_core-fixture" + exe)
if args[0] == "clippy":
    emit(["bin"], False, folder / "deps" / "libyuki_core-fixture.rmeta", b"metadata " + version + source)
    emit(["bin"], True, folder / "deps" / "libyuki_core-fixture-test.rmeta", b"test metadata " + version + source)
elif args[0] == "test":
    emit(["bin"], True, harness, b"test harness " + version + source)
    if "--no-run" not in args:
        if harness.read_bytes().startswith(b"stale harness"):  # cargo runs the harness it called fresh
            print("the old harness ran")
            sys.exit(101)
        for case in config["tests"]:
            print("test store::tests::" + case + " ... ok")
elif args[0] == "build":
    service = (harness.read_bytes() if "test-as-service" in config["faults"]
               else name.encode() + b" service " + version + source)  # each profile's binary its own bytes
    emit(["bin"], False, folder / ("yuki-core" + exe), service)
    if profile == "release" and "swap-service-during-release" in config["faults"]:
        ((target / triple / "ci") if triple else target / "ci").joinpath("yuki-core" + exe).write_bytes(
            b"test harness of another version")
print(json.dumps({"reason": "build-finished", "success": True}, separators=(",", ":")))
'''

# A stand-in for the docker CLI: docker.json beside it holds the endpoint of the current context (None
# when no daemon is reachable), the endpoints of other named contexts, and the display strings `docker
# system df` prints; a build records the names of the files in the context it was sent. Every call is
# logged with the variables that choose its daemon and builder.
FAKE_DOCKER = r'''
import io, json, os, sys, tarfile, time
from pathlib import Path
here = Path(__file__).resolve().parent
config = json.loads((here / "docker.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with open(here / "docker-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": args, "env": {name: os.environ.get(name) for name in
                                                ("DOCKER_HOST", "DOCKER_CONTEXT", "BUILDX_BUILDER")}}) + "\n")
if args[:2] == ["context", "inspect"]:
    named = [a for a in args[2:] if not a.startswith("-") and not a.startswith("{{")]
    name = named[0] if named else "default"
    endpoint = (config.get("contexts") or {}).get(name, config["endpoint"] if name == "default" else None)
    if endpoint is None:
        print("Cannot connect to the Docker daemon", file=sys.stderr)
        sys.exit(1)
    print(endpoint if "--format" in args else json.dumps([{"Name": name, "Endpoints": {"docker": {"Host": endpoint}}}]))
    sys.exit(0)
if args[:2] == ["system", "df"]:
    if config["df"] is None:
        print("Cannot connect to the Docker daemon", file=sys.stderr)
        sys.exit(1)
    for kind, size in config["df"].items():
        print(json.dumps({"Active": "1", "Reclaimable": "0B", "Size": size, "TotalCount": "1", "Type": kind}))
    sys.exit(0)
if args[:1] == ["build"]:
    with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())) as bundle:
        names = sorted(member.name for member in bundle.getmembers() if member.isfile())
    (here / "context.json").write_text(json.dumps(names), encoding="utf-8")
    time.sleep(0.3)
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    print("sha256:" + "f" * 64)
    sys.exit(0)
sys.exit(2)
'''


class FakeEngine:
    """A Docker Engine API on loopback that answers GET /system/df with the integers it is given, at
    any API version up to newest, as a daemon does, and records every path it was asked for."""

    def __init__(self):
        self.answer, self.newest, self.paths = None, "1.47", []
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                engine.paths.append(self.path)
                route = self.path.split("?")[0]
                asked = re.match(r"/v(\d+)\.(\d+)/", route)
                if asked and tuple(map(int, asked.groups())) > tuple(map(int, engine.newest.split("."))):
                    status, answer = 400, {"message": f"client version {'.'.join(asked.groups())} is too new. "
                                                      f"Maximum supported API version is {engine.newest}"}
                else:
                    ok = route.endswith("/system/df") and engine.answer is not None
                    status, answer = (200 if ok else 500), engine.answer
                body = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"tcp://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakePipe:
    """_winapi as a client sees a Docker Engine named pipe that takes a request and never answers: a
    read stays pending until it is cancelled. It records what was written, cancelled and closed."""
    GENERIC_READ, GENERIC_WRITE, OPEN_EXISTING, FILE_FLAG_OVERLAPPED, NULL = 0x80000000, 0x40000000, 3, 0x40000000, 0
    ERROR_IO_PENDING, ERROR_PIPE_BUSY, ERROR_BROKEN_PIPE, ERROR_MORE_DATA = 997, 231, 109, 234
    ERROR_OPERATION_ABORTED, WAIT_OBJECT_0, WAIT_TIMEOUT, INFINITE = 995, 0, 0x102, 0xFFFFFFFF

    class Overlapped:
        def __init__(self, pipe, done, data=b""):
            self.pipe, self.done, self.data, self.event = pipe, done, data, object()
            pipe.events[self.event] = self

        def cancel(self):
            self.pipe.cancelled.append(self)
            self.done = True

        def GetOverlappedResult(self, wait):
            aborted = self in self.pipe.cancelled
            return (0, self.pipe.ERROR_OPERATION_ABORTED) if aborted else (len(self.data), 0)

        def getbuffer(self):
            return self.data

    def __init__(self):
        self.events, self.written, self.cancelled, self.closed, self.opened = {}, [], [], [], []

    def CreateFile(self, name, access, share, security, disposition, flags, template):
        self.opened.append(name)
        return 7

    def WaitNamedPipe(self, name, milliseconds):
        pass

    def WriteFile(self, handle, data, overlapped=False):
        self.written.append(bytes(data))
        return self.Overlapped(self, True, bytes(data)), 0

    def ReadFile(self, handle, size, overlapped=False):
        return self.Overlapped(self, False), self.ERROR_IO_PENDING

    def WaitForMultipleObjects(self, events, wait_all, milliseconds):
        if all(self.events[event].done for event in events):
            return self.WAIT_OBJECT_0
        time.sleep(min(milliseconds, 30_000) / 1000)
        return self.WAIT_TIMEOUT

    def CloseHandle(self, handle):
        self.closed.append(handle)


# The case of a fixture Rust card: assertions of its own, one of them starting the service binary
# as a case's owner does, and the SQLite record check.py requires of every Rust card.
FIXTURE_CASE = '''
from tests.harness.cargo_target import cargo_binary


def run(ctx):
    ctx.check("fixture assertion one", True)
    ctx.check("fixture assertion two", True)
    ctx.check("the fixture owner starts the service binary cargo reported", cargo_binary(ctx.root).is_file())
    ctx.write("sqlite-build.json", {"sqlite_version": "3.0.0", "compile_options": [], "schema_version": 1})
    return {"fixture": True}
'''

# The case of a fixture card that builds no Rust: its own assertions only.
PLAIN_CASE = '''
def run(ctx):
    ctx.check("fixture assertion one", True)
    ctx.check("fixture assertion two", True)
    return {"fixture": True}
'''

# A native C compiler that answers --version, as cc does.
FAKE_CC = r'''
import sys
print("fixture cc 1.0 (another compiler)")
'''

# A cargo that takes its build directory's locks in cargo 1.96's order: the build lock, then, once
# told to go on, the artifact lock, waiting for it as cargo does. It reports how long it waited, holds
# both a moment, and exits, releasing them.
LOCK_ORDER_CARGO = r'''
import json, os, sys, time
folder = sys.argv[1]


def lock(name, wait):
    fd = os.open(os.path.join(folder, name), os.O_RDWR | os.O_CREAT)
    deadline = time.monotonic() + wait
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.02)


build = lock(".cargo-build-lock", 0)
print("build" if build is not None else "busy", flush=True)
if build is None or sys.stdin.readline().strip() != "go":
    sys.exit(0)
asked = time.monotonic()
artifact = lock(".cargo-artifact-lock", 30)
print(json.dumps({"artifact": artifact is not None, "waited": round(time.monotonic() - asked, 3)}), flush=True)
time.sleep(0.5)
'''

# Holds cargo's build-directory lock as a running cargo does, until its stdin closes.
LOCKER = r'''
import os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)
if os.name == "nt":
    import msvcrt
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.read()
'''

# A cargo that opens its build directory's lock file and waits for it, as cargo does while another
# holds it. Once it has the lock it reports what the directory held at that moment, and whether the
# file it locked is still the one at the lock's path; then it holds the lock until its stdin closes.
WAITER = r'''
import json, os, sys
path = sys.argv[1]
fd = os.open(path, os.O_RDWR)
print("opened", flush=True)
if os.name == "nt":
    import msvcrt
    while True:
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            break
        except OSError:
            continue
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX)
folder = os.path.dirname(path)
print(json.dumps({"listing": sorted(os.listdir(folder)) if os.path.isdir(folder) else None,
                  "same_file": os.path.exists(path) and os.path.samestat(os.fstat(fd), os.stat(path))}), flush=True)
sys.stdin.read()
'''

# A build script that keeps a real cargo build running until the case lets it finish.
LOCKING_BUILD = '''fn main() {
    let here = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("..");
    std::fs::write(here.join("started"), b"").unwrap();
    for _ in 0..2400 {
        if here.join("go").exists() {
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    panic!("the case never let the build finish");
}
'''


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


def resolved(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def dir_link(path, target):
    """A link to the directory target at path: a symbolic link, or where Windows refuses one, a junction."""
    try:
        os.symlink(target, path, target_is_directory=True)
    except OSError:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path), str(target)], check=True, capture_output=True)


def portable_tree(budget, value):
    if isinstance(value, dict):
        return {portable_tree(budget, k): portable_tree(budget, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [portable_tree(budget, v) for v in value]
    return budget.portable(value) if isinstance(value, str) else value


def private_paths(value, places):
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in private_paths(k, places) + private_paths(v, places)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in private_paths(v, places)]
    return [value] if isinstance(value, str) and any(place in value for place in places) else []


def each(ctx, groups, portable):
    """Run every group to its end or its first failing check, so one run shows each group that fails.
    Returns "group: check" for each that failed, paths written by portable()."""
    failed = []
    for name, group in groups:
        try:
            group()
        except CaseFailure as failure:
            failed.append(name + ": " + str(failure))
        except Exception as error:
            said = portable(f"{type(error).__name__}: {error}")
            failed.append(f"{name}: {said}")
            with contextlib.suppress(CaseFailure):
                ctx.check(f"{name} runs without {said}", False)
    return failed


def tree(path):
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*")) if path.exists() else None


# Fixture checkouts, toolchains and hosts ----------------------------------------------------

def registry_entry(names):
    """A card's entries in ci/assertions.json, as {platform: {name: count}}: names, a list every platform
    requires once each, or that mapping itself."""
    return names if isinstance(names, dict) else {platform: {name: 1 for name in names} for platform in PLATFORMS}


def common(platforms):
    """What every platform requires, each name at its fewest repeats: the entry for a platform without runs."""
    shared = set.intersection(*(set(counts) for counts in platforms.values()))
    return {name: min(counts[name] for counts in platforms.values()) for name in sorted(shared)}


def fixture_repo(ctx, path, cards, required=None, files=None):
    """A checkout check.py can run: the harness worker, a registry of fixture cards that build
    nothing themselves, Rust cards unless one says otherwise, the assertions ci/assertions.json
    requires of each (its case's own unless required names others), and the files a build key
    reads, plus files."""
    path = resolved(path)
    for name in ("tests/__init__.py", "tests/harness/__init__.py", "tests/harness/worker.py",
                 "tests/harness/network.py", "tests/harness/cargo_target.py"):
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ctx.root / name, path / name)
    lock = json.loads((ctx.root / "ci/checks.json").read_text(encoding="utf-8"))
    registry = {"format_version": 1, "python": lock["python"], "dependencies": [], "seed": 1,
                "clock": lock["clock"], "cards": {}}
    (path / "tests/cases").mkdir()
    own = {}
    for card, extra in cards.items():
        rust = extra.get("rust", True)
        (path / "tests/cases" / (card + ".py")).write_text(FIXTURE_CASE if rust else PLAIN_CASE, encoding="utf-8")
        own[card] = FIXTURE_ASSERTIONS if rust else FIXTURE_ASSERTIONS[:2]
        registry["cards"][card] = dict({"case": f"tests/cases/{card}.py", "artifact": "fixture.json",
                                        "timeout_seconds": 60, "builds": False, "rust": True,
                                        "capabilities": ["fixture"]}, **extra)
    (path / "ci").mkdir()
    (path / "ci/checks.json").write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
    entries = {card: registry_entry((required or {}).get(card, own[card])) for card in cards}
    (path / "ci/assertions.json").write_text(json.dumps({
        "format_version": 2, "cards": {card: common(entry) for card, entry in entries.items()},
        "platforms": entries}, indent=2) + "\n", encoding="utf-8")
    texts = {"Cargo.toml": '[package]\nname = "yuki-core"\nversion = "0.1.0-dev"\n',
             "Cargo.lock": "# fixture lock 1\n", "build.rs": "fn main() {}\n", "src/main.rs": "fn main() {}\n",
             "migrations/0001_fixture.sql": "SELECT 1;\n", "sdk/rust/src/lib.rs": "\n", **(files or {})}
    for name, text in texts.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    git(path, "init", "-q", "-b", "main")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "fixture")
    return path


def commit_change(repo, name, text):
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "commit", "-q", "-am", "change " + name)


def fake_toolchain(path, **config):
    """A directory holding fake cargo and rustc; configure() changes what they report."""
    tools = resolved(path)
    (tools / "fake_tool.py").write_text(FAKE_TOOL, encoding="utf-8")
    configure(tools, **dict({"commit": "a" * 40, "host": "aarch64-apple-darwin", "tests": list(REQUIRED),
                             "faults": []}, **config))
    for tool in ("cargo", "rustc"):
        wrapper(tools, tool, tools / "fake_tool.py", tool)
    return tools


def wrapper(folder, name, script, *arguments):
    """A program called name in folder that runs script with Python, as a native tool would be found."""
    if os.name == "nt":
        (folder / (name + ".cmd")).write_text(
            f'@"{sys.executable}" "{script}" {" ".join(arguments)} %*\r\n', encoding="utf-8")
    else:
        (folder / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" {" ".join(arguments)} "$@"\n',
                                   encoding="utf-8")
        (folder / name).chmod(0o755)


def configure(tools, **changes):
    path = tools / "fake.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    path.write_text(json.dumps(dict(config, **changes)), encoding="utf-8")


def calls(tools):
    path = tools / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def compiles(tools):
    """The fake cargo's compiling calls: clippy, test and build."""
    return [call[1:] for call in calls(tools) if call[0] == "cargo" and call[1] in COMPILES]


def cargo_home(target):
    """The fixture cargo home fixture_env gives the target at target."""
    return resolved(Path(target).parent / "cargo-home")


@contextlib.contextmanager
def fixture_env(ctx, tools, target):
    """check.py's environment for fixture cards: the fake toolchain first on the PATH, the fixture's
    own CARGO_TARGET_DIR and cargo home, and no K16 host or slot, so nothing reaches this host's
    target, cargo home or slot."""
    target = resolved(target)
    if not target.is_relative_to(Path(ctx.working).resolve()):
        raise CaseFailure("a fixture target outside the case's working directory")
    with mock.patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ.get("PATH", ""),
                                      "CARGO_TARGET_DIR": str(target), "CARGO_HOME": str(cargo_home(target))}):
        for name in ("YUKI_V4_HOST", "YUKI_V4_LEASE", "YUKI_RUST_BUILD"):
            os.environ.pop(name, None)
        yield target


def k16_host(ctx, base, warning=None):
    """A host of its own for the K16 guard: roots, policy and slot under base, with the real policy's H.
    warning, when given, is its warning line."""
    base = resolved(base)
    for name in ("controlled", "env", "lock"):
        (base / name).mkdir(exist_ok=True)
    roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(base / "controlled"), "env_root": str(base / "env")}},
        "repos": {}, "protected": [], "toolchains": [], "archive": str(base / "archive"), "lock": str(base / "lock")}}}
    policy = json.loads((ctx.root / "ci/v4/budget-policy.json").read_text(encoding="utf-8"))
    policy["lease"] = dict(policy["lease"], wait_seconds=60)
    policy["observation"] = dict(policy["observation"], interval_seconds=0.2)
    if warning is not None:
        policy["warning_bytes"] = warning
    (base / "roots.json").write_text(json.dumps(roots), encoding="utf-8")
    (base / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    return base


def k16_values(host, tools):
    return {"PATH": str(tools) + os.pathsep + os.environ.get("PATH", ""), "YUKI_V4_HOST": "fixture",
            "YUKI_V4_ROOTS_PATH": str(host / "roots.json"), "YUKI_V4_POLICY_PATH": str(host / "policy.json")}


@contextlib.contextmanager
def k16_env(budget, host, tools):
    """check.py's environment under a fixture host's K16 guard: its own roots, policy, slot and
    controlled environment, the fake toolchain first on the PATH, and an open-file probe that finds
    every path free, so the warning-line reclaim removes what it may."""
    free = lambda paths: {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}  # noqa: E731
    with mock.patch.dict(os.environ, k16_values(host, tools)), \
            mock.patch.object(budget.inventory, "default_probe", free):
        for name in ("YUKI_V4_LEASE", "YUKI_RUST_BUILD", "CARGO_TARGET_DIR", "CARGO_HOME"):
            os.environ.pop(name, None)
        yield


def card(check, repo, name, out, prepared=None):
    """A fixture card run by check.py's own run_card, as the suite runs one; returns its manifest."""
    with mock.patch.object(check, "ROOT", repo):
        check.run_card(argparse.Namespace(card=name, out=out, fault=None), prepared)
    return json.loads((out / "manifest.json").read_text(encoding="utf-8"))


def outcome(manifest):
    return {"status": manifest["status"], "failure": manifest.get("failure"),
            "assertions": [a["name"] for a in manifest.get("assertions", [])],
            "rust_checks_from": manifest.get("rust_checks_from"), "build_key_sha256": manifest.get("build_key_sha256")}


def refused(manifest, *words):
    return manifest["status"] == "failed" and all(word in (manifest.get("failure") or "") for word in words)


def verified(manifest):
    return manifest["status"] == "verified"


def owner_start(repo, record, target, profile="ci"):
    """What a case's owner does with the record of a build: "started", or the refusal's type."""
    from tests.harness.cargo_target import cargo_binary
    with mock.patch.dict(os.environ, {"YUKI_RUST_BUILD": str(record), "CARGO_TARGET_DIR": str(target)}):
        try:
            return "started" if cargo_binary(repo, profile).is_file() else "missing"
        except Exception as error:
            return type(error).__name__


@contextlib.contextmanager
def locked(path):
    """A process holding cargo's build-directory lock at path, as a running cargo does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c", LOCKER, str(path)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        if holder.stdout.readline().strip() != "locked":
            raise CaseFailure("the lock holder did not start")
        yield
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)


def generation_tree(folder, locks=(".cargo-lock",), stamp=None):
    """An expired build generation at folder: cargo's lock files, a fingerprint, an artifact and a stamp."""
    for relative in (*locks, ".fingerprint/old/stamp", "deps/old.rlib"):
        (folder / relative).parent.mkdir(parents=True, exist_ok=True)
        (folder / relative).write_text("old", encoding="utf-8")
    (folder / ".yuki-build-key.json").write_text(json.dumps(stamp or {"rustc": "another toolchain"}),
                                                 encoding="utf-8")


# Groups ----------------------------------------------------------------------------------

def environment_tests(ctx, check):
    """The CI environment whitelist sets the controlled target and cache roots, no incremental
    state and one build job, whatever the caller exported."""
    controlled = {name: str(ctx.working / "controlled" / name) for name in
                  ("CARGO_TARGET_DIR", "CARGO_HOME", "UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache", "TMPDIR")}
    with mock.patch.dict(os.environ, dict(controlled, CARGO_BUILD_JOBS="8", CARGO_INCREMENTAL="1",
                                          RUSTFLAGS="-C debuginfo=2")):
        env = check.clean_environment()
    found = {name: next((v for k, v in env.items() if k.upper() == name.upper()), None) for name in controlled}
    ctx.equal("the controlled target and cache roots reach the build", found, controlled)
    ctx.equal("CI keeps no incremental state whatever the caller set", env.get("CARGO_INCREMENTAL"), "0")
    ctx.check("a caller's RUSTFLAGS never reach a CI build", "RUSTFLAGS" not in env)
    ctx.equal("CI builds one crate at a time whatever the caller set",
              next((v for k, v in env.items() if k.upper() == "CARGO_BUILD_JOBS"), None), "1")


def profile_tests(ctx):
    """Cargo.toml carries the taskbook's §5.4 profiles exactly, read from the taskbook itself."""
    book = (ctx.root / "docs/taskbook/v4.1/Yuki-多語言重構總任務書-v4.1.md").read_text(encoding="utf-8")
    block = re.search(r"```toml\n(.*?)```", book.split("### 5.4", 1)[1], re.S).group(1)
    expected = tomllib.loads(block)["profile"]
    declared = tomllib.loads((ctx.root / "Cargo.toml").read_text(encoding="utf-8")).get("profile", {})
    ctx.equal("the dev and test profiles are the taskbook's", {k: declared.get(k) for k in ("dev", "test")},
              {k: expected[k] for k in ("dev", "test")})
    ctx.equal("the ci and release profiles are the taskbook's", {k: declared.get(k) for k in ("ci", "release")},
              {k: expected[k] for k in ("ci", "release")})
    ctx.equal("panic stays unwind in release", declared["release"].get("panic"), "unwind")
    return {"declared": declared, "taskbook": expected}


def schema_tests(ctx):
    """ci/v4/build-key.json names every field of the taskbook's minimum build key, and every other
    compiler input."""
    path = ctx.root / "ci/v4/build-key.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    ctx.check("the build-key schema names every field the taskbook requires", KEY_FIELDS <= set(schema["fields"]))
    ctx.equal("CI prepares with the ci profile", schema["profile"], "ci")
    ctx.check("a generation is named by what makes cargo write other files, never by the source",
              {"rustc", "target", "profile"} <= set(schema["generation_fields"])
              and not {"source_tree_sha256", "source_dirty"} & set(schema["generation_fields"]))
    ctx.check("the key and its generations cover the native toolchain and every cargo configuration",
              COMPILER_INPUTS <= set(schema["fields"]) and COMPILER_INPUTS <= set(schema["generation_fields"]))
    return {"schema": schema, "schema_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def policy_tests(ctx):
    """budget-policy.json holds no measured number: its source is pending, or names a measurement of each Phase 0
    owner, and its categories stay soft guidance."""
    policy = json.loads((ctx.root / "ci/v4/budget-policy.json").read_text(encoding="utf-8"))
    source = (ctx.root / policy["source"]).read_bytes()
    audit = json.loads(source)
    ctx.equal("the runtime policy is the audit policy it names", hashlib.sha256(source).hexdigest(),
              policy["source_sha256"])
    calibration = audit["calibration"]
    owners = {"CORE-061", "EXT-072", "EXT-073", "DESK-001"}
    ctx.check("calibration stays pending until CORE-061, EXT-072, EXT-073 and DESK-001 have all measured",
              set(calibration["owners"]) == owners
              and ((calibration["status"] == "pending" and calibration["measured_at"] is None)
                   or (calibration["status"] == "phase0_measured" and bool(calibration["measured_at"])
                       and owners == {ref["owner"] for ref in calibration["measurement_refs"]})))
    ctx.check("the runtime policy holds no measured number, only the audit's soft guidance",
              all(set(entry) == {"label", "soft_guidance_bytes"}
                  and entry["soft_guidance_bytes"] == audit["categories"][name]["soft_guidance_bytes"]
                  for name, entry in policy["categories"].items()))
    return {"status": calibration["status"], "owners": calibration["owners"]}


def migration_tests(ctx, base):
    """B9: no case, harness, benchmark or CI entry reads the yuki-core binary from the dev profile's
    directory, and none falls back to an old file: without this run's build record the binary is
    refused, though an old one sits where the profile would put it."""
    pattern = re.compile(r"""profile\s*=\s*["']debug["']|(cargo_binary|tested_contents)\([^)]*["']debug["']""")
    stale = sorted(f"{folder}/{p.name}" for folder in ("tests/cases", "tests/harness", "ci")
                   for p in (ctx.root / folder).glob("[!.]*.py") if pattern.search(p.read_text(encoding="utf-8")))
    ctx.equal("cases and tools find the binary in the ci profile's directory", stale, [])
    debug = re.compile(r"target/debug|/debug/")
    hits = set()
    for folder in ("ci", "bench", "tests"):
        for path in (ctx.root / folder).rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.name.startswith("._"):
                continue
            with contextlib.suppress(UnicodeDecodeError):
                if debug.search(path.read_text(encoding="utf-8")):
                    hits.add(path.relative_to(ctx.root).as_posix())
    hits.discard("tests/cases/CORE-061.py")  # this list itself
    ctx.equal("every entry that still names a debug folder is one that never runs the yuki-core binary",
              sorted(hits - set(DEBUG_PATHS)), [])
    target = resolved(base / "target")
    (target / "ci").mkdir()
    (target / "ci" / ("yuki-core" + EXE)).write_bytes(b"an old build")
    from tests.harness.cargo_target import cargo_binary
    with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(target)}):
        os.environ.pop("YUKI_RUST_BUILD", None)
        try:
            found = "started" if cargo_binary(base).is_file() else "missing"
        except Exception as error:
            found = type(error).__name__
    ctx.check("without this run's build record a case refuses the binary, though an old file sits where it was",
              found != "started")
    return {"debug_paths": DEBUG_PATHS, "without_a_record": found}


def invalidation_tests(ctx, check, base, evidence):
    """K00, B4 and S1: a prepared build is reused only under its own key. Each counterexample starts
    from the original fixture and changes one input cargo or the native toolchain reads: the source,
    Cargo.lock, the features, the toolchain, the target named outright with rustc -vV unchanged, the
    native SDK variables, the C compiler the PATH selects, the target or rustflags a cargo
    configuration sets, or a configuration file above the checkout."""
    results = evidence["invalidation"] = {}

    def variant(label, change=None, reuser="FIX-B", before=None, after=None, drop=()):
        folder = resolved(base / label.replace(" ", "-"))
        repo = fixture_repo(ctx, folder / "repo", {"FIX-A": {}, "FIX-B": {}, "FIX-F": {"features": ["fixture"]}})
        tools = fake_toolchain(folder / "tools")
        with fixture_env(ctx, tools, folder / "target"), mock.patch.dict(os.environ, before or {}):
            for name in drop:  # mock.patch.dict restores them
                os.environ.pop(name, None)
            anchor = card(check, repo, "FIX-A", folder / "anchor")
            if change:
                change(repo, tools, folder)
            with mock.patch.dict(os.environ, after or {}):
                reused = card(check, repo, reuser, folder / "reused", (folder / "anchor", anchor))
        results[label] = dict(outcome(reused), anchor=anchor["status"],
                              rustc_unchanged=(anchor.get("build_key") or {}).get("rustc") is not None
                              and (anchor.get("build_key") or {}).get("rustc") == (reused.get("build_key") or {}).get("rustc"))

    def config(where, text):
        def change(repo, tools, folder):
            place = cargo_home(folder / "target") if where == "home" else folder / ".cargo"
            place.mkdir(parents=True, exist_ok=True)
            (place / "config.toml").write_text(text, encoding="utf-8")
        return change

    variant("same key")
    variant("toolchain", lambda repo, tools, folder: configure(tools, commit="b" * 40))
    variant("target", config("home", f'[build]\ntarget = "{NATIVE}"\n'))
    variant("native C compiler", lambda repo, tools, folder: (
        (tools / "fake_cc.py").write_text(FAKE_CC, encoding="utf-8"), wrapper(tools, "cc", tools / "fake_cc.py")),
        drop=("CC", "CXX", "AR", "YUKI_MINGW_BIN"))
    variant("features", reuser="FIX-F")
    variant("lock", lambda repo, tools, folder: commit_change(repo, "Cargo.lock", "# fixture lock 2\n"))
    variant("source", lambda repo, tools, folder: commit_change(repo, "src/main.rs", "fn main() { println!(); }\n"))
    variant("native SDK", before={"INCLUDE": "C:/SDK-A/include", "LIB": "C:/SDK-A/lib"},
            after={"INCLUDE": "C:/SDK-B/include", "LIB": "C:/SDK-B/lib"})
    variant("cargo home target", config("home", f'[build]\ntarget = "{TRIPLE}"\n'))
    variant("cargo home rustflags", config("home", '[build]\nrustflags = ["-C", "debuginfo=2"]\n'))
    variant("configuration above the checkout", config("above", '[build]\nrustflags = ["-C", "opt-level=1"]\n'))

    folder = resolved(base / "checkout-toolchain")
    repo = fixture_repo(ctx, folder / "repo", {"FIX-A": {}}, files={".gitignore": "rustc-commit\n"})
    (repo / "rustc-commit").write_text("c" * 40, encoding="utf-8")
    tools = fake_toolchain(folder / "tools")
    with fixture_env(ctx, tools, folder / "target"):
        selected = card(check, repo, "FIX-A", folder / "anchor")
    results["checkout toolchain"] = {"status": selected["status"],
                                     "rustc": (selected.get("build_key") or {}).get("rustc")}

    ctx.check("the fixture anchors prepare their builds",
              all(r.get("anchor") == "verified" for r in results.values() if "anchor" in r))
    ctx.check("a card reuses a prepared build whose key is its own",
              results["same key"]["status"] == "verified" and results["same key"]["rust_checks_from"] == "FIX-A")
    ctx.equal("a Cargo.lock change refuses the prepared build", results["lock"]["status"], "failed")
    ctx.equal("a source change refuses the prepared build", results["source"]["status"], "failed")
    for change, field in (("toolchain", "rustc"), ("target", "target"), ("features", "features"),
                          ("native SDK", "native_toolchain"), ("cargo home target", "target"),
                          ("cargo home rustflags", "rustflags"), ("configuration above the checkout", "cargo_config"),
                          ("native C compiler", "native_tools")):
        ctx.check(f"a {change} change refuses the prepared build, naming {field}",
                  results[change]["status"] == "failed" and field in (results[change]["failure"] or ""))
    ctx.check("the native target named outright changes the key with rustc -vV held fixed",
              results["target"]["rustc_unchanged"] and "rustc" not in (results["target"]["failure"] or ""))
    ctx.check("another C compiler on the PATH changes the key with rustc -vV held fixed",
              results["native C compiler"]["rustc_unchanged"])
    ctx.check("the build key names the toolchain the checkout selects, asked where cargo runs",
              "c" * 40 in (results["checkout toolchain"]["rustc"] or ""))


def layout_tests(ctx, check, base, evidence):
    """B4: with a target a cargo configuration names, cargo builds into <target>/<profile>; the key,
    the cleaner and the binary a case runs all follow it."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        (cargo_home(target) / "config.toml").write_text(f'[build]\ntarget = "{TRIPLE}"\n', encoding="utf-8")
        stale = target / TRIPLE / "debug"
        generation_tree(stale)
        built = card(check, repo, "FIX-A", base / "built")
    service = ((built.get("binaries") or {}).get("service") or {}).get("path")
    evidence["explicit_target"] = {"outcome": outcome(built), "service": service, "stale_left": tree(stale),
                                   "key_target": (built.get("build_key") or {}).get("target")}
    ctx.check("a card builds for the target its cargo configuration names, and its case starts that service binary",
              verified(built) and service == f"{TRIPLE}/ci/yuki-core{EXE}")
    ctx.check("the build key names the target the configuration sets",
              TRIPLE in json.dumps((built.get("build_key") or {}).get("target")))
    ctx.equal("the cleaner finds an expired generation under <target>/<profile> and empties it", tree(stale),
              LOCKS)  # B1 (second review): the lock files cargo would open, made where missing


def config_scope_tests(ctx, check, base, evidence):
    """B4 (second review): a card refuses a cargo configuration in scope that includes other files or
    moves cargo's build or target directory, which the key cannot follow, before it builds; a card it
    accepts lists the configurations it read."""
    results = evidence["config_scope"] = {}
    for label, text in (("include", 'include = ["extra.toml"]\n'), ("build-dir", '[build]\nbuild-dir = "elsewhere"\n'),
                        ("target-dir", '[build]\ntarget-dir = "elsewhere"\n'), ("plain", '[build]\nrustflags = []\n')):
        folder = resolved(base / label)
        repo = fixture_repo(ctx, folder / "repo", {"FIX-A": {}})
        tools = fake_toolchain(folder / "tools")
        with fixture_env(ctx, tools, folder / "target") as target:
            (cargo_home(target) / "config.toml").write_text(text, encoding="utf-8")
            done = card(check, repo, "FIX-A", folder / "out")
            results[label] = dict(outcome(done), compiles=compiles(tools), configs=done.get("cargo_configs"))
    for label in ("include", "build-dir", "target-dir"):
        ctx.check(f"a cargo configuration that sets {label} is refused before the card builds",
                  results[label]["status"] == "failed" and label in (results[label]["failure"] or "")
                  and results[label]["compiles"] == [])
    ctx.check("a card lists the cargo configurations it read",
              results["plain"]["status"] == "verified" and "CARGO_HOME/config.toml" in (results["plain"]["configs"] or []))


def prepare_once_tests(ctx, check, suite, base, evidence):
    """K00: two identical cards in a row prepare once; the second runs its own assertions on the
    shared build and records the key it reused."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-B": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target-alone"):
        alone = card(check, repo, "FIX-A", base / "alone")
    one = compiles(tools)
    (tools / "calls.jsonl").unlink()
    with fixture_env(ctx, tools, base / "target-suite"), mock.patch.object(check, "ROOT", repo), \
            mock.patch.object(suite, "ROOT", repo):
        code = suite.run(base / "suite")
    both = compiles(tools)
    first, second = (json.loads((base / "suite" / c / "ci/manifest.json").read_text(encoding="utf-8"))
                     for c in ("FIX-A", "FIX-B"))
    evidence["prepare_once"] = {"compiles_alone": one, "compiles_in_suite": both, "suite_exit": code,
                                "first": outcome(first), "second": outcome(second)}
    ctx.check("a fixture card passes alone and compiles", alone["status"] == "verified" and one)
    ctx.equal("two identical cards in a row compile only once", both, one)
    ctx.check("the second card ran its own assertions on the shared build",
              code == 0 and second["status"] == "verified" and second["rust_checks_from"] == "FIX-A"
              and [a["name"] for a in second["assertions"]] == FIXTURE_ASSERTIONS)
    ctx.check("the second card records the build key it reused",
              bool(first.get("build_key_sha256")) and second.get("build_key_sha256") == first["build_key_sha256"])


def binary_tests(ctx, check, base, evidence):
    """K00 and B6: the service binary is the bin artifact cargo reported, hashed when cargo reported
    it. Other bytes at its path, a test executable or another harness version, built so, put there
    later in the same prepare or after it, are refused at reuse, at owner start and for release."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-B": {}, "FIX-R": {"release": True}})
    tools = fake_toolchain(base / "tools")
    owner = {}
    with fixture_env(ctx, tools, base / "target") as target:
        anchor = card(check, repo, "FIX-R", base / "anchor")
        record = base / "anchor/rust-build.json"
        owner["as built"] = owner_start(repo, record, target)
        harness = Path((base / "anchor/rust-test-executable.txt").read_text(encoding="utf-8").strip()).read_bytes()
        (target / "ci" / ("yuki-core" + EXE)).write_bytes(b"test harness of another version")
        swapped = card(check, repo, "FIX-B", base / "swapped", (base / "anchor", anchor))
        owner["service swapped"] = owner_start(repo, record, target)
        (target / "release" / ("yuki-core" + EXE)).write_bytes(harness)
        released = card(check, repo, "FIX-R", base / "release-swapped", (base / "anchor", anchor))
        owner["release swapped"] = owner_start(repo, record, target, "release")
    configure(tools, faults=["test-as-service"])
    with fixture_env(ctx, tools, base / "target-fault"):
        built = card(check, repo, "FIX-A", base / "fault")
    configure(tools, faults=["swap-service-during-release"])
    with fixture_env(ctx, tools, base / "target-late"):
        late = card(check, repo, "FIX-R", base / "late")
    evidence["binary_identity"] = {"owner": owner, "service_swapped_after_prepare": outcome(swapped),
                                   "release_swapped_after_prepare": outcome(released), "built_as_service": outcome(built),
                                   "swapped_during_a_later_stage": outcome(late)}
    ctx.check("the fixture anchor prepares its build and its owner starts the service binary",
              verified(anchor) and owner["as built"] == "started")
    ctx.check("another harness version put in the service binary's place fails the card that reuses the build",
              refused(swapped, "service"))
    ctx.check("and the owner refuses to start it", owner["service swapped"] != "started")
    ctx.check("a release binary with other bytes fails a release card that reuses the build, and its owner refuses it",
              refused(released, "release") and owner["release swapped"] != "started")
    ctx.check("a build whose service binary is the test executable fails", refused(built, "test executable"))
    ctx.check("another harness version put at the service binary's path after cargo reported it fails the prepare",
              refused(late, "service"))


def assertion_tests(ctx, check, base, evidence):
    """K00 and B3: a card answers for the assertions ci/assertions.json requires of it, apart from its
    case file, on a shared build or one it prepared itself: deleting one turns the card red, adding
    one stays legal. Each scenario starts from the original fixture."""
    results = evidence["deleted_assertion"] = {}

    def scenario(label, edit):
        folder = resolved(base / label.replace(" ", "-"))
        repo = fixture_repo(ctx, folder / "repo", {"FIX-A": {}, "FIX-B": {}})
        tools = fake_toolchain(folder / "tools")
        case = repo / "tests/cases/FIX-B.py"
        with fixture_env(ctx, tools, folder / "target"):
            anchor = card(check, repo, "FIX-A", folder / "anchor")
            shared = card(check, repo, "FIX-B", folder / "shared", (folder / "anchor", anchor))
            commit_change(repo, "tests/cases/FIX-B.py", edit(case.read_text(encoding="utf-8")))
            stale = card(check, repo, "FIX-B", folder / "stale", (folder / "anchor", anchor))
            again = card(check, repo, "FIX-A", folder / "anchor-2")
            reused = card(check, repo, "FIX-B", folder / "reused", (folder / "anchor-2", again))
            alone = card(check, repo, "FIX-B", folder / "alone")
        results[label] = {"shared": outcome(shared), "after_the_build_was_shared": outcome(stale),
                          "on_a_build_prepared_after_it": outcome(reused), "prepared_by_the_card": outcome(alone)}
        return shared, stale, reused, alone

    def without(*names):
        return lambda text: "".join(line for line in text.splitlines(keepends=True) if not any(n in line for n in names))

    def adding(text):
        return text.replace("    ctx.write(", '    ctx.check("fixture assertion three", True)\n    ctx.write(', 1)

    shared, stale, weaker, alone = scenario("one deleted", without('"fixture assertion two"'))
    _, _, added, added_alone = scenario("one added", adding)
    _, _, empty, _ = scenario("all deleted", without(*FIXTURE_ASSERTIONS))
    cards = json.loads((ctx.root / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    path = ctx.root / "ci/assertions.json"
    registry = json.loads(path.read_text(encoding="utf-8"))["cards"] if path.is_file() else {}
    ctx.check("a card on a shared build runs its own assertions",
              verified(shared) and len(shared["assertions"]) == len(FIXTURE_ASSERTIONS)
              and shared["rust_checks_from"] == "FIX-A")
    ctx.equal("deleting an assertion after the build was shared turns the card red", stale["status"], "failed")
    ctx.check("deleting a required assertion turns the card red on a build prepared after the deletion, naming it",
              refused(weaker, "fixture assertion two"))
    ctx.check("and on a build the card prepared itself", refused(alone, "fixture assertion two"))
    ctx.check("adding an assertion stays legal, shared or prepared here",
              verified(added) and verified(added_alone)
              and "fixture assertion three" in [a["name"] for a in added["assertions"]])
    ctx.check("a card left without assertions is red though its shared build is valid", refused(empty, "empty case"))
    ctx.check("ci/assertions.json requires assertions of every registered card, apart from its case",
              set(registry) == set(cards) and all(registry[c] for c in cards))


def platform_assertion_tests(ctx, check, budget, base, evidence):
    """B3 (second review): a card answers for the assertions its own platform's verified runs ran, each
    as often as they ran it, and only passed ones count; a platform with no verified run falls back
    to what the runs of every platform ran. A platform's own check, or one repeat of a check, is as
    required as any other."""
    from assertions import platform_of
    here = platform_of({"platform": platform.platform()})  # as check.py keys the run it records
    others = [p for p in PLATFORMS if p != here]
    counted = {here: {"repeated": 2, "this platform's own": 1},
               **{p: {"repeated": 1, "another platform's own": 1} for p in others}}
    fallback = {others[0]: {"repeated": 2, "everywhere": 1, "one platform's own": 1},
                others[1]: {"repeated": 3, "everywhere": 1}}
    results = evidence["platform_assertions"] = {}

    def scenario(label, required, *names):
        folder = resolved(base / label.replace(" ", "-"))
        case = "def run(ctx):\n" + "".join(f"    ctx.check({n!r}, True)\n" for n in names) + "    return {}\n"
        repo = fixture_repo(ctx, folder / "repo", {"FIX-P": {"rust": False}}, required={"FIX-P": required},
                            files={"tests/cases/FIX-P.py": case})
        done = card(check, repo, "FIX-P", folder / "out")
        results[label] = dict(outcome(done), required=done.get("required_assertions"))
        return done
    ran = scenario("as its runs ran them", counted, "repeated", "repeated", "this platform's own")
    repeat = scenario("one repeat dropped", counted, "repeated", "this platform's own")
    own = scenario("its own check dropped", counted, "repeated", "repeated")
    common = scenario("no run on this platform", fallback, "repeated", "repeated", "everywhere")
    short = scenario("no run on this platform, one repeat dropped", fallback, "repeated", "everywhere")
    ctx.check("a card that runs what its platform's runs ran, as often, verifies", verified(ran))
    ctx.check("one repeat of a required check fewer turns it red, naming the check",
              refused(repeat, "repeated") and "1 of 2" in (repeat.get("failure") or ""))
    ctx.check("a check only this platform's runs ran is required here", refused(own, "this platform's own"))
    ctx.check("a platform without runs answers for what every platform's runs ran, at the fewest repeats",
              verified(common) and refused(short, "repeated"))
    ctx.check("only a passed assertion answers for a required one",
              check.unanswered({"x": 1}, [{"name": "x", "passed": False}]) != []
              and check.unanswered({"x": 1}, [{"name": "x", "passed": True}]) == [])


def registry_tests(ctx, check):
    """B3 (second review): the registry this checkout commits keeps each platform's own checks and
    repeats, and records the runs it was derived from; Astra's counterexample, a Windows CORE-039 run
    without its Windows-only check or with one owner start fewer, is refused; and PR #158's checks
    are required of CORE-060 on the Mac."""
    registry = json.loads((ctx.root / "ci/assertions.json").read_text(encoding="utf-8"))
    cards = json.loads((ctx.root / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    entries, runs = registry.get("platforms", {}), registry.get("derived_from", {})

    def counted(counts):
        return isinstance(counts, dict) and counts and all(type(n) is int and n >= 1 for n in counts.values())
    ctx.check("every registered card names, by platform, how often each check ran, and the runs that said so",
              set(entries) == set(cards) and all(
                  isinstance(entries[c], dict) and entries[c] and set(entries[c]) <= set(PLATFORMS)
                  and all(counted(counts) and runs.get(c, {}).get(p) for p, counts in entries[c].items()) for c in entries))
    ctx.check("and, for a platform without runs, what every platform's runs ran, at the fewest repeats",
              set(registry.get("cards", {})) == set(cards)
              and all(registry["cards"][c] == common(entries[c]) for c in entries))
    windows = (entries.get("CORE-039") or {}).get("windows") or {}
    full = [{"name": name, "passed": True} for name, count in windows.items() for _ in range(count)]

    def without(name):
        left = list(full)
        with contextlib.suppress(ValueError):
            left.remove({"name": name, "passed": True})
        return left
    ctx.check("a Windows CORE-039 run with every check Windows requires is answered in full",
              bool(full) and check.unanswered(windows, full) == [])
    ctx.check("without the Windows-only file-handle check, or with one owner start fewer, it is refused",
              windows.get("real Windows file handle denies deletion") == 1 and windows.get("owner listening", 0) >= 2
              and check.unanswered(windows, without("real Windows file handle denies deletion")) != []
              and check.unanswered(windows, without("owner listening")) != [])
    ctx.check("PR #158's checks are required of CORE-060 on the Mac, its refusal of another slot's lock included",
              "a lock the env root does not name is refused while its own slot is free"
              in ((entries.get("CORE-060") or {}).get("macos") or {}))


def generation_tests(ctx, check, base, evidence):
    """K00: before it builds, a card empties expired build generations whole, keeps the active one's
    fingerprints, and leaves a generation a running cargo holds until it is released."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        first = card(check, repo, "FIX-A", base / "first")
        active = target / "ci/.fingerprint/yuki-core-fixture/active"
        active.write_text("fingerprint", encoding="utf-8")
        for name in ("debug", "release"):
            generation_tree(target / name)
        held_before = tree(target / "release")
        with locked(target / "release/.cargo-lock"):
            second = card(check, repo, "FIX-A", base / "second")
            held_during = tree(target / "release")
        third = card(check, repo, "FIX-A", base / "third")
    evidence["generations"] = {"while_held": second.get("generations"), "once_released": third.get("generations"),
                               "statuses": [first["status"], second["status"], third["status"]]}
    ctx.check("the active generation keeps its fingerprints", active.is_file())
    ctx.check("an expired generation is emptied whole, its lock file and directory kept",
              verified(second) and tree(target / "debug") == LOCKS)
    ctx.check("an expired generation a running cargo holds stays whole, and is reported in use",
              set(held_before) <= set(held_during or []) and set(held_during or []) - set(held_before) <= set(LOCKS)
              and "release" in (second.get("generations") or {}).get("in_use", []))  # B1: only lock files made
    ctx.check("once the cargo has finished, it is emptied whole",
              verified(third) and tree(target / "release") == LOCKS
              and "release" in (third.get("generations") or {}).get("removed", []))


def unlock_tests(ctx, check, budget, base, evidence):
    """B1: a generation is emptied while the cleaner holds every lock cargo takes on it, and the locks
    are released only once it is empty. Cargo's lock files and the directory stay, so a cargo that
    opened a lock file while the cleaner held it locks, once released, the very file every later cargo
    locks, and finds the generation already empty."""
    target = resolved(base / "target")
    folder = target / "release"
    generation_tree(folder, locks=(".cargo-lock", ".cargo-build-lock"))
    before = {name: os.stat(folder / name) for name in (".cargo-lock", ".cargo-build-lock")}
    real = budget.inventory_remove
    waiter = {}

    def remove(path):
        if not waiter:  # the cleaner holds the locks and is about to empty the generation
            waiter["process"] = subprocess.Popen([sys.executable, "-c", WAITER, str(folder / ".cargo-lock")],
                                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            waiter["opened"] = waiter["process"].stdout.readline().strip()
            time.sleep(0.5)  # the waiting cargo now blocks on the lock the cleaner holds
        real(path)
    try:
        with mock.patch.object(budget, "inventory_remove", remove):
            cleared = check.clear_generations(target)
        seen = json.loads(waiter["process"].stdout.readline() or "null") if waiter else None
        exclusive = None
        if seen is not None and (folder / ".cargo-lock").exists():
            fd = os.open(folder / ".cargo-lock", os.O_RDWR)
            try:
                if os.name == "nt":
                    import msvcrt
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        exclusive = False
                    except OSError:
                        exclusive = True
                else:
                    import fcntl
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        exclusive = False
                    except BlockingIOError:
                        exclusive = True
            finally:
                os.close(fd)
    finally:
        if waiter:
            waiter["process"].stdin.close()
            waiter["process"].wait(timeout=30)
    kept = {name: (folder / name).exists() and os.path.samestat(before[name], os.stat(folder / name))
            for name in before}
    evidence["unlock"] = {"cleared": cleared, "waiter": seen, "kept_lock_files": kept, "exclusive_after": exclusive}
    ctx.check("the cleaner empties the generation while a cargo waits on its lock",
              waiter.get("opened") == "opened" and "release" in cleared["removed"])
    ctx.check("the waiting cargo gets the lock only once the generation is empty",
              seen is not None and seen["listing"] == LOCKS)
    ctx.check("cargo's lock files and the build directory stay: never deleted or made again",
              folder.is_dir() and all(kept.values()) and tree(folder) == LOCKS)
    ctx.check("the waiting cargo locked the file at the lock's path, so no later cargo can lock another beside it",
              seen is not None and seen["same_file"] and exclusive is True)


def escape_tests(ctx, check, base, evidence):
    """B2: before it lists, empties or stamps a build generation, check.py refuses one that is a link,
    a junction or another reparse point, or that does not resolve inside the controlled target."""
    outside = resolved(base / "outside")
    for name in ("debug", "ci", f"{TRIPLE}/release"):
        generation_tree(outside / name)
    before = tree(outside)
    target = resolved(base / "target")
    dir_link(target / "debug", outside / "debug")
    dir_link(target / TRIPLE, outside / TRIPLE)
    cleared = check.clear_generations(target)
    listed = tree(outside)
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "linked-target") as linked:
        dir_link(linked / "ci", outside / "ci")
        through_directory = card(check, repo, "FIX-A", base / "through-directory")
    after_directory = tree(outside)
    elsewhere = resolved(base / "stamp-outside")
    (elsewhere / "precious").write_text("keep", encoding="utf-8")
    with fixture_env(ctx, tools, base / "stamp-target") as stamped:
        (stamped / "ci").mkdir()
        if os.name == "nt":
            dir_link(stamped / "ci/.yuki-build-key.json", elsewhere)
        else:
            os.symlink(elsewhere / "precious", stamped / "ci/.yuki-build-key.json")
        through_stamp = card(check, repo, "FIX-A", base / "through-stamp")
    # B2 (second review): the target directory itself reached through a link, and a link at an
    # expired generation rather than this build's own.
    real = resolved(base / "real-target")
    generation_tree(real / "debug")
    real_before = tree(real)
    linked_root = base / "linked-root"
    dir_link(linked_root, real)
    try:
        rooted = check.clear_generations(linked_root)
    except Exception as error:
        rooted = type(error).__name__
    with fixture_env(ctx, tools, base / "root-real") as root_real:
        root_link = base / "root-link"
        dir_link(root_link, root_real)
        (tools / "calls.jsonl").unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": str(root_link)}):
            through_root = card(check, repo, "FIX-A", base / "through-root")
        root_compiles, root_left = compiles(tools), tree(root_real)
    with fixture_env(ctx, tools, base / "expired-link") as expired:
        dir_link(expired / "debug", outside / "debug")
        (tools / "calls.jsonl").unlink(missing_ok=True)
        through_expired = card(check, repo, "FIX-A", base / "through-expired")
        expired_compiles = compiles(tools)
    evidence["escapes"] = {"cleared": cleared, "through_a_linked_generation": outcome(through_directory),
                           "through_a_linked_stamp": outcome(through_stamp),
                           "linked_target_root": rooted,
                           "through_a_linked_target_root": outcome(through_root),
                           "through_an_expired_linked_generation": outcome(through_expired)}
    ctx.check("the cleaner never lists or empties a generation behind a link or junction, and reports it refused",
              listed == before and {"debug", TRIPLE} <= set(cleared.get("refused") or []))
    ctx.check("a card whose build generation is a link fails without stamping or building through it",
              through_directory["status"] == "failed" and after_directory == before)
    ctx.check("a card whose stamp path is a link fails without writing through it",
              through_stamp["status"] == "failed" and tree(elsewhere) == ["precious"]
              and (elsewhere / "precious").read_text(encoding="utf-8") == "keep")
    ctx.check("the cleaner refuses a cargo target directory that is itself reached through a link, emptying nothing",
              not isinstance(rooted, dict) and tree(real) == real_before)
    ctx.check("a card whose cargo target directory is reached through a link fails before it builds or writes there",
              refused(through_root, "link") and root_compiles == [] and root_left == [])
    ctx.check("a link at an expired generation, not only this build's, fails the card before it builds",
              refused(through_expired, "link") and expired_compiles == [] and tree(outside) == before)


def lock_order_tests(ctx, check, base, evidence):
    """B1 (second review): the cleaner takes cargo's locks in cargo 1.96's own order, the build lock
    first, and makes a lock file cargo has not made yet, since cargo opens that same file. It holds
    them only once it holds every one; while any is busy it releases all and tries again, within its
    bound, so it never waits holding a lock a running cargo needs, and never takes no locks as held."""
    fresh = resolved(base / "fresh")
    started = lambda: subprocess.run([sys.executable, "-c", LOCK_ORDER_CARGO, str(fresh)], input="",  # noqa: E731
                                     capture_output=True, text=True, timeout=60).stdout.strip()
    with check.holding(fresh) as held:
        made = sorted(p.name for p in fresh.iterdir())
        meanwhile = started()
    after = started()
    busy = resolved(base / "busy")
    for name in LOCKS:
        (busy / name).write_bytes(b"")
    cargo = subprocess.Popen([sys.executable, "-c", LOCK_ORDER_CARGO, str(busy)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    cleaner, waited = {}, None
    try:
        first = cargo.stdout.readline().strip()

        def clean():
            with check.holding(busy, wait=8) as both:
                cleaner.update(held=both, cargo_finished=cargo.poll() is not None)
        thread = threading.Thread(target=clean)
        thread.start()
        time.sleep(0.6)  # the cleaner is trying the locks
        cargo.stdin.write("go\n")
        cargo.stdin.flush()
        waited = json.loads(cargo.stdout.readline() or "null")
        thread.join(timeout=60)
    finally:
        with contextlib.suppress(OSError):
            cargo.stdin.close()
        cargo.wait(timeout=60)
    evidence["lock_order"] = {"fresh": {"held": held, "made": made, "cargo_meanwhile": meanwhile, "cargo_after": after},
                              "busy": {"cargo": first, "artifact": waited, "cleaner": cleaner}}
    ctx.check("on a fresh generation the cleaner makes cargo's lock files and holds every one",
              held is True and made == LOCKS)
    ctx.check("a cargo that starts meanwhile finds its build lock taken, and takes it once the cleaner is done",
              meanwhile == "busy" and after == "build")
    ctx.check("a cargo holding its build lock gets its artifact lock at once while the cleaner wants both",
              first == "build" and waited is not None and waited["artifact"] and waited["waited"] < 2)
    ctx.check("the cleaner holds every lock only once that cargo has finished",
              cleaner.get("held") is True and cleaner.get("cargo_finished") is True)


def source_tests(ctx, check, base, evidence):
    """B5: when the stamp's source is not this run's, cargo itself drops the local packages'
    artifacts (cargo clean -p) before it builds, so the rebuild follows their content, not their
    mtimes; nothing removes a fingerprint by hand, and an unchanged source cleans nothing."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        first = card(check, repo, "FIX-A", base / "first")
        (tools / "calls.jsonl").unlink()
        same = card(check, repo, "FIX-A", base / "same")
        unchanged = [call for call in calls(tools) if call[:2] == ["cargo", "clean"]]
        (tools / "calls.jsonl").unlink()
        commit_change(repo, "src/main.rs", "fn main() { println!(); }\n")
        changed = card(check, repo, "FIX-A", base / "changed")
        log = calls(tools)
    service = target / "ci" / ("yuki-core" + EXE)
    now = hashlib.sha256((repo / "src/main.rs").read_bytes()).hexdigest()[:12].encode()
    cleans = [call[2:] for call in log if call[:2] == ["cargo", "clean"]]
    builds = [i for i, call in enumerate(log) if call[0] == "cargo" and call[1] in COMPILES]
    cleaned_at = [i for i, call in enumerate(log) if call[:2] == ["cargo", "clean"]]
    evidence["source_change"] = {"unchanged": outcome(same), "unchanged_cleans": unchanged, "changed": outcome(changed),
                                 "cleans": cleans}
    ctx.check("an unchanged source prepares again without cleaning", verified(first) and verified(same) and unchanged == [])
    ctx.check("a source change has cargo clean the local packages under the ci profile before it builds",
              len(cleans) == 1 and "yuki-core" in cleans[0] and "serde" not in cleans[0]
              and cleans[0][cleans[0].index("--profile") + 1] == "ci" and builds and cleaned_at[0] < builds[0])
    ctx.check("the rebuilt service binary is made from the changed source",
              verified(changed) and service.is_file() and service.read_bytes().endswith(now))
    ctx.check("cargo's own clean leaves every other package's fingerprint",
              (target / "ci/.fingerprint/dep-fixture/stamp").is_file())


def in_use_tests(ctx, check, base, evidence):
    """B5: a build generation a running cargo holds is neither stamped, emptied nor built over until
    cargo releases it: the card waits a bounded time, then fails."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        folder = target / "ci"
        generation_tree(folder)
        stamp = (folder / ".yuki-build-key.json").read_bytes()
        with mock.patch.object(check, "GENERATION_WAIT_SECONDS", 1, create=True), locked(folder / ".cargo-lock"):
            held = card(check, repo, "FIX-A", base / "held")
            during = {"stamp": (folder / ".yuki-build-key.json").read_bytes() == stamp,
                      "artifact": (folder / "deps/old.rlib").is_file(), "compiles": compiles(tools)}
        freed = card(check, repo, "FIX-A", base / "freed")
    evidence["in_use"] = {"held": outcome(held), "during": during, "freed": outcome(freed)}
    ctx.check("a card whose build generation a running cargo holds fails, after a bounded wait, without building",
              refused(held, "in use") and during["compiles"] == [])
    ctx.check("it neither stamps nor empties that generation", during["stamp"] and during["artifact"])
    ctx.check("once cargo has released it, the card builds there", verified(freed))


def suite_footprint_tests(ctx, check, suite, budget, base, evidence):
    """B7: in a suite the footprint card prepares first, cold once every generation has gone, then
    warm, both measured in this run on this host, and every other card reuses that build. A footprint
    card never reuses another card's build, so it never verifies without its own measurement."""
    host = k16_host(ctx, base / "host")
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {"builds": True, "release": True},
                                             "FIX-M": {"builds": True, "release": True, "footprint": True},
                                             "FIX-B": {"builds": True}})
    tools = fake_toolchain(base / "tools", delay=0.2)
    with k16_env(budget, host, tools), mock.patch.object(check, "ROOT", repo), mock.patch.object(suite, "ROOT", repo):
        code = suite.run(base / "suite")
        manifests = {c: json.loads((base / "suite" / c / "ci/manifest.json").read_text(encoding="utf-8"))
                     for c in ("FIX-A", "FIX-M", "FIX-B") if (base / "suite" / c / "ci/manifest.json").is_file()}
        reusing = card(check, repo, "FIX-M", base / "reusing", (base / "suite/FIX-A/ci", manifests["FIX-A"])) \
            if "FIX-A" in manifests else {"status": "not run"}
    summary = json.loads((base / "suite/suite.json").read_text(encoding="utf-8"))
    path = base / "suite/FIX-M/ci/cold-warm-footprint.json"
    footprint = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    measured = manifests.get("FIX-M", {})
    passes = footprint.get("passes") or {}
    evidence["suite_footprint"] = {"order": list(summary["cards"]), "suite_exit": code,
                                   "cards": {c: outcome(m) for c, m in manifests.items()},
                                   "footprint_card_given_a_prepared_build": outcome(reusing) if "card" in reusing
                                   else reusing}
    ctx.check("in a suite the footprint card prepares first", code == 0 and list(summary["cards"])[:1] == ["FIX-M"])
    ctx.check("it measures its own cold and warm prepare in this run, on this host, under its own key",
              verified(measured) and all(passes.get(label, {}).get("stages") for label in ("cold", "warm"))
              and footprint.get("host") == "fixture" and footprint.get("build_key_sha256") == measured.get("build_key_sha256"))
    ctx.check("every other card reuses that build",
              all(verified(manifests.get(c, {"status": None})) and manifests[c].get("rust_checks_from") == "FIX-M"
                  for c in ("FIX-A", "FIX-B")))
    ctx.check("a footprint card given another card's build is refused, so it never verifies unmeasured",
              reusing["status"] == "failed")


def inherited_tests(ctx, budget, base, evidence):
    """B5 (second review): a child that inherited the slot's token reclaims only while the generation it
    inherited is current and live, carries its token, is on its platform and records the child's
    roots, and while the env root names this lock's slot. It looks before every deletion and again
    after the open-file probe, and deletes only what the probe inspected."""
    host = k16_host(ctx, base / "host")
    other = resolved(base / "other-env")
    with mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(host / "roots.json"),
                                      "YUKI_V4_POLICY_PATH": str(host / "policy.json")}):
        cfg = budget.host(budget.load_roots(), "fixture")
        policy = budget.load_policy()
    name = policy["controlled_env"]["CARGO_TARGET_DIR"]
    free = lambda paths: {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}  # noqa: E731

    def fill(root):
        path = Path(root) / name / "left.o"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"left")
        return path

    def child(host_cfg, token, probe=free):
        try:
            inherited = budget.Inherited(host_cfg, policy, token)
        except Exception as error:
            return {"refused": type(error).__name__}
        try:
            return {"reclaim": portable_tree(budget, inherited.reclaim(probe=probe))}
        except Exception as error:
            return {"failed": type(error).__name__}
    results = evidence["inherited"] = {}
    left = {}
    holder = budget.Lease(cfg["lock"], "fixture-holder", policy, cfg)
    holder.acquire(timeout=0)
    try:
        mine, theirs = fill(cfg["env_root"]), fill(other)
        results["another env root"] = child(dict(cfg, env_root=other), holder.token)
        left["another env root"] = theirs.exists()
        slot = Path(cfg["env_root"]) / "slot-id"
        saved = slot.read_bytes()
        slot.write_bytes(b"0" * 32)
        results["the env root names another slot"] = child(cfg, holder.token)
        left["the env root names another slot"] = mine.exists()
        slot.write_bytes(saved)
        late = mine.parent / "late.o"

        def probe_then_add(paths):
            late.write_bytes(b"late")
            return free(paths)
        results["made after the probe"] = child(cfg, holder.token, probe_then_add)
        left["made after the probe"] = (mine.exists(), late.exists())
        mine = fill(cfg["env_root"])

        def probe_then_release(paths):
            holder.release()
            return free(paths)
        results["released during the probe"] = child(cfg, holder.token, probe_then_release)
        left["released during the probe"] = mine.exists()
        results["released"] = child(cfg, holder.token)
        left["released"] = mine.exists()
    finally:
        holder.release()
    second = budget.Lease(cfg["lock"], "fixture-holder", policy, cfg)
    second.acquire(timeout=0)
    try:
        (Path(cfg["lock"]) / f"lease.{second.generation}.recovered").write_text("{}", encoding="utf-8")
        results["recovered"] = child(cfg, second.token)
        left["recovered"] = mine.exists()
    finally:
        second.release()
    evidence["inherited_left"] = {k: v for k, v in left.items()}
    ctx.check("a child never reclaims an env root other than the one its holder recorded",
              left["another env root"] and "refused" in results["another env root"])
    ctx.check("nor one that names another slot than the lock's", left["the env root names another slot"])
    ctx.check("it deletes only what the open-file probe inspected", left["made after the probe"] == (False, True))
    ctx.check("a generation released while the probe runs is no longer held: nothing is deleted after it",
              left["released during the probe"])
    ctx.check("a released or recovered generation is not held", left["released"] and left["recovered"])


def suite_keep_tests(ctx, check, suite, budget, base, evidence):
    """B6 (second review): every card a suite runs keeps the suite's prepared build through its own
    stage's warning-line reclaim, a card between two Rust cards that builds no Rust included."""
    host = k16_host(ctx, base / "host", warning=0)
    repo = fixture_repo(ctx, base / "repo", {"FIX-M": {"builds": True, "release": True, "footprint": True},
                                             "FIX-A": {"builds": True, "rust": False},
                                             "FIX-B": {"builds": True}})
    tools = fake_toolchain(base / "tools")
    with k16_env(budget, host, tools), mock.patch.object(check, "ROOT", repo), mock.patch.object(suite, "ROOT", repo):
        code = suite.run(base / "suite")
    manifests = {c: json.loads((base / "suite" / c / "ci/manifest.json").read_text(encoding="utf-8"))
                 for c in ("FIX-M", "FIX-A", "FIX-B") if (base / "suite" / c / "ci/manifest.json").is_file()}
    order = list(json.loads((base / "suite/suite.json").read_text(encoding="utf-8"))["cards"])
    evidence["suite_keep"] = {"order": order, "suite_exit": code, "cards": {c: outcome(m) for c, m in manifests.items()},
                              "reclaimed": {c: (m.get("k16") or {}).get("status") for c, m in manifests.items()}}
    between = manifests.get("FIX-A", {})
    ctx.check("a card that builds no Rust runs between the suite's prepare and a Rust card, reclaiming in its stage",
              order == ["FIX-M", "FIX-A", "FIX-B"] and verified(between)
              and json.loads((base / "suite/FIX-A/ci/k16-stage.json").read_text(encoding="utf-8")).get("reclaimed"))
    ctx.check("its reclaim keeps the suite's prepared build, so the Rust card after it verifies on that build",
              code == 0 and verified(manifests.get("FIX-B", {"status": None}))
              and manifests["FIX-B"].get("rust_checks_from") == "FIX-M")


def fresh_digest_tests(ctx, check, base, evidence):
    """B7 (second review): a generation's stamp records each role's digest, the test harness, the service
    and the release binary. A binary cargo reports fresh whose bytes are not the stamped ones, or one
    the stamp has no digest for, is rebuilt from source: cargo clean -p the local packages, then build."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-R": {"release": True}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        first = card(check, repo, "FIX-R", base / "first")
        release = target / "release" / ("yuki-core" + EXE)
        built = release.read_bytes() if release.is_file() else None
        stamps = {d: json.loads((target / d / ".yuki-build-key.json").read_text(encoding="utf-8"))
                  for d in ("ci", "release") if (target / d / ".yuki-build-key.json").is_file()}
        release.write_bytes(b"test harness of another version")  # cargo's fingerprint still calls it fresh
        (tools / "calls.jsonl").unlink(missing_ok=True)
        swapped = card(check, repo, "FIX-R", base / "swapped")
        swapped_cleans = [c[2:] for c in calls(tools) if c[:2] == ["cargo", "clean"]]
        rebuilt = release.read_bytes()
        stamp = target / "ci/.yuki-build-key.json"
        stamp.write_text(json.dumps({k: v for k, v in json.loads(stamp.read_text(encoding="utf-8")).items()
                                     if k != "binaries"}), encoding="utf-8")
        (tools / "calls.jsonl").unlink(missing_ok=True)
        unstamped = card(check, repo, "FIX-R", base / "unstamped")
        unstamped_cleans = [c[2:] for c in calls(tools) if c[:2] == ["cargo", "clean"]]
    evidence["fresh_digests"] = {"stamps": stamps, "swapped": outcome(swapped), "swapped_cleans": swapped_cleans,
                                 "unstamped": outcome(unstamped), "unstamped_cleans": unstamped_cleans}
    ctx.check("each generation's stamp records its roles' digests as cargo reported them",
              verified(first) and set((stamps.get("ci") or {}).get("binaries") or {}) == {"test", "service"}
              and set((stamps.get("release") or {}).get("binaries") or {}) == {"release"}
              and stamps["release"]["binaries"]["release"] == first["binaries"]["release"]["sha256"])
    ctx.check("a release binary cargo calls fresh but whose bytes are not the stamped ones is rebuilt from source",
              verified(swapped) and rebuilt == built
              and swapped_cleans and all(c[c.index("--profile") + 1] == "release" for c in swapped_cleans))
    ctx.check("a fresh binary the stamp holds no digest for is rebuilt too",
              verified(unstamped) and unstamped_cleans
              and any(c[c.index("--profile") + 1] == "ci" for c in unstamped_cleans))


def reclaim_tests(ctx, check, budget, base, evidence):
    """B8: each footprint stage, and the K16 stage of a card that reuses a prepared build, opens with
    the warning-line reclaim exactly as budget.stage() runs it, keeping the prepared generation that
    later stages still read; a footprint with unreadable bytes fails, never counts them as zero."""
    host = k16_host(ctx, base / "host", warning=0)
    repo = fixture_repo(ctx, base / "repo", {"FIX-M": {"builds": True, "release": True, "footprint": True},
                                             "FIX-A": {"builds": True}, "FIX-B": {"builds": True}})
    tools = fake_toolchain(base / "tools", delay=0.2, litter=True)
    policy = json.loads((host / "policy.json").read_text(encoding="utf-8"))
    e2e = host / "env" / policy["controlled_env"]["YUKI_E2E_OUTPUT"]
    target = host / "env" / policy["controlled_env"]["CARGO_TARGET_DIR"]
    real_walk = budget.walk

    def walk(paths):
        paths = list(paths)
        total = real_walk(paths)
        if any(Path(p) == target for p in paths):
            total = dict(total, unreadable=list(total["unreadable"]) + [str(target / "unreadable")])
        return total
    with k16_env(budget, host, tools):
        measured = card(check, repo, "FIX-M", base / "measured")
        left = sorted(p.name for p in e2e.iterdir()) if e2e.is_dir() else []
        anchor = card(check, repo, "FIX-A", base / "anchor")
        reused = card(check, repo, "FIX-B", base / "reused", (base / "anchor", anchor))
        with mock.patch.object(budget, "walk", walk):
            unreadable = card(check, repo, "FIX-M", base / "unreadable")
    path = base / "measured/cold-warm-footprint.json"
    footprint = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"passes": {}}
    stages = [s for label in ("cold", "warm") for s in (footprint["passes"].get(label) or {}).get("stages", [])]
    warm = {s["stage"]: s for s in (footprint["passes"].get("warm") or {}).get("stages", [])}
    evidence["reclaim"] = {"measured": outcome(measured), "stage_reclaims": [s.get("reclaim") for s in stages],
                           "left_outside_the_generation": len(left), "reused": outcome(reused),
                           "unreadable": outcome(unreadable)}
    ctx.check("every footprint stage that opens over the warning line runs the warning-line reclaim",
              verified(measured) and len(stages) == 12 and all(s.get("reclaim") is not None for s in stages))
    ctx.check("the reclaim keeps the prepared generation: warm compiles nothing",
              all((warm.get(n) or {}).get("units", {}).get("compiled") == 0
                  for n in ("rust-clippy", "rust-test-build", "rust-build", "rust-release")))
    ctx.equal("and removes what lies outside it before each stage", len(left), 1)
    ctx.check("a card that reuses a prepared build keeps it through its own stage's reclaim",
              verified(reused) and reused.get("rust_checks_from") == "FIX-A")
    ctx.check("a footprint with unreadable bytes fails, never counting them as zero", unreadable["status"] == "failed")
    host_policy = json.loads((host / "policy.json").read_text(encoding="utf-8"))
    ctx.check("each fixture footprint stage keeps its post_cleanup, and its record as written validates",
              bool(stages) and all(isinstance(s.get("post_cleanup"), int) and isinstance(s.get("record"), dict)
                                   and budget.validate(s["record"], host_policy) == [] for s in stages))


def dockerignored(path, patterns):
    """Whether .dockerignore's patterns, last match winning, leave path out of a build context: a
    pattern matches the path or a directory above it, and ! takes a path back in."""
    out = False
    parts = path.split("/")
    for raw in patterns:
        negate = raw.startswith("!")
        pattern = (raw[1:] if negate else raw).strip().rstrip("/")
        if pattern and any(fnmatch.fnmatchcase("/".join(parts[:i]), pattern) for i in range(1, len(parts) + 1)):
            out = not negate
    return out


def compiled_sources(root):
    """Every source file build.rs and its modules under build/ name, a file itself or each file of a
    directory, as the checkout holds them."""
    from source import source_identity
    files = set(source_identity(root)["files"])
    texts = [(root / "build.rs").read_text(encoding="utf-8")] + [
        p.read_text(encoding="utf-8") for p in sorted((root / "build").glob("*.rs"))]
    literals = {text for body in texts for text in re.findall(r'"([^"\\]+)"', body)}
    return sorted({f for named in literals for f in files if f == named or f.startswith(named.rstrip("/") + "/")})


def docker_tests(ctx, base, evidence):
    """B10, B11 and B13 (second review), B9 to B12 (third review): ci/docker-build.py, run as it is,
    counts in its K16 stage the host plus the integer bytes Docker's Engine API gives, at the API version
    it pins, for the builder's cache and the images this build uses or makes, nothing else of the
    daemon. It resolves the daemon once, DOCKER_CONTEXT over DOCKER_HOST, measures that daemon and
    builds on it with its default builder, and runs the docker program the child's PATH holds. It
    refuses before it compiles when the API cannot be read at that version, when any size is not a
    whole number of bytes, when BUILDX_BUILDER names another builder, or when the total would pass H
    by a single byte; and the context it sends carries every source build.rs compiles, which the
    Dockerfile copies and .dockerignore lets through."""
    tools = resolved(base / "docker")
    (tools / "fake_docker.py").write_text(FAKE_DOCKER, encoding="utf-8")
    wrapper(tools, "docker", tools / "fake_docker.py")
    program = tools / ("docker.cmd" if os.name == "nt" else "docker")
    host = k16_host(ctx, base / "host")
    h = json.loads((host / "policy.json").read_text(encoding="utf-8"))["hard_limit_bytes"]
    dockerfile = (ctx.root / "deploy/core.Dockerfile").read_text(encoding="utf-8")
    pinned = [line.split("@", 1)[1].split()[0] for line in dockerfile.splitlines()
              if line.startswith("FROM") and "@" in line]
    used = {"Id": "sha256:" + "1" * 64, "RepoTags": [], "RepoDigests": ["rust@" + pinned[0]], "SharedSize": -1}
    unrelated = {"Id": "sha256:" + "2" * 64, "RepoTags": ["unrelated:latest"], "RepoDigests": [], "SharedSize": -1,
                 "Size": 10_000_000_000}
    small = {"Images": [dict(used, Size=1_000_000)], "LayersSize": 1_000_000, "Volumes": [],
             "BuildCache": [{"ID": "cache", "Size": 1_000, "Shared": False, "InUse": False}]}
    shown = {"Images": "1MB", "Containers": "0B", "Local Volumes": "0B", "Build Cache": "1kB"}
    engine = FakeEngine()
    # Each case: label, the API's answer, what docker system df prints, the caller's variables, the
    # other contexts the CLI knows, and the newest API version the daemon serves.
    cases = (("unobservable", None, None, {}, {}, "1.47"),
             ("observed", {"Images": [dict(used, Size=1_500_000_000), unrelated], "LayersSize": 11_500_000_000,
                           "BuildCache": [{"ID": "cache", "Size": 250_000_000, "Shared": False, "InUse": False}],
                           "Volumes": [{"Name": "data", "UsageData": {"Size": 5_000_000_000, "RefCount": 1}}]},
              {"Images": "11.5GB", "Containers": "0B", "Local Volumes": "5GB", "Build Cache": "250MB"}, {}, {}, "1.47"),
             ("over H by one byte", {"Images": [dict(used, Size=h + 1)], "LayersSize": h + 1, "BuildCache": [],
                                     "Volumes": []},
              {"Images": "3.221GB", "Containers": "0B", "Local Volumes": "0B", "Build Cache": "0B"}, {}, {}, "1.47"),
             ("a context over DOCKER_HOST", small, shown,
              {"DOCKER_CONTEXT": "chosen", "DOCKER_HOST": "tcp://127.0.0.1:9"}, {"chosen": engine.endpoint}, "1.47"),
             ("another builder", small, shown, {"BUILDX_BUILDER": "elsewhere"}, {}, "1.47"),
             ("a negative size", dict(small, BuildCache=[{"ID": "a", "Size": 200, "Shared": False},
                                                         {"ID": "b", "Size": -100, "Shared": False}]),
              shown, {}, {}, "1.47"),
             ("a daemon too old for the pinned API", small, shown, {}, {}, "1.43"))
    results = {}
    try:
        for label, answer, df, variables, contexts, newest in cases:
            engine.answer, engine.newest, engine.paths = answer, newest, []
            current = None if answer is None or "DOCKER_CONTEXT" in variables else engine.endpoint
            (tools / "docker.json").write_text(json.dumps({"endpoint": current, "contexts": contexts, "df": df}),
                                               encoding="utf-8")
            (tools / "docker-calls.jsonl").unlink(missing_ok=True)
            (tools / "context.json").unlink(missing_ok=True)
            out = base / ("image-" + label.replace(" ", "-"))
            env = {k: v for k, v in os.environ.items()
                   if k not in ("YUKI_V4_LEASE", "YUKI_RUST_BUILD", "DOCKER_HOST", "DOCKER_CONTEXT", "BUILDX_BUILDER")}
            env.update(k16_values(host, tools), **variables)
            process = subprocess.run([sys.executable, str(ctx.root / "ci/docker-build.py"), "--out", str(out)],
                                     env=env, capture_output=True, timeout=300)
            log, stage, made = tools / "docker-calls.jsonl", out / "k16-stage.json", out / "manifest.json"
            record = json.loads(stage.read_text(encoding="utf-8")) if stage.is_file() else None
            logged = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []
            results[label] = {"exit_code": process.returncode,
                              "calls": [entry["args"][:2] for entry in logged],
                              "build_env": next((entry["env"] for entry in logged if entry["args"][:1] == ["build"]), None),
                              "k16": {k: record.get(k) for k in ("status", "pre_stage", "peak_observed", "problems")}
                              if record else None,
                              "observations": [o["bytes"] for o in record["observations"]] if record else [],
                              "engine_paths": list(engine.paths),
                              "docker": (json.loads(made.read_text(encoding="utf-8")).get("docker") if made.is_file() else None),
                              "context": json.loads((tools / "context.json").read_text(encoding="utf-8"))
                              if (tools / "context.json").is_file() else None}
    finally:
        engine.close()
    required = compiled_sources(ctx.root)
    context = results["observed"]["context"] or []
    copied = [line.split()[1] for line in dockerfile.splitlines()
              if line.startswith("COPY ") and not line.startswith("COPY --from")]
    patterns = [line.strip() for line in (ctx.root / ".dockerignore").read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")]
    gaps = {"not_in_context": [f for f in required if f not in context],
            "not_copied": [f for f in required if not any(f == c.rstrip("/") or f.startswith(c.rstrip("/") + "/")
                                                          for c in copied)],
            "ignored": [f for f in required if dockerignored(f, patterns)]}
    evidence["docker"] = dict({k: dict(v, context=len(v["context"] or [])) for k, v in results.items()},
                              compiled_sources=required, gaps=gaps)

    def compiled(label):
        return any(call[:1] == ["build"] for call in results[label]["calls"])

    def refused_before(label, *words):
        found = results[label]
        return (found["exit_code"] != 0 and not compiled(label) and found["k16"] is not None
                and any(all(word in p for word in words) for p in found["k16"]["problems"]))
    unobservable, observed, over = results["unobservable"], results["observed"], results["over H by one byte"]
    ctx.check("an image build whose Docker usage the Engine API cannot give is refused before it compiles",
              unobservable["exit_code"] != 0 and not compiled("unobservable") and unobservable["k16"] is not None
              and any("missing pre_stage" in p for p in unobservable["k16"]["problems"]))
    ctx.check("an image build one byte over H, counted in the API's integers, is refused before it compiles",
              over["exit_code"] != 0 and not compiled("over H by one byte") and over["k16"] is not None
              and any("over H" in p for p in over["k16"]["problems"]))
    ctx.check("an observed image build compiles in its K16 stage, counting the builder's cache and the images it "
              "uses, never another image or volume of the daemon",
              observed["exit_code"] == 0 and compiled("observed") and observed["k16"] is not None
              and observed["k16"]["status"] == "pass" and len(observed["observations"]) >= 3
              and all(1_750_000_000 <= b < 2_750_000_000 for b in observed["observations"]))
    ctx.check("the image's context carries every source build.rs compiles, native/vec1 included",
              "native/vec1/vec1.c" in required and gaps["not_in_context"] == [])
    ctx.equal("the Dockerfile copies each of them, and .dockerignore lets each through",
              (gaps["not_copied"], gaps["ignored"]), ([], []))
    chosen = results["a context over DOCKER_HOST"]
    ctx.check("DOCKER_CONTEXT overrides DOCKER_HOST: the build measures that context's daemon and builds there, "
              "with its default builder",
              chosen["exit_code"] == 0 and compiled("a context over DOCKER_HOST") and chosen["engine_paths"]
              and (chosen["build_env"] or {}).get("DOCKER_HOST") == engine.endpoint
              and (chosen["build_env"] or {}).get("DOCKER_CONTEXT") is None
              and (chosen["build_env"] or {}).get("BUILDX_BUILDER") == "default")
    ctx.check("a BUILDX_BUILDER other than the daemon's default builder is refused before the build compiles",
              refused_before("another builder", "BUILDX_BUILDER"))
    ctx.check("a size the Engine API gives that is not a whole number of bytes, a negative one included, is "
              "refused before the build compiles", refused_before("a negative size", "whole number"))
    ctx.check("the build asks the Engine API at the version it pins, and a daemon that cannot serve that version "
              "is refused before the build compiles",
              observed["engine_paths"] and all(p.startswith("/v1.44/system/df") for p in observed["engine_paths"])
              and refused_before("a daemon too old for the pinned API", "1.44"))
    ctx.check("the context query and the build both run the docker program the child's PATH holds: this fixture",
              observed["calls"][:1] == [["context", "inspect"]] and compiled("observed")
              # Windows names one file in any case: on_path spells the extension as PATHEXT does (.CMD).
              and os.path.normcase((observed["docker"] or {}).get("program") or "")
              == os.path.normcase(check_portable(str(program))))


def npipe_tests(ctx, evidence):
    """B11 (third review): on a Windows named pipe the Engine API's request and answer each give up within
    the bound a socket has: a pipe that takes the request and never answers ends in a timeout, its
    pending read cancelled and the pipe closed, so a hung daemon cannot hold the build slot."""
    module = runpy.run_path(str(ctx.root / "ci/docker-build.py"))
    engine_get, pipe = module["engine_get"], FakePipe()
    started = time.monotonic()
    with mock.patch.dict(engine_get.__globals__, windows_api=lambda: pipe):
        try:
            engine_get("npipe:////./pipe/docker_engine", "/system/df", timeout=1)
            outcome_ = "answered"
        except OSError as error:
            outcome_ = type(error).__name__
    took = round(time.monotonic() - started, 3)
    evidence["named_pipe"] = {"outcome": outcome_, "seconds": took, "opened": pipe.opened, "written": len(pipe.written),
                              "cancelled": len(pipe.cancelled), "closed": len(pipe.closed)}
    ctx.check("a named pipe that never answers gives up within the socket's bound, its read cancelled and the pipe closed",
              outcome_ == "TimeoutError" and 0.5 <= took < 10 and pipe.opened == ["\\\\.\\pipe\\docker_engine"]
              and pipe.written and pipe.cancelled and pipe.closed)


class Reparse:
    """A stat result as Windows gives one for a reparse point whose path resolves to itself: the file's own
    facts, with FILE_ATTRIBUTE_REPARSE_POINT set."""

    def __init__(self, info):
        self._info = info

    def __getattr__(self, name):
        if name == "st_file_attributes":
            return getattr(self._info, name, 0) | stat.FILE_ATTRIBUTE_REPARSE_POINT
        return getattr(self._info, name)


@contextlib.contextmanager
def reparse_points(*paths):
    """os.lstat as Windows answers it while each of paths is a reparse point that resolves to itself."""
    real, marked = os.lstat, {os.path.normcase(os.path.abspath(path)) for path in paths}

    def lstat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if isinstance(path, (str, bytes, os.PathLike)) and os.path.normcase(os.path.abspath(os.fsdecode(path))) in marked:
            return Reparse(info)
        return info
    with mock.patch.object(os, "lstat", lstat):
        yield


def reparse_tests(ctx, check, base, evidence):
    """B2 (third review): Windows marks a junction, a mount point or any other reparse point with
    FILE_ATTRIBUTE_REPARSE_POINT, though its path may resolve to itself. One check of the target root serves
    the cleaner, a card's own prepare and its reuse of a prepared build: the root, and every directory above
    it, is refused while any carries that attribute, before anything under it is listed, emptied, built or
    read."""
    real = resolved(base / "root")
    generation_tree(real / "debug")
    before = tree(real)
    cleared = {}
    for label, marked in (("the root", real), ("a directory above it", real.parent)):
        with reparse_points(marked):
            try:
                cleared[label] = check.clear_generations(real)
            except Exception as error:
                cleared[label] = check_portable(f"{type(error).__name__}: {error}")
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-B": {}})
    tools = fake_toolchain(base / "tools")
    reads, read = [], Path.read_bytes

    def reading(path):
        reads.append(Path(path).absolute())
        return read(path)
    with fixture_env(ctx, tools, base / "target") as target:
        with reparse_points(target):
            own = card(check, repo, "FIX-A", base / "own")
        own_compiles = compiles(tools)
        anchor = card(check, repo, "FIX-A", base / "anchor")
        with reparse_points(target), mock.patch.object(Path, "read_bytes", reading):
            reused = card(check, repo, "FIX-B", base / "reused", (base / "anchor", anchor))
    binaries = [p for p in reads if target in p.parents]
    evidence["reparse_points"] = {"cleared": cleared, "own_prepare": outcome(own), "own_compiles": own_compiles,
                                  "reuse": outcome(reused), "binary_reads": len(binaries)}
    ctx.check("the cleaner refuses a target root that is a reparse point resolving to itself, or lies below one, "
              "and empties nothing", all(not isinstance(v, dict) and "reparse point" in v for v in cleared.values())
              and tree(real) == before)
    ctx.check("a card whose target root is a reparse point fails before it builds there",
              refused(own, "reparse point") and own_compiles == [])
    ctx.check("a card that reuses a prepared build refuses a target root that is a reparse point before it reads "
              "any binary", verified(anchor) and refused(reused, "reparse point") and binaries == [])


def restored_cache_tests(ctx, check, base, evidence):
    """B3 (third review): a generation is found by the profile directory it is, or by a valid stamp, never
    by cargo's lock files, which a restored cache may lack. The cleaner then takes cargo's locks, making
    their files, and empties each expired one. A directory that is neither stays."""
    target = resolved(base / "target")
    stamp = {"generation": {"rustc": "a restored toolchain", "profile": "ci"}, "source": {"tree_sha256": "0" * 64}}
    names = ("ci", f"{TRIPLE}/release", "restored-profile")
    for name in names:
        generation_tree(target / name, locks=(), stamp=stamp)
    (target / "notes").mkdir()
    (target / "notes/keep.txt").write_text("not a build directory", encoding="utf-8")
    emptied, remove = [], check.remove_generation

    def removing(directory):
        emptied.append(Path(directory).relative_to(target).as_posix())
        return remove(directory)
    with mock.patch.object(check, "remove_generation", removing):
        cleared = check.clear_generations(target)
    evidence["restored_cache"] = {"cleared": cleared, "emptied": emptied}
    ctx.check("generations a restored cache left without cargo's lock files are found, by profile and by stamp, "
              "and each is emptied under cargo's locks",
              sorted(emptied) == sorted(names) and set(names) <= set(cleared["removed"])
              and all(tree(target / name) == LOCKS for name in names))
    ctx.equal("a directory that is neither a profile's nor stamped stays", tree(target / "notes"), ["keep.txt"])


def native_tool(folder, name, line):
    """A native tool at folder/name, name.cmd on Windows, that prints line for --version; returns its path."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path = folder / (name + ".cmd")
        path.write_text(f"@echo {line}\r\n", encoding="utf-8")
    else:
        path = folder / name
        path.write_text(f"#!/bin/sh\necho '{line}'\n", encoding="utf-8")
        path.chmod(0o755)
    return path


def tool_tests(ctx, check, base, evidence):
    """B4 (third review): the build key identifies each native tool a build actually runs, by the setting
    that names it: [env] CC, CXX and AR, target.<triple>.linker and .ar, and a rustc wrapper, in the cargo
    configurations cargo reads, with `config` alone read where `config` and `config.toml` sit together.
    A tool's path, SHA-256 and --version line enter the key, so changing the file behind an unchanged
    setting refuses the prepared build; a tool a setting names that cannot be found refuses the card."""
    results = evidence["cargo_tools"] = {}

    def scenario(label, config, change=None, file="config.toml"):
        folder = resolved(base / label.replace(" ", "-"))
        repo = fixture_repo(ctx, folder / "repo", {"FIX-A": {}, "FIX-B": {}})
        tools = fake_toolchain(folder / "tools")
        chosen = {name: native_tool(folder / "chosen", "chosen-" + name, name + " 1") for name in ("cc", "ld", "wrapper")}
        with fixture_env(ctx, tools, folder / "target") as target:
            for name in ("CC", "CXX", "AR", "YUKI_MINGW_BIN"):  # fixture_env restores them
                os.environ.pop(name, None)
            for name, text in (config(chosen) if isinstance(config(chosen), dict) else {file: config(chosen)}).items():
                (cargo_home(target) / name).write_text(text, encoding="utf-8")
            anchor = card(check, repo, "FIX-A", folder / "anchor")
            anchor_compiles = compiles(tools)
            if change:
                native_tool(folder / "chosen", "chosen-" + change, change + " 2")
            reused = card(check, repo, "FIX-B", folder / "reused", (folder / "anchor", anchor)) if change else None
        found = (anchor.get("build_key") or {}).get("native_tools") or {}
        results[label] = {"anchor": outcome(anchor), "configs": anchor.get("cargo_configs"), "compiles": anchor_compiles,
                          "tools": {role: Path(t["path"]).name if t.get("path") else None for role, t in found.items()},
                          "reused": outcome(reused) if reused else None}
        return anchor, reused, chosen

    def text(path):
        return json.dumps(path.as_posix())
    cc, cc_reused, chosen = scenario("env CC", lambda c: f"[env]\nCC = {text(c['cc'])}\n", "cc")
    ld, ld_reused, _ = scenario("target linker", lambda c: f"[target.{NATIVE}]\nlinker = {text(c['ld'])}\n", "ld")
    wrapped, wrapped_reused, _ = scenario("rustc wrapper", lambda c: f"[build]\nrustc-wrapper = {text(c['wrapper'])}\n",
                                          "wrapper")
    missing, _, _ = scenario("a named tool that cannot be found",
                             lambda c: f"[env]\nCC = {text(c['cc'].parent / 'missing-cc')}\n")
    plain, _, _ = scenario("config beside config.toml", lambda c: {
        "config": "[build]\nrustflags = []\n", "config.toml": 'include = ["elsewhere.toml"]\n'})
    shadowed, _, _ = scenario("an include in config beside config.toml", lambda c: {
        "config": 'include = ["elsewhere.toml"]\n', "config.toml": "[build]\nrustflags = []\n"})
    ctx.check("the key names the C compiler an [env] CC sets, and changing that file refuses the prepared build",
              verified(cc) and results["env CC"]["tools"].get("CC") == chosen["cc"].name
              and refused(cc_reused, "native_tools"))
    ctx.check("the key names the linker target.<triple>.linker sets, and changing that file refuses the prepared build",
              verified(ld) and results["target linker"]["tools"].get("LINKER") == chosen["ld"].name
              and refused(ld_reused, "native_tools"))
    ctx.check("the key names a rustc wrapper build.rustc-wrapper sets, and changing it refuses the prepared build",
              verified(wrapped) and results["rustc wrapper"]["tools"].get("RUSTC_WRAPPER") == chosen["wrapper"].name
              and refused(wrapped_reused, "native_tools"))
    ctx.check("a tool a setting names that cannot be found refuses the card before it compiles",
              refused(missing, "CC") and results["a named tool that cannot be found"]["compiles"] == [])
    ctx.check("where config and config.toml sit together, cargo reads config alone, and so does the check",
              verified(plain) and results["config beside config.toml"]["configs"] == ["CARGO_HOME/config"]
              and refused(shadowed, "include"))


def harness_first_tests(ctx, check, base, evidence):
    """B5 (third review): the test harness cargo reports fresh is checked against its stamp right after
    `cargo test --no-run`, and rebuilt there when its bytes are not the stamped ones; the harness the tests
    then run is confirmed first, so an old harness never runs."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        first = card(check, repo, "FIX-A", base / "first")
        harness = target / "ci/deps" / ("yuki_core-fixture" + EXE)
        harness.write_bytes(b"stale harness: it fails whenever it runs")  # cargo's fingerprint still calls it fresh
        (tools / "calls.jsonl").unlink(missing_ok=True)
        second = card(check, repo, "FIX-A", base / "second")
        log = [call[1:] for call in calls(tools) if call[0] == "cargo"]
    cleaned = next((i for i, call in enumerate(log) if call[0] == "clean"), None)
    ran = next((i for i, call in enumerate(log) if call[0] == "test" and "--no-run" not in call), None)
    evidence["harness_first"] = {"first": outcome(first), "second": outcome(second), "cargo": log}
    ctx.check("a harness cargo calls fresh whose bytes its stamp does not record is rebuilt before any test runs, "
              "and the card verifies on the rebuilt one",
              verified(first) and verified(second) and cleaned is not None and ran is not None and cleaned < ran)


def retry_tests(ctx, check, base, evidence):
    """B6 (third review): when only the ci profile has to be rebuilt, the prepare rebuilds that profile alone
    and keeps what it built and verified under release: a release card whose old ci service binary cargo
    calls fresh verifies, cleaning ci only and building release once."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-R": {"release": True}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        first = card(check, repo, "FIX-A", base / "first")
        (target / "ci" / ("yuki-core" + EXE)).write_bytes(b"an old service binary")  # still fresh to cargo
        (tools / "calls.jsonl").unlink(missing_ok=True)
        second = card(check, repo, "FIX-R", base / "second")
        log = [call[1:] for call in calls(tools) if call[0] == "cargo"]
    cleans = [call[call.index("--profile") + 1] for call in log if call[0] == "clean"]
    releases = [call for call in log if call[0] == "build" and call[call.index("--profile") + 1] == "release"]
    evidence["retry"] = {"first": outcome(first), "second": outcome(second), "cleans": cleans, "release_builds": len(releases)}
    ctx.check("a prepare that must rebuild only ci keeps its release build and verifies: ci cleaned alone, release "
              "built once", verified(first) and verified(second) and cleans == ["ci"] and len(releases) == 1)


def halt_tests(ctx, budget, base, evidence):
    """B1 (third review): a reclaim deletes an entry only while the slot is still held and while the entry is
    the one the open-file probe listed, (device, inode, type), at every depth. Once the slot is lost or an
    entry was replaced it stops and keeps the rest, the directories above included."""
    results = evidence["reclaim_halts"] = {}
    # Astra's counterexample, on real files: the slot is lost right after the first deletion.
    root = resolved(base / "tree")
    for name in ("a", "b"):
        (root / name).write_bytes(b"x")
    live, deleted, remove = [True], [], budget.inventory_remove

    def losing(path):
        deleted.append(Path(path).name)
        remove(path)
        live[0] = False
    with mock.patch.object(budget, "inventory_remove", losing):
        try:
            went = budget.remove_seen(root, budget.entries(root), lambda: live[0])
        except Exception as error:
            went = type(error).__name__
    results["counterexample"] = {"deleted": deleted, "left": tree(root), "root_kept": root.is_dir(), "outcome": str(went)}
    # The same through an inherited slot's reclaim, the files one directory down.
    host = k16_host(ctx, base / "host")
    with mock.patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(host / "roots.json"),
                                      "YUKI_V4_POLICY_PATH": str(host / "policy.json")}):
        cfg = budget.host(budget.load_roots(), "fixture")
        policy = budget.load_policy()
    shared = Path(cfg["env_root"]) / policy["controlled_env"]["CARGO_TARGET_DIR"]
    free = lambda paths: {"held": {}, "complete": True, "method": "stub", "scope": "fixture"}  # noqa: E731
    for relative in ("deep/a.o", "deep/inner/b.o", "deep/inner/c.o"):
        (shared / relative).parent.mkdir(parents=True, exist_ok=True)
        (shared / relative).write_bytes(b"left")
    holder = budget.Lease(cfg["lock"], "fixture-holder", policy, cfg)
    holder.acquire(timeout=0)
    lost = []
    try:
        swap = shared / "swap/held.o"
        swap.parent.mkdir()
        swap.write_bytes(b"listed")

        def probe_then_replace(paths):  # another writer puts a new file at a listed name
            fresh = swap.parent / "held.o.new"
            fresh.write_bytes(b"made after the probe")
            os.replace(fresh, swap)
            return free(paths)
        with mock.patch.object(budget, "inventory_remove", lambda path: (remove(path), lost.append(Path(path).name))):
            replaced = budget.Inherited(cfg, policy, holder.token).reclaim(probe=probe_then_replace)
        results["replaced"] = {"reclaim": portable_tree(budget, replaced), "left": tree(shared)}
        replaced_kept = swap.is_file() and swap.read_bytes() == b"made after the probe"
        for relative in ("deep/a.o", "deep/inner/b.o", "deep/inner/c.o"):  # whatever the halt left, put back
            (shared / relative).parent.mkdir(parents=True, exist_ok=True)
            (shared / relative).write_bytes(b"left")
        inventory_remove = budget.inventory_remove
        if swap.parent.exists():
            inventory_remove(swap.parent)
        deleted_deep = []

        def releasing(path):
            deleted_deep.append(Path(path).relative_to(shared).as_posix())
            remove(path)
            holder.release()
        with mock.patch.object(budget, "inventory_remove", releasing):
            halted = budget.Inherited(cfg, policy, holder.token).reclaim(probe=free)
        results["lost"] = {"reclaim": portable_tree(budget, halted), "deleted": deleted_deep, "left": tree(shared)}
    finally:
        holder.release()
    ctx.check("losing the slot right after the first deletion keeps the other entry and the directory above it",
              len(deleted) == 1 and len(tree(root) or []) == 1 and root.is_dir() and went is not True)
    ctx.check("a reclaim that loses the slot partway down a directory deletes nothing more, keeping that directory",
              len(deleted_deep) == 1 and (shared / "deep").is_dir()
              and len([p for p in tree(shared / "deep") if p.endswith(".o")]) == 2)
    ctx.check("an entry replaced after the probe listed it is kept, never deleted by its name",
              replaced_kept)


LAUNCHERS = {"run", "Popen", "call", "check_call", "check_output", "execute", "create_subprocess_exec",
             "execv", "execve", "spawnv", "spawnve"}


def direct_launches(root):
    """Every place under tests, ci and bench that launches a built binary without checking it at that
    launch: an owner's argv read anywhere but in its checked_argv() (argv[0] may still be set to a copy),
    and a launch, in the same function, of a path cargo_binary() gave before the launch rather than in it."""
    found = []
    for folder in ("tests", "ci", "bench"):
        for path in sorted((root / folder).rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            if "__pycache__" in path.parts or path.name.startswith("._") or relative == "tests/harness/service.py":
                continue
            module = ast.parse(path.read_text(encoding="utf-8"))
            parents = {child: node for node in ast.walk(module) for child in ast.iter_child_nodes(node)}
            for node in ast.walk(module):
                if (isinstance(node, ast.Attribute) and node.attr == "argv" and isinstance(node.ctx, ast.Load)
                        and not (isinstance(node.value, ast.Name) and node.value.id == "sys")
                        and not (isinstance(parents.get(node), ast.Subscript) and isinstance(parents[node].ctx, ast.Store))):
                    found.append(f"{relative}:{node.lineno}: an owner's argv read outside checked_argv()")
            for function in (n for n in ast.walk(module) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
                bound = {target.id for n in ast.walk(function) if isinstance(n, ast.Assign) and any(
                    isinstance(c, ast.Call) and getattr(c.func, "id", getattr(c.func, "attr", None)) == "cargo_binary"
                    for c in ast.walk(n.value)) for target in n.targets if isinstance(target, ast.Name)}
                for call in ast.walk(function):
                    name = getattr(call.func, "attr", getattr(call.func, "id", None)) if isinstance(call, ast.Call) else None
                    if name in LAUNCHERS and any(isinstance(sub, ast.Name) and sub.id in bound
                                                 for argument in call.args for sub in ast.walk(argument)):
                        found.append(f"{relative}:{call.lineno}: a cargo_binary() path launched unchecked at its launch")
    return sorted(set(found))


def launch_tests(ctx, evidence):
    """B7 (third review): every launch of a built binary is checked at that launch. An owner starts only
    argv its checked_argv() gave, and a case that launches cargo_binary()'s path looks it up at the launch,
    which checks the bytes against this run's build record; a lint finds any other direct launch."""
    found = direct_launches(ctx.root)
    evidence["direct_launches"] = found
    ctx.equal("no case, harness, benchmark or CI entry launches a built binary without checking it at that launch",
              found, [])


def digest_cache_tests(ctx, evidence):
    """B7 (third review): the digest an owner checks its binary against is cached by the file's change time.
    On Windows st_ctime_ns is the creation time, which a same-length rewrite that keeps the mtime leaves
    as it was, so there the cache is keyed by NTFS's ChangeTime, and a file whose ChangeTime cannot be read
    is hashed again every time."""
    from tests.harness import service as harness
    import ci.v4.inventory as inventory_module
    path = resolved(ctx.working / "digest-cache") / "owner.bin"
    path.write_bytes(b"AAAA")
    first = os.stat(path)
    changes = {"time": 1}
    real_stat = os.stat

    class Creation:  # os.stat as Windows reports it: st_ctime_ns is when the file was made
        def __init__(self, info):
            self._info = info

        def __getattr__(self, name):
            return {"st_ctime_ns": first.st_ctime_ns, "st_mtime_ns": first.st_mtime_ns}.get(name, getattr(self._info, name, None))

    def rewrite(data, change):
        with open(path, "r+b") as stream:
            stream.write(data)
        changes["time"] = change
    seen = []
    with mock.patch.object(harness, "WINDOWS", True, create=True), \
            mock.patch.object(inventory_module, "windows_change_time", lambda p: changes["time"]), \
            mock.patch.object(harness.os, "stat", lambda p, *a, **k: Creation(real_stat(p, *a, **k))):
        seen.append(harness._sha256(str(path)))
        rewrite(b"BBBB", 2)
        seen.append(harness._sha256(str(path)))
        rewrite(b"CCCC", None)
        seen.append(harness._sha256(str(path)))
        rewrite(b"DDDD", None)
        seen.append(harness._sha256(str(path)))
    expected = [hashlib.sha256(data).hexdigest() for data in (b"AAAA", b"BBBB", b"CCCC", b"DDDD")]
    evidence["windows_digest_cache"] = {"matches": [a == b for a, b in zip(seen, expected)]}
    ctx.equal("on Windows an equal-length rewrite that keeps the mtime is hashed again by its ChangeTime, and a file "
              "whose ChangeTime cannot be read is hashed again every time", seen, expected)


def normalization_tests(ctx, check, evidence):
    """B8 (third review): the run-varying parts of an assertion's name, UUIDs, long hex identifiers, long
    numbers, timestamps, loopback ports and temporary paths, become placeholders when the registry is
    derived and when a run is checked, so each counts by its normalized name. Astra's counterexample, a
    Windows CORE-048 run without two of its Admin operation responses, is refused."""
    import assertions
    registry = json.loads((ctx.root / "ci/assertions.json").read_text(encoding="utf-8"))
    raw = [f"fixed Admin response /admin/v1/operations/{uuid.uuid4()}" for _ in range(2)]
    normalized = getattr(assertions, "normalized", lambda name: name)
    required = {normalized(raw[0]): 2}
    passed = [{"name": name, "passed": True} for name in raw]
    ctx.check("two runs' differing UUIDs answer for one normalized name, counted",
              len(required) == 1 and check.unanswered(required, passed) == []
              and check.unanswered(required, passed[:1]) != [])
    samples = {"command operator media snapshot invalid-62 /Users/someone/.yk41/tmp/yc-q2wn_n37/media/outside/private "
               "from-input file rejects": "<tmp>/media/outside/private",
               "D:\\yuki-v41\\windows\\tmp\\yc-1czgpohc\\media\\outside\\private": "<tmp>\\media\\outside\\private",
               '"expected_revision": 226030489350706, "base_url": "http://127.0.0.1:42939/v1"': "<id>",
               "at 2026-12-06T08:37:07+00:00 with 0123456789abcdef0123": "<time>"}
    shapes = {name: normalized(name) for name in samples}
    ctx.check("temporary paths, long numbers, loopback ports, timestamps and long hex identifiers become placeholders",
              all(part in shapes[name] for name, part in samples.items())
              and "127.0.0.1:<port>" in shapes['"expected_revision": 226030489350706, "base_url": "http://127.0.0.1:42939/v1"']
              and shapes["at 2026-12-06T08:37:07+00:00 with 0123456789abcdef0123"] == "at <time> with <id>"
              and all(normalized(value) == value for value in shapes.values()))
    # What a Windows run must pass: CORE-048's own Windows entry, or every platform's while it has none.
    windows = check.required_assertions("CORE-048", "windows")[0]
    operations = next((name for name in windows if name.startswith("fixed Admin response /admin/v1/operations/")), None)

    def instance(name):  # a name as a run would print it: each placeholder a value of its own
        # <id> stands for a hex identifier or a number of any length past the threshold: 15 or 16 digits alike.
        values = {"<uuid>": lambda: str(uuid.uuid4()),
                  "<id>": lambda: (uuid.uuid4().hex, str(10 ** 14 + uuid.uuid4().int % 10 ** 16))[uuid.uuid4().int % 2],
                  "<port>": lambda: str(40000 + uuid.uuid4().int % 20000), "<time>": lambda: "2026-12-06T00:00:00Z",
                  "<tmp>": lambda: "/var/tmp/yc-" + uuid.uuid4().hex[:8]}
        return re.sub(r"<(uuid|id|port|time|tmp)>", lambda m: values[m.group(0)](), name)
    full = [{"name": instance(name), "passed": True} for name, count in windows.items() for _ in range(count)]
    short = [a for a in full if not a["name"].startswith("fixed Admin response /admin/v1/operations/")]
    evidence["normalized_names"] = {"operations": operations, "count": windows.get(operations), "removed": len(full) - len(short),
                                    "missing": check.unanswered(windows, short)}
    ctx.check("a Windows CORE-048 run that passes what its runs passed is answered in full, run-varying names and all",
              operations is not None and windows[operations] >= 2 and check.unanswered(windows, full) == [])
    ctx.check("without two of its Admin operation responses it is refused, naming them",
              any(line.startswith("fixed Admin response /admin/v1/operations/") for line in check.unanswered(windows, short)))
    names = [name for entry in registry["platforms"].values() for counts in entry.values() for name in counts]
    ctx.check("every name ci/assertions.json requires is normalized, so no run-varying text or host path is required",
              names and all(normalized(name) == name for name in names)
              and not any(place in name for name in names for place in (str(Path.home()), "/Users/", "C:\\Users\\")))


def derivation_tests(ctx, base, evidence):
    """S1 (third review): ci/assertions.py records each source run's case digest, and refuses to intersect
    runs of one card on one platform that ran different versions of its case."""
    import assertions
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {"rust": False}})
    case = "tests/cases/FIX-A.py"

    def run(folder, case_sha, names):
        folder = resolved(folder)
        manifest = {"card": "FIX-A", "status": "verified", "platform": "macOS-26.0-arm64-arm-64bit",
                    "source": {"commit": "f" * 40, "files": {case: case_sha}},
                    "assertions": [{"name": name, "passed": True} for name in names]}
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return folder
    one, two = "1" * 64, "2" * 64
    same = [run(base / "same-a", one, ["kept", f"id {uuid.uuid4()}"]), run(base / "same-b", one, ["kept", f"id {uuid.uuid4()}"])]
    mixed = [run(base / "mixed-a", one, ["kept"]), run(base / "mixed-b", two, ["kept"])]
    outcomes = {}
    with mock.patch.object(assertions, "ROOT", repo), mock.patch.object(assertions, "REGISTRY", repo / "ci/assertions.json"):
        for label, folders in (("one case version", same), ("two case versions", mixed)):
            try:
                assertions.derive(folders)
                written = json.loads((repo / "ci/assertions.json").read_text(encoding="utf-8"))
                outcomes[label] = {"platforms": written["platforms"]["FIX-A"],
                                   "from": written["derived_from"]["FIX-A"]["macos"]}
            except SystemExit as stop:
                outcomes[label] = {"refused": str(stop)}
    evidence["derivation"] = outcomes
    ctx.check("a derivation records each source run's case digest, and counts a run-varying name by its normalized form",
              "refused" not in outcomes["one case version"]
              and [r.get("case_sha256") for r in outcomes["one case version"]["from"]] == [one, one]
              and outcomes["one case version"]["platforms"]["macos"].get("id <uuid>") == 1)
    ctx.check("runs of different case versions on one platform are refused, never intersected",
              "case" in (outcomes["two case versions"].get("refused") or ""))


def superseded_tests(ctx, check, budget, base, evidence):
    """B14 (third review): a footprint pass that rebuilt keeps its superseded stages, marked so. The
    footprint's check takes stage order and final artifacts from the effective stages, and peak, time and
    each post_cleanup from every attempt: Astra's counterexample, a measured fixture footprint with a
    superseded cold attempt added, passes, and a superseded stage over H fails it."""
    measured = base / "measured"
    path, record = measured / "cold-warm-footprint.json", measured / "rust-build.json"
    if not path.is_file() or not record.is_file():
        ctx.check("the warning-line reclaim group left a measured fixture footprint to check", False)
    footprint, build = (json.loads(p.read_text(encoding="utf-8")) for p in (path, record))
    policy = json.loads((base / "host/policy.json").read_text(encoding="utf-8"))

    def with_superseded(change=None):
        edited = json.loads(json.dumps(footprint))
        cold = edited["passes"]["cold"]
        attempt = [dict(json.loads(json.dumps(stage)), superseded=True, units=None) for stage in cold["stages"][2:]]
        if change:
            change(attempt[0])
        cold["stages"] = cold["stages"][:2] + attempt + cold["stages"][2:]
        cold["peak_observed"] = max(s["peak_observed"] for s in cold["stages"])
        cold["seconds"] = round(sum(s["seconds"] for s in cold["stages"]), 3)
        return edited

    def over_h(stage):
        stage["peak_observed"] = policy["hard_limit_bytes"] + 1
    verdicts = {}
    for label, edited in (("a superseded attempt", with_superseded()), ("a superseded attempt over H", with_superseded(over_h))):
        collector = Collector(ctx.root)
        with mock.patch.dict(os.environ, {"YUKI_V4_HOST": footprint["host"]}):
            try:
                footprint_tests(collector, budget, policy, build, edited)
            except Exception as error:
                collector.failed.append(f"{type(error).__name__}: {error}")
        verdicts[label] = collector.failed
    evidence["superseded_attempts"] = verdicts
    ctx.equal("a footprint whose cold pass rebuilt is checked on its effective stages, every attempt's peak, time and "
              "post_cleanup counted", verdicts["a superseded attempt"], [])
    ctx.check("and a superseded stage over H still fails it", "no stage observed more than H" in verdicts["a superseded attempt over H"])


def stage_over_h_tests(ctx, budget, policy, evidence):
    """B12 (second review): once any observation before a stage's work is over H, the work never runs in
    that stage, even when its reclaim brings the host back under H; the reclaim itself still runs."""
    h = policy["hard_limit_bytes"]
    samples = iter([h + 1] + [h - 1] * 10000)
    ran, reclaimed = [], []
    record = budget.stage("fixture:over-h-once", lambda: ran.append(1), lambda: next(samples), policy,
                          reclaim=lambda: reclaimed.append(1) or {}, interval=0.002)
    evidence["over_h_once"] = {"observations": [o["bytes"] for o in record["observations"]], "ran": bool(ran),
                               "reclaimed": bool(reclaimed), "status": record["status"], "problems": record["problems"]}
    ctx.check("a stage first observed over H never runs its work, though its reclaim brings the host under H",
              not ran and reclaimed and record["status"] == "fail" and record["pre_stage"] == h - 1
              and any("over H" in p for p in record["problems"]))


class Collector:
    """A case context that records each check instead of stopping at the first that fails."""

    def __init__(self, root):
        self.root, self.passed, self.failed = root, [], []

    def check(self, name, condition):
        (self.passed if condition else self.failed).append(name)

    def equal(self, name, actual, expected):
        self.check(name, actual == expected)


def native_layout_tests(ctx, check, base, evidence):
    """B9 and S1 (second review): the same native triple, implicit or named outright. Cargo builds into
    <profile> or <triple>/<profile>; the checks of this run's prepare take every binary's path from
    the build record, so both pass, and packaging reads the binary the record names."""
    import host_candidate
    results = evidence["native_layouts"] = {}
    for label, text in (("implicit", None), ("explicit", f'[build]\ntarget = "{NATIVE}"\n')):
        folder = resolved(base / label)
        repo = fixture_repo(ctx, folder / "repo", {"FIX-R": {"release": True}})
        tools = fake_toolchain(folder / "tools")
        with fixture_env(ctx, tools, folder / "target") as target:
            if text:
                (cargo_home(target) / "config.toml").write_text(text, encoding="utf-8")
            built = card(check, repo, "FIX-R", folder / "built")
            path = folder / "built/rust-build.json"
            build = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
            prepare = Collector(ctx.root)
            if build:
                matrix_tests(prepare, build, {})
            service = ((build or {}).get("binaries") or {}).get("service") or {}
            members = {"rust-build.json": path.read_bytes() if path.is_file() else b"{}",
                       "host-delegation.json": json.dumps({"binary_sha256": service.get("sha256"),
                                                           "host_idl_sha256": "0" * 64}).encode(),
                       "sdk-distributions/candidate.json": b"{}"}
            try:
                host_candidate.tested_contents(lambda name: members[name], "ci", card="CORE-032")
                packaged = "packaged"
            except Exception as error:
                packaged = f"{type(error).__name__}: {error}"
        results[label] = {"outcome": outcome(built), "service": service.get("path"), "failed": prepare.failed,
                          "passed": len(prepare.passed), "packaging": check_portable(packaged)}
    ctx.check("with the native triple implicit or named outright, the card verifies and every check of its "
              "prepare passes, each binary's path read from the build record",
              all(verified({"status": r["outcome"]["status"]}) and r["passed"] and not r["failed"] for r in results.values())
              and results["explicit"]["service"] == f"{NATIVE}/ci/yuki-core{EXE}")
    ctx.check("packaging reads the service binary its build record names, implicit or explicit",
              all(r["packaging"].startswith("ValueError: host interface differs") for r in results.values()))


def check_portable(text):
    return sys.modules["budget"].portable(text)


def real_cargo_tests(ctx, check, base, evidence):
    """K00 against a real cargo 1.96: while it builds, even a cleaner that expires every generation
    keeps the one it holds, fingerprints and all; once it has finished, the generation is emptied, its
    lock files kept, and cargo builds there again."""
    crate = resolved(base / "crate")
    (crate / "src").mkdir()
    (crate / "Cargo.toml").write_text('[package]\nname = "lock-probe"\nversion = "0.0.0"\nedition = "2021"\n',
                                      encoding="utf-8")
    (crate / "src/lib.rs").write_text("", encoding="utf-8")
    (crate / "build.rs").write_text(LOCKING_BUILD, encoding="utf-8")
    shutil.copyfile(ctx.root / "rust-toolchain.toml", crate / "rust-toolchain.toml")
    target = base / "target"
    env = dict(os.environ, RUSTUP_TOOLCHAIN=tomllib.loads(
        (ctx.root / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"])
    command = ["cargo", "build", "--offline", "--target-dir", str(target)]
    process = subprocess.Popen(command, cwd=crate, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 300
        while not (base / "started").exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        ctx.check("a real cargo build is running", (base / "started").exists() and process.poll() is None)
        locks = sorted(p.name for p in (target / "debug").glob(".cargo*lock"))
        before = tree(target / "debug")
        during = check.clear_generations(target)
        after = tree(target / "debug")
    finally:
        (base / "go").write_bytes(b"")
        output, _ = process.communicate(timeout=300)
    released = check.clear_generations(target)
    emptied = tree(target / "debug")
    again = subprocess.run(command, cwd=crate, env=env, capture_output=True, timeout=300)
    evidence["real_cargo"] = {"locks": locks, "while_building": during, "once_finished": released,
                              "left": emptied, "exit_code": process.returncode, "rebuilt": again.returncode}
    ctx.check("cargo holds its build-directory locks while it builds", ".cargo-lock" in locks)
    ctx.check("a cleaner keeps the generation a running cargo holds, every fingerprint included",
              during["in_use"] == ["debug"] and not during["removed"] and after == before)
    ctx.equal("the build finishes", process.returncode, 0)
    ctx.check("once cargo has finished, the expired generation is emptied, cargo's lock files kept",
              released["removed"] == ["debug"] and emptied == locks)
    ctx.equal("cargo builds again in the emptied generation", again.returncode, 0)


def bench_tests(ctx, budget, base, evidence):
    """B8 (second review): an owner runs only argv[0] whose bytes are those of the binary it was given,
    checked when it starts and at each command, so a named copy with the same bytes runs and another
    build never does. The retrieval benchmark starts its owner on the release binary from the first
    command; both benchmarks take their source from a build record whose source is the checkout's."""
    from tests.harness import service as harness
    from ci.source import source_identity
    target = resolved(base / "target")
    for relative, data in (("ci/yuki-core" + EXE, b"fixture service"), ("release/yuki-core" + EXE, b"fixture release")):
        (target / relative).parent.mkdir(parents=True, exist_ok=True)
        (target / relative).write_bytes(data)
    checkout = source_identity(ctx.root)

    def record(folder, tree):
        folder = resolved(folder)
        body = {"binaries": {role: {"path": f"{profile}/yuki-core{EXE}",
                                    "sha256": hashlib.sha256((target / profile / ("yuki-core" + EXE)).read_bytes()).hexdigest()}
                             for role, profile in (("service", "ci"), ("release", "release"))},
                "source": {"commit": "f" * 40, "tree_sha256": tree, "dirty": False}}
        data = json.dumps(body).encode()
        (folder / "rust-build.json").write_bytes(data)
        (folder / "manifest.json").write_text(json.dumps({"status": "verified", "artifacts": {
            "rust-build.json": hashlib.sha256(data).hexdigest()}}), encoding="utf-8")
        return folder / "rust-build.json"
    same, other = record(base / "same", checkout["tree_sha256"]), record(base / "other", "0" * 64)
    ran = []

    class Started(Exception):
        pass

    def run(argv, *args, **kwargs):
        ran.append(("command", Path(argv[0]).name))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    def popen(argv, *args, **kwargs):
        ran.append(("start", Path(argv[0]).name))
        raise Started()
    stub = types.SimpleNamespace(root=ctx.root, write=lambda *a: None, equal=lambda *a: None, check=lambda *a: None)
    outcomes = {}

    def attempt(label, action):
        before = len(ran)
        try:
            action()
            outcomes[label] = "ran"
        except Started:
            outcomes[label] = "started"
        except Exception as error:
            outcomes[label] = type(error).__name__
        if len(ran) > before:
            outcomes[label] += " " + ",".join(name for _, name in ran[before:])
    with mock.patch.dict(os.environ, {"YUKI_RUST_BUILD": str(same), "CARGO_TARGET_DIR": str(target)}), \
            mock.patch.object(harness.subprocess, "run", run), mock.patch.object(harness.subprocess, "Popen", popen):
        owner = harness.Service(stub, base / "data")
        copy = base / ("named-copy" + EXE)
        shutil.copyfile(owner.binary, copy)
        owner.argv[0] = str(copy)
        attempt("a named copy with the same bytes", lambda: owner.command("version"))
        another = base / ("another-build" + EXE)
        another.write_bytes(b"another build")
        owner.argv[0] = str(another)
        attempt("another build at argv[0], a command", lambda: owner.command("version"))

        def start():
            with owner.running():
                pass
        attempt("another build at argv[0], the owner's start", start)
        given = harness.Service(stub, base / "given")
        given.binary = another
        given.argv[0] = str(another)
        attempt("a binary given outright", lambda: given.command("version"))
    evidence["owner_argv"] = {"outcomes": outcomes, "ran": ran}
    ctx.equal("an owner runs a named copy that has the bytes of the binary it was given",
              outcomes["a named copy with the same bytes"], "ran " + copy.name)
    ctx.check("and refuses another build at argv[0], at each command and at its start, before it runs",
              outcomes["another build at argv[0], a command"] in ("RuntimeError", "ValueError")
              and outcomes["another build at argv[0], the owner's start"] in ("RuntimeError", "ValueError"))
    ctx.equal("a binary a caller gives an owner outright runs as given",
              outcomes["a binary given outright"], "ran " + another.name)

    # The retrieval benchmark: its owner, from the first command, and its source.
    sys.path.insert(0, str(ctx.root / "bench/retrieval"))
    stub_matrix = types.ModuleType("vec1_matrix")  # the real one needs POSIX's resource module
    stub_matrix.D, stub_matrix.K, stub_matrix.PACK, stub_matrix.seed = 4, 2, lambda v: b"", lambda i: [0.0] * 4
    given = {}

    class Recorded(Exception):
        pass

    def owner_class(*args, **kwargs):
        given.update(args=[str(a) for a in args[1:]], profile=kwargs.get("profile"))
        raise Recorded()
    found = {}
    try:
        with mock.patch.dict(sys.modules, {"vec1_matrix": stub_matrix}), \
                mock.patch.dict(os.environ, {"YUKI_RUST_BUILD": str(same), "CARGO_TARGET_DIR": str(target)}):
            spec = importlib.util.spec_from_file_location("core_matrix_fixture", ctx.root / "bench/retrieval/core_matrix.py")
            matrix = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(matrix)
            out = resolved(base / "retrieval")
            (out / "report.json").write_text(json.dumps({"rows": []}), encoding="utf-8")  # vec1_matrix.py's rows
            with mock.patch.object(matrix, "Owner", owner_class), \
                    mock.patch.object(matrix.tempfile, "mkdtemp", lambda **kw: str(resolved(base / "retrieval-data"))):
                try:
                    matrix.main(["--out", str(out / "run"), "--vec1-report", str(out / "report.json"), "--sizes", "1",
                                 "--build", str(same)])
                except Recorded:
                    found["build"] = json.loads((out / "run/build.json").read_text(encoding="utf-8"))
                try:
                    matrix.main(["--out", str(out / "other"), "--vec1-report", str(out / "report.json"), "--sizes", "1",
                                 "--build", str(other)])
                    found["other"] = "ran"
                except Recorded:
                    found["other"] = "ran"
                except Exception as error:
                    found["other"] = f"{type(error).__name__}: {error}"
    except Exception as error:
        found["error"] = f"{type(error).__name__}: {error}"
    finally:
        sys.path.remove(str(ctx.root / "bench/retrieval"))
    long_work = subprocess.run([sys.executable, str(ctx.root / "bench/long_work_matrix.py"), "rust",
                                str(base / "long-work"), "--build", str(other)],
                               env=dict(os.environ, CARGO_TARGET_DIR=str(target)), capture_output=True, text=True,
                               timeout=120)
    doc = (ctx.root / "docs/benchmarks/long-work-matrix.md").read_text(encoding="utf-8")
    evidence["benchmarks"] = {"retrieval_owner": given, "retrieval": {k: check_portable(str(v)) for k, v in found.items()},
                              "long_work": {"exit_code": long_work.returncode, "stderr": check_portable(long_work.stderr[-400:]),
                                            "works": tree(base / "long-work")}}
    ctx.check("the retrieval benchmark starts its owner on the release binary from the first command",
              given.get("profile") == "release")
    ctx.check("it takes its source from the verified build record, refusing one whose source is not the checkout's",
              (found.get("build") or {}).get("source_tree_sha256") == checkout["tree_sha256"]
              and (found.get("build") or {}).get("source_commit") == "f" * 40 and "source" in found.get("other", ""))
    ctx.check("the long-work benchmark refuses a build record whose source is not the checkout's, before any work",
              long_work.returncode != 0 and "source" in long_work.stderr
              and not any(name.startswith("work-") for name in (tree(base / "long-work") or [])))
    ctx.check("the long-work reproduction names the build record it runs",
              "bench/long_work_matrix.py rust C-output --build" in doc)


def ext031_tests(ctx, base, evidence):
    """B10 (second review): the published EXT-031 witness replays through the new entry. consume-ext031.py
    places the hash-verified candidate where the frozen harness at the witness's pinned commit looks,
    which it learns by reading that harness. Run here without a network, Windows or a cargo build: the
    pinned harness, as the committed copy carries it, finds the candidate the entry placed."""
    witness = json.loads((ctx.root / "fixtures/media/ext031-windows-main.json").read_text(encoding="utf-8"))
    copy = ctx.root / "fixtures/media/ext031-frozen-harness.json"
    frozen = json.loads(copy.read_text(encoding="utf-8")) if copy.is_file() else {"commit": None, "files": {}}
    source = resolved(base / "source")
    blobs = {}
    for name, entry in frozen["files"].items():
        data = entry["text"].encode("utf-8")
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(data)
        blobs[name] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == entry["git_blob"]
    pinned = subprocess.run(["git", "-C", str(ctx.root), "rev-parse", "--verify", "--quiet",
                             f"{witness['core']}^{{commit}}"], capture_output=True, text=True)
    git = {}
    if pinned.returncode == 0:  # a checkout holds the commit's objects; a snapshot carries the copy alone
        for name, entry in frozen["files"].items():
            found = subprocess.run(["git", "-C", str(ctx.root), "rev-parse", f"{witness['core']}:{name}"],
                                   capture_output=True, text=True)
            git[name] = found.stdout.strip() == entry["git_blob"]
    w = resolved(base / "witness")
    candidate = b"the hash-verified Windows candidate"
    try:
        import frozen_harness
        placed = frozen_harness.place(source, w, candidate)
    except Exception as error:
        placed = {"error": f"{type(error).__name__}: {error}"}
    looks = None
    if (source / "tests/harness/service.py").is_file():
        spec = importlib.util.spec_from_file_location("ext031_frozen_service", source / "tests/harness/service.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        looks = Path(module.Service(types.SimpleNamespace(root=w), w / "probe").binary)
    where = Path(placed["path"]) if "path" in placed else None
    evidence["ext031_witness"] = {"core": witness["core"], "copy_commit": frozen["commit"], "blobs": blobs, "git": git,
                                  "placed": {k: (Path(v).relative_to(w).as_posix() if k == "path" else v)
                                             for k, v in placed.items() if k != "environment"},
                                  "looks": looks.relative_to(w).as_posix() if looks else None}
    ctx.check("the committed copy is the frozen harness the published witness pins, blob for blob",
              frozen["commit"] == witness["core"] and set(blobs) == {"tests/harness/service.py", "tests/harness/compact.py"}
              and all(blobs.values()) and all(git.values()))
    ctx.check("the entry places the candidate where that harness's own owner looks: target/debug for 0ef956a9",
              where is not None and looks is not None and where == looks and where.read_bytes() == candidate
              and where.parent.relative_to(w).as_posix() == "target/debug" and placed.get("layout") == "profile")


def stage_named(build, name):
    return next((s for s in build["stages"] if s["name"] == name), None)


def matrix_tests(ctx, build, evidence):
    """The prepare's compiler modes as cargo reported them: clippy checks metadata only, the test
    harness and the service binary are separate executables, every one under the ci profile, and
    release only for a card that packages, benchmarks or releases."""
    cards = json.loads((ctx.root / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    declared = tomllib.loads((ctx.root / "Cargo.toml").read_text(encoding="utf-8"))["profile"]
    stages = {s["name"]: s for s in build["stages"]}
    ctx.equal("the prepare runs the taskbook's stages in order", [s["name"] for s in build["stages"]],
              ["rust-format", "rust-clippy", "rust-test-build", "rust-writer-tests", "rust-build", "rust-release"])
    for name, stage in stages.items():
        if name != "rust-format":
            wanted = "release" if name == "rust-release" else "ci"
            ctx.check(f"{name} builds under the {wanted} profile",
                      stage["profile"] == wanted and stage["command"][stage["command"].index("--profile") + 1] == wanted)
    clippy = stages["rust-clippy"]["yuki_core"]
    ctx.check("clippy checks yuki-core's code and tests and writes metadata only",
              {a["test"] for a in clippy} == {False, True} and all(a["metadata_only"] for a in clippy))
    harness = [a for a in stages["rust-test-build"]["yuki_core"] if a["test"] and a["executable"]]
    ran = [a for a in stages["rust-writer-tests"]["yuki_core"] if a["test"]]
    service = [a for a in stages["rust-build"]["yuki_core"] if a["executable"]]
    release = [a for a in stages["rust-release"]["yuki_core"] if a["executable"]]
    # Every path as the build record names it: <profile>/..., or <triple>/<profile>/... for an explicit target.
    binaries = build["binaries"]
    ci, released = (Path(binaries[role]["path"]).parent for role in ("service", "release"))
    ctx.check("the build record puts the service binary under ci and the release binary under release, one target",
              ci.name == "ci" and released.name == "release" and ci.parent == released.parent
              and ci.parent.as_posix() == (build["build_key"]["target"]["triple"] if build["build_key"]["target"]["explicit"]
                                           else "."))
    ctx.check("the test build makes one test harness under ci",
              len(harness) == 1 and harness[0]["executable"] == binaries["test"]["path"]
              and Path(harness[0]["executable"]).parent == ci / "deps")
    ctx.check("the tests that ran are that harness, not rebuilt",
              [(a["executable"], a["fresh"]) for a in ran] == [(harness[0]["executable"], True)])
    ctx.check("the service binary is a bin build under ci, not a test",
              [(a["kind"], a["test"], a["executable"]) for a in service] == [(["bin"], False, binaries["service"]["path"])]
              and Path(binaries["service"]["path"]).name == "yuki-core" + EXE)
    ctx.check("the ci profile's settings are the ones cargo used: no optimisation and no debuginfo",
              all(a["opt_level"] == "0" and a["debuginfo"] in (0, False) for a in harness + service)
              and declared["ci"]["debug"] == 0)
    ctx.check("release builds optimise for size without debug assertions",
              [(a["opt_level"], a["debug_assertions"], a["executable"]) for a in release]
              == [("s", False, binaries["release"]["path"])] and Path(binaries["release"]["path"]).name == "yuki-core" + EXE)
    ctx.check("the test harness and the service binary are different files with different bytes",
              binaries["test"]["path"] != binaries["service"]["path"]
              and len({binaries[r]["sha256"] for r in ("test", "service", "release")}) == 3)
    ctx.check("each binary is recorded with the digest it had when cargo reported it",
              all(binaries[r]["sha256"] == next(a["sha256"] for a in stage if a["executable"] == binaries[r]["path"])
                  for r, stage in (("service", service), ("release", release), ("test", harness))))
    dockerfile = (ctx.root / "deploy/core.Dockerfile").read_text(encoding="utf-8")
    docker = [line.strip() for line in dockerfile.splitlines() if "cargo build" in line]
    ctx.check("the image compiles yuki-core only as a release build", docker and all("--release" in l for l in docker))
    evidence.update({
        "declared": declared,
        "environment": {"CARGO_INCREMENTAL": os.environ.get("CARGO_INCREMENTAL"),
                        "CARGO_BUILD_JOBS": os.environ.get("CARGO_BUILD_JOBS"),
                        "CARGO_TARGET_DIR": os.environ.get("CARGO_TARGET_DIR")},
        "stages": [{k: s.get(k) for k in ("name", "mode", "profile", "command", "units", "yuki_core")}
                   for s in build["stages"]],
        "binaries": binaries,
        "release_cards": sorted(c for c, s in cards.items() if s.get("release")),
        "release_rule": "release builds only for cards that package, benchmark or release; every other "
                        "stage builds under ci",
        "docker": {"file": "deploy/core.Dockerfile", "commands": docker, "profile": "release",
                   "k16": "ci/docker-build.py builds the image in the host's slot, in a K16 stage that observes "
                          "Docker's own usage with the host and refuses before it compiles when that usage cannot "
                          "be observed or would pass H"},
        "compiler_graphs": "clippy, the test harness and the service binary are separate compiler units even "
                           "under one profile"})


def service_tests(ctx, build):
    """Cases run the service binary the prepare made, the one cargo reported, and it starts as the
    owner. Its SQLite build is the record check.py requires of a Rust card."""
    from tests.harness.service import Service
    owner = Service(ctx, ctx.working / "owner")
    ctx.equal("cases run the service binary the prepare made, by its bytes",
              hashlib.sha256(owner.binary.read_bytes()).hexdigest(), build["binaries"]["service"]["sha256"])
    owner.command("init", "--memory-mode", "lexical-only")
    with owner.running():
        ctx.write("sqlite-build.json", owner.command("operator", "database-info"))


def footprint_tests(ctx, budget, policy, build, footprint):
    """This run measured its prepare cold, after every build generation was emptied, then warm on
    what cold left, each stage between its own K16 observations, on this host under this run's key,
    with the warning-line reclaim wherever a stage opened over the warning line. A pass that rebuilt
    keeps its superseded attempts: stage order and final artifacts are checked on its effective
    stages, and peak, time and each post_cleanup on every attempt."""
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    names = [s["name"] for s in build["stages"]]
    passes = footprint["passes"]
    effective = {label: [s for s in passes[label]["stages"] if not s.get("superseded")] for label in ("cold", "warm")}
    ctx.check("the footprint is this run's: this host, this build key",
              footprint["host"] == os.environ.get("YUKI_V4_HOST") and footprint["build_key_sha256"] == build["build_key_sha256"])
    ctx.equal("the cold and warm passes each measure every prepare stage",
              {label: [s["stage"] for s in effective[label]] for label in ("cold", "warm")},
              {"cold": names, "warm": names})
    ctx.check("each pass's peak and time count every attempt, superseded ones included",
              all(passes[label]["peak_observed"] == max(s["peak_observed"] for s in passes[label]["stages"])
                  and passes[label]["seconds"] == round(sum(s["seconds"] for s in passes[label]["stages"]), 3)
                  for label in ("cold", "warm")))
    ctx.check("cold began with no build generation left", passes["cold"]["cleared"]["kept"] == []
              and passes["cold"]["cleared"]["in_use"] == [])
    measured = [s for label in ("cold", "warm") for s in passes[label]["stages"]]
    ctx.check("every stage has its pre_stage, peak_observed and post_stage, and passed K16",
              all(s["status"] == "pass" and all(isinstance(s[k], int) for k in ("pre_stage", "peak_observed",
                                                                                 "post_stage"))
                  for s in measured))
    ctx.check("every stage keeps its post_cleanup, and its K16 record, as written to disk, validates",
              all(isinstance(s.get("post_cleanup"), int) and isinstance(s.get("record"), dict)
                  and budget.validate(s["record"], policy) == [] and s["record"]["post_cleanup"] == s["post_cleanup"]
                  for s in measured))
    ctx.check("no stage observed more than H", all(s["peak_observed"] <= h for s in measured))
    ctx.check("every stage that opened over the warning line ran the warning-line reclaim",
              all(s["reclaim"] is not None for s in measured if s["opened"] > warn))
    compiling = [n for n in names if n not in ("rust-format", "rust-writer-tests")]
    cold = {s["stage"]: s for s in effective["cold"]}
    warm = {s["stage"]: s for s in effective["warm"]}
    ctx.check("cold compiles in every compiling stage", all(cold[n]["units"]["compiled"] > 0 for n in compiling))
    ctx.check("warm compiles nothing", all(warm[n]["units"]["compiled"] == 0 for n in compiling))
    ctx.equal("warm ends with the binaries cold built", passes["warm"]["binaries"], passes["cold"]["binaries"])


def run(ctx):
    sys.path.insert(0, str(ctx.root / "ci/v4"))
    sys.path.insert(0, str(ctx.root / "ci"))
    import budget
    import check
    import suite
    policy = budget.load_policy()
    base = resolved(ctx.working / "fixtures")
    reuse, keys, matrix = {}, {}, {}
    build = footprint = None
    build_path, footprint_path = ctx.output / "rust-build.json", ctx.output / "cold-warm-footprint.json"

    def this_run():
        nonlocal build, footprint
        build = json.loads(build_path.read_text(encoding="utf-8"))
        ctx.check("this run prepared and measured its own build, never another card's",
                  build["card"] == "CORE-061" and footprint_path.is_file())
        footprint = json.loads(footprint_path.read_text(encoding="utf-8"))
        matrix_tests(ctx, build, matrix)
        keys["current"] = build["build_key"]
        keys["current_sha256"] = build["build_key_sha256"]
        ctx.equal("this run's build key has exactly the schema's fields", sorted(build["build_key"]),
                  sorted(keys["schema"]["fields"]))
        tools = build["build_key"].get("native_tools") or {}
        ctx.check("this run's key names each native tool cargo and cc pick: where it resolved, its digest and version",
                  {"CC", "CXX", "AR", "LINKER"} <= set(tools) and isinstance((tools.get("CC") or {}).get("sha256"), str)
                  and all({"path", "sha256", "version"} <= set(t) for t in tools.values()))
        ctx.check("this run's build record names its source and the cargo configurations it read",
                  (build.get("source") or {}).get("tree_sha256") == build["build_key"]["source_tree_sha256"]
                  and isinstance(build.get("cargo_configs"), list))
        service_tests(ctx, build)
        footprint_tests(ctx, budget, policy, build, footprint)
    failed = each(ctx, [
        ("environment", lambda: environment_tests(ctx, check)),
        ("profiles", lambda: matrix.update(profiles=profile_tests(ctx))),
        ("build-key schema", lambda: keys.update(schema_tests(ctx))),
        ("calibration", lambda: matrix.update(calibration=policy_tests(ctx))),
        ("binary location", lambda: matrix.update(binary_location=migration_tests(ctx, resolved(base / "location")))),
        ("K00 key invalidation", lambda: invalidation_tests(ctx, check, base / "invalidation", reuse)),
        ("K00 explicit target", lambda: layout_tests(ctx, check, base / "layout", reuse)),
        ("K00 native target named outright", lambda: native_layout_tests(ctx, check, base / "native-layout", reuse)),
        ("K00 cargo configuration scope", lambda: config_scope_tests(ctx, check, base / "config-scope", reuse)),
        ("K00 prepare once", lambda: prepare_once_tests(ctx, check, suite, base / "once", reuse)),
        ("K00 binary identity", lambda: binary_tests(ctx, check, base / "binary", reuse)),
        ("K00 fresh binary digests", lambda: fresh_digest_tests(ctx, check, base / "fresh-digests", reuse)),
        ("K00 deleted assertion", lambda: assertion_tests(ctx, check, base / "assertion", reuse)),
        ("K00 platform assertions", lambda: platform_assertion_tests(ctx, check, budget, base / "platform", reuse)),
        ("K00 assertion registry", lambda: registry_tests(ctx, check)),
        ("K00 generations", lambda: generation_tests(ctx, check, base / "generations", reuse)),
        ("K00 unlock before delete", lambda: unlock_tests(ctx, check, budget, base / "unlock", reuse)),
        ("K00 lock order", lambda: lock_order_tests(ctx, check, base / "lock-order", reuse)),
        ("K00 escapes", lambda: escape_tests(ctx, check, base / "escapes", reuse)),
        ("K00 source change", lambda: source_tests(ctx, check, base / "source", reuse)),
        ("K00 generation in use", lambda: in_use_tests(ctx, check, base / "in-use", reuse)),
        ("K00 suite footprint", lambda: suite_footprint_tests(ctx, check, suite, budget, base / "suite", reuse)),
        ("K00 suite keeps its build", lambda: suite_keep_tests(ctx, check, suite, budget, base / "suite-keep", reuse)),
        ("K00 warning-line reclaim", lambda: reclaim_tests(ctx, check, budget, base / "reclaim", reuse)),
        ("K00 inherited slot", lambda: inherited_tests(ctx, budget, base / "inherited", reuse)),
        ("K00 over H once", lambda: stage_over_h_tests(ctx, budget, policy, reuse)),
        ("K00 image build", lambda: docker_tests(ctx, base / "image", reuse)),
        ("K00 named pipe timeout", lambda: npipe_tests(ctx, reuse)),
        ("K00 reparse points", lambda: reparse_tests(ctx, check, base / "reparse", reuse)),
        ("K00 restored cache", lambda: restored_cache_tests(ctx, check, base / "restored", reuse)),
        ("K00 cargo's native tools", lambda: tool_tests(ctx, check, base / "tools", reuse)),
        ("K00 harness checked first", lambda: harness_first_tests(ctx, check, base / "harness-first", reuse)),
        ("K00 retry keeps release", lambda: retry_tests(ctx, check, base / "retry", reuse)),
        ("K00 reclaim halts", lambda: halt_tests(ctx, budget, base / "halts", reuse)),
        ("K00 checked launches", lambda: launch_tests(ctx, reuse)),
        ("K00 Windows digest cache", lambda: digest_cache_tests(ctx, reuse)),
        ("K00 normalized names", lambda: normalization_tests(ctx, check, reuse)),
        ("K00 derivation by case version", lambda: derivation_tests(ctx, base / "derivation", reuse)),
        ("K00 superseded attempts", lambda: superseded_tests(ctx, check, budget, base / "reclaim", reuse)),
        ("K00 benchmarks", lambda: bench_tests(ctx, budget, base / "bench", reuse)),
        ("K00 EXT-031 witness", lambda: ext031_tests(ctx, base / "ext031", reuse)),
        ("K00 real cargo lock", lambda: real_cargo_tests(ctx, check, resolved(ctx.working / "cargo-lock"), reuse)),
        ("this run's prepare", this_run),
    ], budget.portable)
    keys["invalidation"] = reuse.get("invalidation")
    evidence = [portable_tree(budget, value) for value in (matrix, reuse, keys)]
    for name, value in zip(("profile-matrix.json", "prepared-reuse.json", "build-key.json"), evidence):
        ctx.write(name, value)
    workspace = budget.inventory.workspace()
    ctx.equal("no evidence this card writes names this machine's home directory or workspace",
              private_paths([evidence, footprint, [a["name"] for a in ctx.assertions]],
                            [str(Path.home()), str(workspace)]), [])
    if failed:
        ctx.write("group-failures.json", failed)
    ctx.equal("every group passed", failed, [])
    return evidence[0]
