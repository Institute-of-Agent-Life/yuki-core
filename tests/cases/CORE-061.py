"""Phase 0 Rust profiles and prepared-build reuse: CI builds with the taskbook's profiles in a
controlled environment, a prepared build is reused only under an identical build key that covers
every compiler input, a binary is the one cargo reported with the bytes it had then, a card answers
for the assertions ci/assertions.json requires of it on a shared build, expired build generations are
emptied under cargo's own locks and never through a link, and the footprint card measures its cold and
warm prepare stage by stage, with the warning-line reclaim, in every run that verifies it."""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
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
FIXTURE_ASSERTIONS = ["fixture assertion one", "fixture assertion two",
                      "the fixture owner starts the service binary cargo reported"]
# Every hit of `grep -rn "target/debug\|/debug/" ci bench tests` that never names the yuki-core binary.
DEBUG_PATHS = {
    "tests/cases/CORE-059.py": "fixture build trees the inventory sorts",
    "tests/cases/CORE-060.py": "fixture build trees the cleaner sorts",
    "tests/cases/CORE-032.py": "an external SDK consumer crate's own dev build",
    "tests/harness/control_sdk.py": "an external SDK consumer crate's own dev build",
    "tests/harness/handshake.py": "the installed SDK peer crate's own dev build",
    "ci/consume-ext015.py": "a witness pinned to a snapshot whose harness reads that folder",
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
        for case in config["tests"]:
            print("test store::tests::" + case + " ... ok")
elif args[0] == "build":
    service = harness.read_bytes() if "test-as-service" in config["faults"] else b"service " + version + source
    emit(["bin"], False, folder / ("yuki-core" + exe), service)
    if profile == "release" and "swap-service-during-release" in config["faults"]:
        ((target / triple / "ci") if triple else target / "ci").joinpath("yuki-core" + exe).write_bytes(
            b"test harness of another version")
print(json.dumps({"reason": "build-finished", "success": True}, separators=(",", ":")))
'''

# A stand-in for the docker CLI: docker.json beside it says what `docker system df` reports, or None
# when the daemon cannot be reached; every call is logged.
FAKE_DOCKER = r'''
import json, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
config = json.loads((here / "docker.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
with open(here / "docker-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args[:2] == ["system", "df"]:
    if config["df"] is None:
        print("Cannot connect to the Docker daemon", file=sys.stderr)
        sys.exit(1)
    for kind, size in config["df"].items():
        print(json.dumps({"Active": "1", "Reclaimable": "0B", "Size": size, "TotalCount": "1", "Type": kind}))
    sys.exit(0)
if args[:1] == ["build"]:
    sys.stdin.buffer.read()
    time.sleep(0.3)
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    print("sha256:" + "f" * 64)
    sys.exit(0)
sys.exit(2)
'''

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

def fixture_repo(ctx, path, cards, required=None, files=None):
    """A checkout check.py can run: the harness worker, a registry of fixture Rust cards that build
    nothing themselves, the assertions ci/assertions.json requires of each (FIXTURE_ASSERTIONS unless
    required names others), and the files a build key reads, plus files."""
    path = resolved(path)
    for name in ("tests/__init__.py", "tests/harness/__init__.py", "tests/harness/worker.py",
                 "tests/harness/network.py", "tests/harness/cargo_target.py"):
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ctx.root / name, path / name)
    lock = json.loads((ctx.root / "ci/checks.json").read_text(encoding="utf-8"))
    registry = {"format_version": 1, "python": lock["python"], "dependencies": [], "seed": 1,
                "clock": lock["clock"], "cards": {}}
    (path / "tests/cases").mkdir()
    for card, extra in cards.items():
        (path / "tests/cases" / (card + ".py")).write_text(FIXTURE_CASE, encoding="utf-8")
        registry["cards"][card] = dict({"case": f"tests/cases/{card}.py", "artifact": "fixture.json",
                                        "timeout_seconds": 60, "builds": False, "rust": True,
                                        "capabilities": ["fixture"]}, **extra)
    (path / "ci").mkdir()
    (path / "ci/checks.json").write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
    (path / "ci/assertions.json").write_text(json.dumps({"format_version": 1, "cards": {
        card: (required or {}).get(card, FIXTURE_ASSERTIONS) for card in cards}}, indent=2) + "\n", encoding="utf-8")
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
    free = lambda paths: {"held": {}, "incomplete_paths": []}  # noqa: E731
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
    """budget-policy.json stays calibration_pending: its source says so and it holds no measured number."""
    policy = json.loads((ctx.root / "ci/v4/budget-policy.json").read_text(encoding="utf-8"))
    source = (ctx.root / policy["source"]).read_bytes()
    audit = json.loads(source)
    ctx.equal("the runtime policy is the audit policy it names", hashlib.sha256(source).hexdigest(),
              policy["source_sha256"])
    calibration = audit["calibration"]
    ctx.check("calibration stays pending until CORE-061, EXT-072, EXT-073 and DESK-001 have all measured",
              calibration["status"] == "pending" and calibration["measured_at"] is None
              and set(calibration["owners"]) == {"CORE-061", "EXT-072", "EXT-073", "DESK-001"})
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
    Cargo.lock, the features, the toolchain, the target, the native SDK variables, the target or
    rustflags a cargo configuration sets, or a configuration file above the checkout."""
    results = evidence["invalidation"] = {}

    def variant(label, change=None, reuser="FIX-B", before=None, after=None):
        folder = resolved(base / label.replace(" ", "-"))
        repo = fixture_repo(ctx, folder / "repo", {"FIX-A": {}, "FIX-B": {}, "FIX-F": {"features": ["fixture"]}})
        tools = fake_toolchain(folder / "tools")
        with fixture_env(ctx, tools, folder / "target"), mock.patch.dict(os.environ, before or {}):
            anchor = card(check, repo, "FIX-A", folder / "anchor")
            if change:
                change(repo, tools, folder)
            with mock.patch.dict(os.environ, after or {}):
                reused = card(check, repo, reuser, folder / "reused", (folder / "anchor", anchor))
        results[label] = dict(outcome(reused), anchor=anchor["status"])

    def config(where, text):
        def change(repo, tools, folder):
            place = cargo_home(folder / "target") if where == "home" else folder / ".cargo"
            place.mkdir(parents=True, exist_ok=True)
            (place / "config.toml").write_text(text, encoding="utf-8")
        return change

    variant("same key")
    variant("toolchain", lambda repo, tools, folder: configure(tools, commit="b" * 40))
    variant("target", lambda repo, tools, folder: configure(tools, host=TRIPLE))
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
                          ("cargo home rustflags", "rustflags"), ("configuration above the checkout", "cargo_config")):
        ctx.check(f"a {change} change refuses the prepared build, naming {field}",
                  results[change]["status"] == "failed" and field in (results[change]["failure"] or ""))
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
              [".cargo-lock"])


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
              verified(second) and tree(target / "debug") == [".cargo-lock"])
    ctx.check("an expired generation a running cargo holds stays whole, and is reported in use",
              held_during == held_before and "release" in (second.get("generations") or {}).get("in_use", []))
    ctx.check("once the cargo has finished, it is emptied whole",
              verified(third) and tree(target / "release") == [".cargo-lock"]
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
              seen is not None and seen["listing"] == [".cargo-build-lock", ".cargo-lock"])
    ctx.check("cargo's lock files and the build directory stay: never deleted or made again",
              folder.is_dir() and all(kept.values()) and tree(folder) == [".cargo-build-lock", ".cargo-lock"])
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
    evidence["escapes"] = {"cleared": cleared, "through_a_linked_generation": outcome(through_directory),
                           "through_a_linked_stamp": outcome(through_stamp)}
    ctx.check("the cleaner never lists or empties a generation behind a link or junction, and reports it refused",
              listed == before and {"debug", TRIPLE} <= set(cleared.get("refused") or []))
    ctx.check("a card whose build generation is a link fails without stamping or building through it",
              through_directory["status"] == "failed" and after_directory == before)
    ctx.check("a card whose stamp path is a link fails without writing through it",
              through_stamp["status"] == "failed" and tree(elsewhere) == ["precious"]
              and (elsewhere / "precious").read_text(encoding="utf-8") == "keep")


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


def docker_tests(ctx, base, evidence):
    """B10: the image's build stage compiles Rust in Docker's builder, which K16 counts with the
    host: ci/docker-build.py, run as it is, observes the builder's own usage with the host in its K16
    stage, and refuses before it compiles when that usage cannot be observed or would pass H."""
    tools = resolved(base / "docker")
    (tools / "fake_docker.py").write_text(FAKE_DOCKER, encoding="utf-8")
    wrapper(tools, "docker", tools / "fake_docker.py")
    host = k16_host(ctx, base / "host")
    results = {}
    for label, df in (("unobservable", None),
                      ("observed", {"Images": "1.5GB", "Containers": "0B", "Local Volumes": "0B", "Build Cache": "250MB"}),
                      ("over H", {"Images": "4GB", "Containers": "0B", "Local Volumes": "0B", "Build Cache": "0B"})):
        (tools / "docker.json").write_text(json.dumps({"df": df}), encoding="utf-8")
        (tools / "docker-calls.jsonl").unlink(missing_ok=True)
        out = base / ("image-" + label.replace(" ", "-"))
        env = {k: v for k, v in os.environ.items() if k not in ("YUKI_V4_LEASE", "YUKI_RUST_BUILD")}
        env.update(k16_values(host, tools))
        process = subprocess.run([sys.executable, str(ctx.root / "ci/docker-build.py"), "--out", str(out)],
                                 env=env, capture_output=True, timeout=300)
        log = tools / "docker-calls.jsonl"
        stage = out / "k16-stage.json"
        record = json.loads(stage.read_text(encoding="utf-8")) if stage.is_file() else None
        results[label] = {"exit_code": process.returncode,
                          "calls": [json.loads(line)[:2] for line in log.read_text(encoding="utf-8").splitlines()]
                          if log.is_file() else [],
                          "k16": {k: record.get(k) for k in ("status", "pre_stage", "peak_observed", "problems")}
                          if record else None,
                          "observations": [o["bytes"] for o in record["observations"]] if record else []}
    evidence["docker"] = results

    def compiled(label):
        return any(call[:1] == ["build"] for call in results[label]["calls"])
    unobservable, observed, over = results["unobservable"], results["observed"], results["over H"]
    ctx.check("an image build whose builder usage cannot be observed is refused before it compiles",
              unobservable["exit_code"] != 0 and not compiled("unobservable") and unobservable["k16"] is not None
              and any("missing pre_stage" in p for p in unobservable["k16"]["problems"]))
    ctx.check("an image build whose builder would take the host over H is refused before it compiles",
              over["exit_code"] != 0 and not compiled("over H") and over["k16"] is not None
              and any("over H" in p for p in over["k16"]["problems"]))
    ctx.check("an observed image build compiles inside its K16 stage, the builder's usage counted with the host",
              observed["exit_code"] == 0 and compiled("observed") and observed["k16"] is not None
              and observed["k16"]["status"] == "pass" and len(observed["observations"]) >= 3
              and all(b >= 1_750_000_000 for b in observed["observations"]))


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
    ctx.check("the test build makes one test harness under ci",
              len(harness) == 1 and harness[0]["executable"].startswith("ci/deps/"))
    ctx.check("the tests that ran are that harness, not rebuilt",
              [(a["executable"], a["fresh"]) for a in ran] == [(harness[0]["executable"], True)])
    ctx.check("the service binary is a bin build under ci, not a test",
              [(a["kind"], a["test"], a["executable"]) for a in service] == [(["bin"], False, "ci/yuki-core" + EXE)])
    ctx.check("the ci profile's settings are the ones cargo used: no optimisation and no debuginfo",
              all(a["opt_level"] == "0" and a["debuginfo"] in (0, False) for a in harness + service)
              and declared["ci"]["debug"] == 0)
    ctx.check("release builds optimise for size without debug assertions",
              [(a["opt_level"], a["debug_assertions"], a["executable"]) for a in release]
              == [("s", False, "release/yuki-core" + EXE)])
    binaries = build["binaries"]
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


def footprint_tests(ctx, policy, build, footprint):
    """This run measured its prepare cold, after every build generation was emptied, then warm on
    what cold left, each stage between its own K16 observations, on this host under this run's key,
    with the warning-line reclaim wherever a stage opened over the warning line."""
    h, warn = policy["hard_limit_bytes"], policy["warning_bytes"]
    names = [s["name"] for s in build["stages"]]
    passes = footprint["passes"]
    ctx.check("the footprint is this run's: this host, this build key",
              footprint["host"] == os.environ.get("YUKI_V4_HOST") and footprint["build_key_sha256"] == build["build_key_sha256"])
    ctx.equal("the cold and warm passes each measure every prepare stage",
              {label: [s["stage"] for s in passes[label]["stages"]] for label in ("cold", "warm")},
              {"cold": names, "warm": names})
    ctx.check("cold began with no build generation left", passes["cold"]["cleared"]["kept"] == []
              and passes["cold"]["cleared"]["in_use"] == [])
    measured = [s for label in ("cold", "warm") for s in passes[label]["stages"]]
    ctx.check("every stage has its pre_stage, peak_observed and post_stage, and passed K16",
              all(s["status"] == "pass" and all(isinstance(s[k], int) for k in ("pre_stage", "peak_observed",
                                                                                 "post_stage"))
                  for s in measured))
    ctx.check("no stage observed more than H", all(s["peak_observed"] <= h for s in measured))
    ctx.check("every stage that opened over the warning line ran the warning-line reclaim",
              all(s["reclaim"] is not None for s in measured if s["opened"] > warn))
    compiling = [n for n in names if n not in ("rust-format", "rust-writer-tests")]
    cold = {s["stage"]: s for s in passes["cold"]["stages"]}
    warm = {s["stage"]: s for s in passes["warm"]["stages"]}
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
        service_tests(ctx, build)
        footprint_tests(ctx, policy, build, footprint)
    failed = each(ctx, [
        ("environment", lambda: environment_tests(ctx, check)),
        ("profiles", lambda: matrix.update(profiles=profile_tests(ctx))),
        ("build-key schema", lambda: keys.update(schema_tests(ctx))),
        ("calibration", lambda: matrix.update(calibration=policy_tests(ctx))),
        ("binary location", lambda: matrix.update(binary_location=migration_tests(ctx, resolved(base / "location")))),
        ("K00 key invalidation", lambda: invalidation_tests(ctx, check, base / "invalidation", reuse)),
        ("K00 explicit target", lambda: layout_tests(ctx, check, base / "layout", reuse)),
        ("K00 prepare once", lambda: prepare_once_tests(ctx, check, suite, base / "once", reuse)),
        ("K00 binary identity", lambda: binary_tests(ctx, check, base / "binary", reuse)),
        ("K00 deleted assertion", lambda: assertion_tests(ctx, check, base / "assertion", reuse)),
        ("K00 generations", lambda: generation_tests(ctx, check, base / "generations", reuse)),
        ("K00 unlock before delete", lambda: unlock_tests(ctx, check, budget, base / "unlock", reuse)),
        ("K00 escapes", lambda: escape_tests(ctx, check, base / "escapes", reuse)),
        ("K00 source change", lambda: source_tests(ctx, check, base / "source", reuse)),
        ("K00 generation in use", lambda: in_use_tests(ctx, check, base / "in-use", reuse)),
        ("K00 suite footprint", lambda: suite_footprint_tests(ctx, check, suite, budget, base / "suite", reuse)),
        ("K00 warning-line reclaim", lambda: reclaim_tests(ctx, check, budget, base / "reclaim", reuse)),
        ("K00 image build", lambda: docker_tests(ctx, base / "image", reuse)),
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
