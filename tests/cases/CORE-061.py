"""Phase 0 Rust profiles and prepared-build reuse: CI builds with the taskbook's profiles in a
controlled environment, a prepared build is reused only under an identical build key, a test
executable never passes for the service binary, a card still runs its own assertions on a shared
build, expired build generations go whole and never while a cargo holds them, and a standalone
run records its cold and warm footprint stage by stage."""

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
COMPILES = ("clippy", "test", "build")
EXE = ".exe" if os.name == "nt" else ""

# A stand-in for cargo and rustc that answers as they do, writes what a build would leave in
# CARGO_TARGET_DIR, and logs each call. fake.json beside it sets the toolchain's commit and host,
# the tests a test run reports, and faults.
FAKE_TOOL = r'''
import json, os, sys
from pathlib import Path
here = Path(__file__).resolve().parent
config = json.loads((here / "fake.json").read_text(encoding="utf-8"))
tool, args = sys.argv[1], sys.argv[2:]
with open(here / "calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps([tool, *args]) + "\n")
exe = ".exe" if os.name == "nt" else ""
if tool == "rustc":
    line = "rustc 1.96.0 (" + config["commit"][:9] + " 2026-05-25)"
    if "-vV" in args:
        line += ("\nbinary: rustc\ncommit-hash: " + config["commit"] + "\ncommit-date: 2026-05-25\nhost: "
                 + config["host"] + "\nrelease: 1.96.0\nLLVM version: 22.1.2")
    print(line)
    sys.exit(0)
if args[:1] in (["--version"], ["-V"]):
    print("cargo 1.96.0 (fixture 2026-05-25)")
    sys.exit(0)
if args[0] in ("fmt", "fetch"):
    sys.exit(0)
target = Path(os.environ.get("CARGO_TARGET_DIR") or "target")
profile = "release" if "--release" in args else args[args.index("--profile") + 1] if "--profile" in args else "dev"
folder = target / {"dev": "debug", "test": "debug"}.get(profile, profile)
(folder / "deps").mkdir(parents=True, exist_ok=True)
(folder / ".cargo-lock").touch()
settings = ({"opt_level": "s", "debuginfo": 0, "debug_assertions": False, "overflow_checks": False}
            if profile == "release" else
            {"opt_level": "0", "debuginfo": 0, "debug_assertions": True, "overflow_checks": True})
version = config["commit"].encode()


def emit(kind, test, path, data):
    fresh = path.is_file() and path.read_bytes() == data
    if not fresh:
        path.write_bytes(data)
    print(json.dumps({"reason": "compiler-artifact", "package_id": "path+file:///fixture#yuki-core@0.1.0-dev",
                      "target": {"kind": kind, "name": "yuki-core"}, "profile": dict(settings, test=test),
                      "features": [], "filenames": [str(path)],
                      "executable": None if path.suffix == ".rmeta" else str(path), "fresh": fresh},
                     separators=(",", ":")))


harness = folder / "deps" / ("yuki_core-fixture" + exe)
if args[0] == "clippy":
    emit(["bin"], False, folder / "deps" / "libyuki_core-fixture.rmeta", b"metadata " + version)
    emit(["bin"], True, folder / "deps" / "libyuki_core-fixture-test.rmeta", b"test metadata " + version)
elif args[0] == "test":
    emit(["bin"], True, harness, b"test harness " + version)
    if "--no-run" not in args:
        for case in config["tests"]:
            print("test store::tests::" + case + " ... ok")
elif args[0] == "build":
    service = harness.read_bytes() if "test-as-service" in config["faults"] else b"service " + version
    emit(["bin"], False, folder / ("yuki-core" + exe), service)
print(json.dumps({"reason": "build-finished", "success": True}, separators=(",", ":")))
'''

# The case of a fixture Rust card: two assertions of its own, and the SQLite record check.py
# requires of every Rust card.
FIXTURE_CASE = '''
def run(ctx):
    ctx.check("fixture assertion one", True)
    ctx.check("fixture assertion two", True)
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


# Fixture checkouts and toolchain ------------------------------------------------------------

def fixture_repo(ctx, path, cards):
    """A checkout check.py can run: the harness worker, a registry of fixture Rust cards that build
    nothing themselves, and the files a build key reads."""
    path = resolved(path)
    for name in ("tests/__init__.py", "tests/harness/__init__.py", "tests/harness/worker.py",
                 "tests/harness/network.py"):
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
    files = {"Cargo.toml": '[package]\nname = "yuki-core"\nversion = "0.1.0-dev"\n',
             "Cargo.lock": "# fixture lock 1\n", "build.rs": "fn main() {}\n", "src/main.rs": "fn main() {}\n",
             "migrations/0001_fixture.sql": "SELECT 1;\n", "sdk/rust/src/lib.rs": "\n"}
    for name, text in files.items():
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
        if os.name == "nt":
            (tools / (tool + ".cmd")).write_text(f'@"{sys.executable}" "{tools / "fake_tool.py"}" {tool} %*\r\n',
                                                 encoding="utf-8")
        else:
            (tools / tool).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tools / "fake_tool.py"}" {tool} "$@"\n',
                                      encoding="utf-8")
            (tools / tool).chmod(0o755)
    return tools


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


@contextlib.contextmanager
def fixture_env(ctx, tools, target):
    """check.py's environment for fixture cards: the fake toolchain first on the PATH, the fixture's
    own CARGO_TARGET_DIR, and no K16 host or slot, so nothing reaches this host's target or slot."""
    target = resolved(target)
    if not target.is_relative_to(Path(ctx.working).resolve()):
        raise CaseFailure("a fixture target outside the case's working directory")
    with mock.patch.dict(os.environ, {"PATH": str(tools) + os.pathsep + os.environ.get("PATH", ""),
                                      "CARGO_TARGET_DIR": str(target)}):
        for name in ("YUKI_V4_HOST", "YUKI_V4_LEASE"):
            os.environ.pop(name, None)
        yield target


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
    """ci/v4/build-key.json names every field of the taskbook's minimum build key."""
    path = ctx.root / "ci/v4/build-key.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    ctx.check("the build-key schema names every field the taskbook requires", KEY_FIELDS <= set(schema["fields"]))
    ctx.equal("CI prepares with the ci profile", schema["profile"], "ci")
    ctx.check("a generation is named by what makes cargo write other files, never by the source",
              {"rustc", "target", "profile"} <= set(schema["generation_fields"])
              and not {"source_tree_sha256", "source_dirty"} & set(schema["generation_fields"]))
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


def migration_tests(ctx):
    """No case, harness or CI tool reads the yuki-core binary from the dev profile's directory."""
    pattern = re.compile(r"""profile\s*=\s*["']debug["']|(cargo_binary|tested_contents)\([^)]*["']debug["']""")
    stale = sorted(f"{folder}/{p.name}" for folder in ("tests/cases", "tests/harness", "ci")
                   for p in (ctx.root / folder).glob("[!.]*.py") if pattern.search(p.read_text(encoding="utf-8")))
    ctx.equal("cases and tools find the binary in the ci profile's directory", stale, [])


def invalidation_tests(ctx, check, base, evidence):
    """K00: a prepared build is reused only under its own key; a change of source, Cargo.lock,
    features, toolchain or target refuses it."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-B": {}, "FIX-F": {"features": ["fixture"]}})
    tools = fake_toolchain(base / "tools")
    results = evidence["invalidation"] = {}
    with fixture_env(ctx, tools, base / "target"):
        anchor = card(check, repo, "FIX-A", base / "anchor")
        prepared = (base / "anchor", anchor)
        results["same key"] = outcome(card(check, repo, "FIX-B", base / "same", prepared))
        configure(tools, commit="b" * 40)
        results["toolchain"] = outcome(card(check, repo, "FIX-B", base / "toolchain", prepared))
        configure(tools, commit="a" * 40, host="x86_64-unknown-linux-gnu")
        results["target"] = outcome(card(check, repo, "FIX-B", base / "target-triple", prepared))
        configure(tools, host="aarch64-apple-darwin")
        results["features"] = outcome(card(check, repo, "FIX-F", base / "features", prepared))
        commit_change(repo, "Cargo.lock", "# fixture lock 2\n")
        results["lock"] = outcome(card(check, repo, "FIX-B", base / "lock", prepared))
        commit_change(repo, "src/main.rs", "fn main() { println!(); }\n")
        results["source"] = outcome(card(check, repo, "FIX-B", base / "source", prepared))
    ctx.check("the fixture anchor prepares its build", anchor["status"] == "verified")
    ctx.check("a card reuses a prepared build whose key is its own",
              results["same key"]["status"] == "verified" and results["same key"]["rust_checks_from"] == "FIX-A")
    ctx.equal("a Cargo.lock change refuses the prepared build", results["lock"]["status"], "failed")
    ctx.equal("a source change refuses the prepared build", results["source"]["status"], "failed")
    for change, field in (("toolchain", "rustc"), ("target", "target"), ("features", "features")):
        ctx.check(f"a {change} change refuses the prepared build, naming {field}",
                  results[change]["status"] == "failed" and field in (results[change]["failure"] or ""))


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
              and [a["name"] for a in second["assertions"]] == ["fixture assertion one", "fixture assertion two"])
    ctx.check("the second card records the build key it reused",
              bool(first.get("build_key_sha256")) and second.get("build_key_sha256") == first["build_key_sha256"])


def binary_tests(ctx, check, base, evidence):
    """K00: a test executable cannot pass for the service binary, built so or swapped in later."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-B": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        anchor = card(check, repo, "FIX-A", base / "anchor")
        harness = Path((base / "anchor/rust-test-executable.txt").read_text(encoding="utf-8").strip()).read_bytes()
        swapped = [p for p in target.glob("*/yuki-core" + EXE) if p.is_file()]
        for path in swapped:
            path.write_bytes(harness)
        reused = card(check, repo, "FIX-B", base / "swapped", (base / "anchor", anchor))
    configure(tools, faults=["test-as-service"])
    with fixture_env(ctx, tools, base / "target-fault"):
        built = card(check, repo, "FIX-A", base / "fault")
    evidence["binary_identity"] = {"swapped_after_prepare": outcome(reused), "built_as_service": outcome(built)}
    ctx.check("the fixture anchor prepares its build", anchor["status"] == "verified" and swapped)
    ctx.check("a test executable put in the service binary's place fails the card that reuses the build",
              refused(reused, "service"))
    ctx.check("a build whose service binary is the test executable fails", refused(built, "test executable"))


def assertion_tests(ctx, check, base, evidence):
    """K00: a card on a shared build still answers for its own assertions. Deleting one after the
    build was shared turns the card red, and so does a case left without assertions."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}, "FIX-B": {}})
    tools = fake_toolchain(base / "tools")
    case = repo / "tests/cases/FIX-B.py"

    def without(*names):
        lines = case.read_text(encoding="utf-8").splitlines(keepends=True)
        commit_change(repo, "tests/cases/FIX-B.py", "".join(l for l in lines if not any(n in l for n in names)))
    with fixture_env(ctx, tools, base / "target"):
        anchor = card(check, repo, "FIX-A", base / "anchor")
        shared = card(check, repo, "FIX-B", base / "shared", (base / "anchor", anchor))
        without('"fixture assertion two"')
        stale = card(check, repo, "FIX-B", base / "deleted", (base / "anchor", anchor))
        fresh = card(check, repo, "FIX-A", base / "anchor-2")
        weaker = card(check, repo, "FIX-B", base / "weaker", (base / "anchor-2", fresh))
        without('"fixture assertion one"')
        last = card(check, repo, "FIX-A", base / "anchor-3")
        empty = card(check, repo, "FIX-B", base / "empty", (base / "anchor-3", last))
    evidence["deleted_assertion"] = {
        "shared": outcome(shared), "one_deleted_after_the_build_was_shared": outcome(stale),
        "one_deleted_then_prepared_again": dict(outcome(weaker), note=(
            "a weaker case under a build prepared after it is a source change; the runner records the "
            "assertions it ran and cannot tell the change from a deliberate one")),
        "all_deleted": outcome(empty)}
    ctx.check("a card on a shared build runs its own assertions",
              shared["status"] == "verified" and len(shared["assertions"]) == 2 and shared["rust_checks_from"] == "FIX-A")
    ctx.equal("deleting an assertion after the build was shared turns the card red", stale["status"], "failed")
    ctx.check("a card left without assertions is red though its shared build is valid",
              last["status"] == "verified" and refused(empty, "empty case"))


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


def tree(path):
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*")) if path.exists() else None


def generation_tests(ctx, check, base, evidence):
    """K00: before it builds, a card clears expired build generations whole, keeps the active one's
    fingerprints, and leaves a generation a running cargo holds until it is released."""
    repo = fixture_repo(ctx, base / "repo", {"FIX-A": {}})
    tools = fake_toolchain(base / "tools")
    with fixture_env(ctx, tools, base / "target") as target:
        first = card(check, repo, "FIX-A", base / "first")
        active = target / "ci/.fingerprint/yuki-core-fixture/active"
        active.parent.mkdir(parents=True, exist_ok=True)
        active.write_text("fingerprint", encoding="utf-8")
        for name, files in (("debug", (".cargo-lock", ".fingerprint/old/stamp", "deps/old.rlib")),
                            ("release", (".cargo-lock", ".fingerprint/old/stamp", "deps/old.rlib"))):
            for relative in files:
                (target / name / relative).parent.mkdir(parents=True, exist_ok=True)
                (target / name / relative).write_text(name, encoding="utf-8")
        (target / "release/.yuki-build-key.json").write_text(json.dumps({"rustc": "another toolchain"}),
                                                             encoding="utf-8")
        held_before = tree(target / "release")
        with locked(target / "release/.cargo-lock"):
            second = card(check, repo, "FIX-A", base / "second")
            held_during = tree(target / "release")
        third = card(check, repo, "FIX-A", base / "third")
    evidence["generations"] = {"while_held": second.get("generations"), "once_released": third.get("generations"),
                               "statuses": [first["status"], second["status"], third["status"]]}
    ctx.check("the active generation keeps its fingerprints", active.is_file())
    ctx.check("an expired generation goes whole", second["status"] == "verified" and not (target / "debug").exists())
    ctx.check("an expired generation a running cargo holds stays whole, and is reported in use",
              held_during == held_before and "release" in (second.get("generations") or {}).get("in_use", []))
    ctx.check("once the cargo has finished, it goes whole",
              third["status"] == "verified" and not (target / "release").exists()
              and "release" in (third.get("generations") or {}).get("removed", []))


def real_cargo_tests(ctx, check, base, evidence):
    """K00 against a real cargo 1.96: while it builds, even a cleaner that expires every generation
    keeps the one it holds, fingerprints and all; once it has finished, the generation goes whole."""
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
    process = subprocess.Popen(["cargo", "build", "--offline", "--target-dir", str(target)], cwd=crate, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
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
    evidence["real_cargo"] = {"locks": locks, "while_building": during, "once_finished": released,
                              "exit_code": process.returncode}
    ctx.check("cargo holds its build-directory locks while it builds", ".cargo-lock" in locks)
    ctx.check("a cleaner keeps the generation a running cargo holds, every fingerprint included",
              during["in_use"] == ["debug"] and not during["removed"] and after == before)
    ctx.equal("the build finishes", process.returncode, 0)
    ctx.check("once cargo has finished, the expired generation goes whole",
              released["removed"] == ["debug"] and not (target / "debug").exists())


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
                   "k16": "the image's build stage compiles a release target that counts toward H; no card "
                          "runs it, and it is no exception that hides Rust from the host total"},
        "compiler_graphs": "clippy, the test harness and the service binary are separate compiler units even "
                           "under one profile"})


def service_tests(ctx, build):
    """Cases run the service binary the prepare made, found in the ci profile's directory, and it
    starts as the owner. Its SQLite build is the record check.py requires of a Rust card."""
    from tests.harness.service import Service
    owner = Service(ctx, ctx.working / "owner")
    ctx.equal("cases run the service binary the prepare made, by its bytes",
              hashlib.sha256(owner.binary.read_bytes()).hexdigest(), build["binaries"]["service"]["sha256"])
    owner.command("init", "--memory-mode", "lexical-only")
    with owner.running():
        ctx.write("sqlite-build.json", owner.command("operator", "database-info"))


def footprint_tests(ctx, policy, build, footprint):
    """A standalone run measures its prepare cold, after every build generation is cleared, then
    warm on what cold left, each stage between its own K16 observations."""
    h = policy["hard_limit_bytes"]
    names = [s["name"] for s in build["stages"]]
    passes = footprint["passes"]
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
        matrix_tests(ctx, build, matrix)
        keys["current"] = build["build_key"]
        keys["current_sha256"] = build["build_key_sha256"]
        ctx.equal("this run's build key has exactly the schema's fields", sorted(build["build_key"]),
                  sorted(keys["schema"]["fields"]))
        service_tests(ctx, build)
        if build["card"] == "CORE-061":
            footprint = json.loads(footprint_path.read_text(encoding="utf-8"))
            footprint_tests(ctx, policy, build, footprint)
    failed = each(ctx, [
        ("environment", lambda: environment_tests(ctx, check)),
        ("profiles", lambda: matrix.update(profiles=profile_tests(ctx))),
        ("build-key schema", lambda: keys.update(schema_tests(ctx))),
        ("calibration", lambda: matrix.update(calibration=policy_tests(ctx))),
        ("binary location", lambda: migration_tests(ctx)),
        ("K00 key invalidation", lambda: invalidation_tests(ctx, check, base / "invalidation", reuse)),
        ("K00 prepare once", lambda: prepare_once_tests(ctx, check, suite, base / "once", reuse)),
        ("K00 binary identity", lambda: binary_tests(ctx, check, base / "binary", reuse)),
        ("K00 deleted assertion", lambda: assertion_tests(ctx, check, base / "assertion", reuse)),
        ("K00 generations", lambda: generation_tests(ctx, check, base / "generations", reuse)),
        ("K00 real cargo lock", lambda: real_cargo_tests(ctx, check, resolved(ctx.working / "cargo-lock"), reuse)),
        ("this run's prepare", this_run),
    ], budget.portable)
    keys["invalidation"] = reuse.get("invalidation")
    if footprint is None and not footprint_path.exists():
        footprint = {"measured": False, "reason": (
            f"this run reused the build {build['card']} prepared; run the card alone to measure" if build else
            "this run made no rust-build.json")}
        ctx.write(footprint_path.name, footprint)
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
