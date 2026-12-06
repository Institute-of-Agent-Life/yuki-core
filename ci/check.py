"""python ci/check.py CORE-NNN --out a/new/attempt-directory"""

import argparse
import contextlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True  # a formal run writes nothing into the checkout
from source import digest, source_identity


ROOT = Path(__file__).resolve().parents[1]
BUILD_KEY = Path(__file__).resolve().parent / "v4/build-key.json"  # the schema of a prepared build's key
JSON = "--message-format=json-render-diagnostics"  # cargo's artifacts as JSON, its diagnostics as text
# The prepare, in order: name, compiler mode, profile, cargo arguments and the seconds after which a
# stage is taken to hang. Every check, the test harness and the service binary build under the ci
# profile; release builds only for a card that packages, benchmarks or releases ("release" in
# checks.json). One build job compiles a crate at a time, so a cold stage takes many minutes.
STAGES = (
    ("rust-format", "format", None, ["fmt", "--all", "--", "--check"], 600),
    ("rust-clippy", "check+lint", "ci", ["clippy", "--all-targets", JSON, "--", "-D", "warnings"], 3600),
    ("rust-test-build", "test-harness", "ci", ["test", "--bin", "yuki-core", "--no-run", JSON], 3600),
    ("rust-writer-tests", "test-run", "ci", ["test", "--bin", "yuki-core", JSON, "--", "--nocapture"], 1200),
    ("rust-build", "service-binary", "ci", ["build", "--bin", "yuki-core", JSON], 3600),
    ("rust-release", "release-binary", "release", ["build", "--bin", "yuki-core", JSON], 3600),
)
REQUIRED_RUST_CASES = ("r01_cancel_rollback_failure_keeps_writer_until_physical_close",
                       "r01_unknown_close_stops_new_writers_while_reader_works",
                       "root_commit_hints_exclude_savepoint_release_and_rollback")


def clean_environment():
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "PROGRAMDATA", "COMSPEC", "PATHEXT", "TEMP", "TMP",
               "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL",
               "CARGO_HOME", "RUSTUP_HOME", "CC", "AR", "INCLUDE", "LIB", "LIBPATH", "YUKI_MINGW_BIN",
               # K16: every cache, temporary and output directory stays in the host's controlled root.
               "CARGO_TARGET_DIR", "UV_CACHE_DIR", "PIP_CACHE_DIR", "NPM_CONFIG_CACHE", "TMPDIR",
               "ELECTRON_CACHE", "ELECTRON_BUILDER_CACHE", "PLAYWRIGHT_BROWSERS_PATH", "YUKI_E2E_OUTPUT",
               "YUKI_V4_HOST", "YUKI_V4_POLICY_PATH", "YUKI_V4_ROOTS_PATH", "YUKI_V4_LEASE"}
    result = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    # K16 (taskbook §5.4): CI never reuses incremental state, which roughly doubles a target, and
    # builds one crate at a time, whatever the caller set.
    result.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0",
                  CARGO_BUILD_JOBS="1", UV_OFFLINE="1", NO_PROXY="127.0.0.1,::1,localhost")
    return result


def rust_environment():
    """clean_environment() as cargo gets it: on Windows, through the MinGW in YUKI_MINGW_BIN."""
    environment = clean_environment()
    if os.name == "nt" and environment.get("YUKI_MINGW_BIN"):
        bin_dir = Path(environment["YUKI_MINGW_BIN"])
        environment.update(CC=str(bin_dir / "gcc.exe"), CXX=str(bin_dir / "g++.exe"), AR=str(bin_dir / "ar.exe"),
                           CARGO_TARGET_X86_64_PC_WINDOWS_GNU_LINKER=str(bin_dir / "gcc.exe"),
                           CARGO_ENCODED_RUSTFLAGS="\x1f".join(["-C", "link-self-contained=no", "-C", "dlltool=" + str(bin_dir / "dlltool.exe")]))
    return environment


def target_dir(environment):
    """Where cargo, run from ROOT in environment, puts what it builds."""
    target = Path(environment.get("CARGO_TARGET_DIR") or "target")
    return target if target.is_absolute() else ROOT / target


def probe(command, environment):
    """A tool's answer from the program a stage would run: Windows' CreateProcess would search this
    process's PATH instead of the child's, so there the name is found on the child's."""
    import budget
    if os.name == "nt":
        command = budget.on_path(command, environment)
    return subprocess.check_output(command, env=environment, text=True).strip()


def schema():
    return json.loads(BUILD_KEY.read_text(encoding="utf-8"))


def build_key(source, environment, features):
    """The key of the Rust build cargo would make from source in environment (ci/v4/build-key.json).
    A prepared build is reused only under an equal key."""
    layout = schema()
    rustc = probe(["rustc", "-vV"], environment)
    host = next((line.split(":", 1)[1].strip() for line in rustc.splitlines() if line.startswith("host:")), None)
    target = environment.get("CARGO_BUILD_TARGET") or host
    if not target:
        raise RuntimeError("rustc -vV names no host, and no target is set")
    files = source["files"]

    def tree(prefixes):
        return digest(json.dumps({name: sha for name, sha in files.items() if name.startswith(tuple(prefixes))},
                                 sort_keys=True).encode())
    inputs = layout["build_script_inputs"]
    key = {
        "source_tree_sha256": source["tree_sha256"], "source_dirty": source["dirty"],
        "cargo_lock_sha256": files.get("Cargo.lock"), "rustc": rustc, "target": target,
        "features": sorted(features), "profile": layout["profile"],
        "rustflags": {name: environment[name] for name in layout["rustflags"] if name in environment},
        "build_script_inputs_sha256": digest(json.dumps({"files": tree(inputs["paths"]), "environment": {
            name: environment.get(name) for name in inputs["environment"]}}, sort_keys=True).encode()),
        "sdk_source_sha256": tree(layout["sdk_source"]),
    }
    if sorted(key) != sorted(layout["fields"]):
        raise RuntimeError("the build key's fields are not ci/v4/build-key.json's")
    return key


def key_digest(key):
    return digest(json.dumps(key, sort_keys=True).encode())


def generation(key, profile):
    """What names one generation of a cargo build directory: what makes cargo write another set of
    files there. A source change cargo rebuilds in place, so it is not part of it."""
    return dict({name: key[name] for name in schema()["generation_fields"]}, profile=profile)


def stamp(target, key, profile):
    """Record, before cargo builds there, which generation target/<profile> holds."""
    directory = Path(target) / profile
    directory.mkdir(parents=True, exist_ok=True)
    (directory / schema()["stamp"]).write_text(json.dumps(generation(key, profile), sort_keys=True), encoding="utf-8")


def recorded(directory):
    try:
        return json.loads((directory / schema()["stamp"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def cargo_locks(directory):
    """The files cargo locks while it builds in a build directory: .cargo-lock, and in cargo 1.96
    .cargo-build-lock and .cargo-artifact-lock beside it."""
    return sorted(p for p in directory.glob(".cargo*lock") if p.is_file() and not p.is_symlink())


def clear_generations(target, key=None):
    """Remove each expired generation under the cargo target directory target, whole: a build
    directory, target/<profile>, of a profile CI no longer builds or whose recorded generation is
    not key's. With key None every generation has expired, as before a cold build. A generation is
    never emptied file by file, and one a running cargo holds stays, fingerprints and all.
    Returns the generations removed, kept and in use, by name."""
    result = {"removed": [], "kept": [], "in_use": []}
    target = Path(target)
    if not target.is_dir():
        return result
    profiles = schema()["profiles"]
    for directory in sorted(p for p in target.iterdir() if p.is_dir() and not p.is_symlink() and cargo_locks(p)):
        name = directory.name
        if key is not None and name in profiles and recorded(directory) == generation(key, name):
            result["kept"].append(name)
        else:
            result["removed" if remove_generation(directory) else "in_use"].append(name)
    return result


def remove_generation(directory):
    """Remove a cargo build directory whole while holding every lock cargo takes on it; False, with
    nothing removed, while a cargo holds one. The lock files themselves go last, once released,
    since Windows deletes no file that is open."""
    import budget
    opened, locked = [], []
    try:
        for path in cargo_locks(directory):
            opened.append(os.open(path, os.O_RDWR))
            if not take(opened[-1]):
                return False
            locked.append(opened[-1])
        for child in directory.iterdir():
            if child not in cargo_locks(directory):
                budget.inventory_remove(child)
    finally:
        for fd in locked:
            give(fd)
        for fd in opened:
            os.close(fd)
    budget.inventory_remove(directory)
    return True


def take(fd):
    """Lock fd's file without waiting, as cargo locks its build directory; False while another holds it."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def give(fd):
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def build_slot(card):
    """The host's build slot for a card that compiles, as (manifest entry, guard). Inherited from the
    process holding it, whose lease token arrives in YUKI_V4_LEASE and is checked against the live
    generation; that process measures, so guard is None. Or taken here for the card's whole run,
    with the controlled environment set from the host's env_root; guard is then (lease, host,
    policy) for the card's own K16 stage. Children inherit the token and the environment."""
    sys.path.insert(0, str(ROOT / "ci/v4"))
    import budget

    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots())
    token = os.environ.get("YUKI_V4_LEASE")
    if token:
        budget.held_by(cfg["lock"], token, policy)
        yield {"slot": "inherited", "host": cfg["name"]}, None
        return
    with budget.Lease(cfg["lock"], "check:" + card, policy, cfg) as lease:
        controlled = dict(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]),
                          **budget.toolchain_env(cfg), YUKI_V4_HOST=cfg["name"], YUKI_V4_LEASE=lease.token)
        saved = {name: os.environ.get(name) for name in controlled}
        os.environ.update(controlled)
        try:
            yield {"slot": "taken", "host": cfg["name"], "recovery": lease.recovery}, (lease, cfg, policy)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("card")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fault", choices=["swap", "empty", "empty-exception"])
    args = parser.parse_args()
    return run_card(args)


def run_card(args, prepared=None):
    out = args.out.resolve()
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        print("output exists; choose a new attempt directory", file=sys.stderr)
        return 2
    command = [sys.executable, str(ROOT / "tests/harness/worker.py"), args.card, str(out)]
    if args.fault:
        command.extend(["--fault", args.fault])
    sys.path.insert(0, str(ROOT / "ci/v4"))
    import budget

    # The evidence is committed to a public repository: its paths name {workspace} and {home}.
    manifest = {
        "format_version": 1, "card": args.card, "status": "failed", "exit_code": 1,
        "command": ["python", "ci/check.py", args.card, "--out", budget.portable(str(args.out))],
        "worker_command": [budget.portable(part) for part in command], "platform": platform.platform(),
        "tools": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
        "dependency_lock": "ci/checks.json", "network": "python-loopback-only",
        "cost": {"physical_provider_calls": 0, "paid_calls": 0, "source": "offline harness"},
        "failure": None, "assertions": [], "artifacts": {},
    }
    started = time.monotonic()
    slot = contextlib.ExitStack()
    try:
        lock_bytes = (ROOT / "ci/checks.json").read_bytes()
        lock = json.loads(lock_bytes)
        manifest.update(lock_sha256=digest(lock_bytes), seed=lock["seed"], clock=lock["clock"])
        manifest["source"] = source_identity(ROOT)
        if ".".join(map(str, sys.version_info[:2])) != lock["python"]:
            raise RuntimeError("locked Python " + lock["python"] + " required")
        spec = lock["cards"][args.card]
        manifest["capabilities"] = spec["capabilities"]
        guard = None
        builds = spec.get("builds")
        if not isinstance(builds, bool):
            raise RuntimeError("ci/checks.json must say whether " + args.card + " builds")
        if builds:
            # A business build, or a card whose case compiles, packages or downloads: in the host's
            # slot, and alone in its own K16 stage unless it runs inside the stage of the process it
            # inherited the slot from, even when the suite prepared its Rust checks.
            manifest["build_slot"], guard = slot.enter_context(build_slot(args.card))
        if os.environ.get("YUKI_V4_HOST"):
            # Under the K16 guard every child process must keep its caches, temporaries and
            # targets in the host's controlled root.
            policy = budget.load_policy()
            cfg = budget.host(budget.load_roots())
            child = {k.upper() if os.name == "nt" else k: v for k, v in clean_environment().items()}
            required = {name.upper() if os.name == "nt" else name for name in policy["required_env"]}
            problems = budget.check_env(child, dict(policy, required_env=sorted(required)), cfg["controlled_root"],
                                        cfg["env_root"])
            manifest["k16_environment"] = {"host": os.environ["YUKI_V4_HOST"],
                                           "problems": [budget.portable(p) for p in problems]}
            if problems:
                raise RuntimeError("child environment escapes the controlled root: " + "; ".join(problems))
        if guard:
            k16_stage(guard, lambda: work(args, spec, out, manifest, command, prepared), out, manifest)
        else:
            work(args, spec, out, manifest, command, prepared)
        result_path = out / "case-result.json"
        if not result_path.exists():
            raise RuntimeError("worker did not produce a case result")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        manifest["assertions"] = result["assertions"]
        if manifest["exit_code"] or result["failure"]:
            raise RuntimeError(result["failure"] or "worker failed")
        if not result["assertions"]:
            raise RuntimeError("empty case")
        if not (out / spec["artifact"]).is_file():
            raise RuntimeError("missing named artifact: " + spec["artifact"])
        if source_identity(ROOT)["tree_sha256"] != manifest["source"]["tree_sha256"]:
            raise RuntimeError("source changed during verification")
        if spec.get("rust"):
            native = json.loads((out / "sqlite-build.json").read_text(encoding="utf-8"))
            manifest["tools"]["rust_sqlite"] = native["sqlite_version"]
            manifest["sqlite_compile_options_sha256"] = digest(json.dumps(sorted(native["compile_options"])).encode())
            manifest["schema_version"] = native["schema_version"]
            manifest["sdk_version"] = None
        manifest.update(status="verified", exit_code=0)
    except Exception as error:
        manifest.update(status="failed", exit_code=1, failure=str(error))
    finally:
        slot.close()
        manifest["duration_seconds"] = round(time.monotonic() - started, 6)
        for path in sorted(out.rglob("*")):
            if path.is_file() and path != out / "manifest.json" and not any(part.startswith("._") for part in path.relative_to(out).parts):
                manifest["artifacts"][path.relative_to(out).as_posix()] = digest(path.read_bytes())
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False)
                                           + "\n", encoding="utf-8")
    print(json.dumps({"card": args.card, "status": manifest["status"], "out": str(out),
                      "failure": manifest["failure"]}, ensure_ascii=False))
    return manifest["exit_code"]


def k16_stage(guard, work, out, manifest):
    """Run a business build's work in its own K16 stage: refused before it starts while the host is
    over H, and failed by any observation over H. The record is written to k16-stage.json whatever
    happens, a Ctrl-C included; the work's own failure, else the stage's, fails the card."""
    import budget

    lease, cfg, policy = guard
    failure = []

    def run():
        try:
            work()
        except Exception as error:
            failure.append(error)
            raise

    def save(record):
        record["problems"] = [budget.portable(p) for p in record["problems"]]
        record["validation"] = budget.validate(record, policy)
        (out / "k16-stage.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        manifest["k16"] = {k: record[k] for k in ("status", "pre_stage", "peak_observed", "post_cleanup", "problems",
                                                  "validation")}
    record = budget.stage(cfg["name"] + ":" + manifest["card"], run, lambda: budget.observe_host(cfg), policy,
                          reclaim=lease.reclaim, lease=lease, save=save, switch=lease.reclaim_inactive,
                          cleanup=lambda: budget.empty(cfg["env_root"] / policy["controlled_env"]["TMPDIR"]))
    if failure:
        raise failure[0]
    if record["status"] != "pass" or record["validation"]:
        raise RuntimeError("K16 stage failed: " + "; ".join(record["problems"] + record["validation"]))


class Footprint:
    """A card's cold and warm prepare, each stage between its own K16 observations of the host, with
    the controlled target's and cargo home's own bytes at the same moments. Under the K16 guard only."""

    def __init__(self, card, target, environment):
        import budget
        if not os.environ.get("YUKI_V4_HOST"):
            raise RuntimeError("a footprint is measured only under the host's K16 guard")
        self.card, self.target = card, target
        self.home = Path(environment.get("CARGO_HOME") or Path.home() / ".cargo")
        self.policy, self.cfg = budget.load_policy(), budget.host(budget.load_roots())
        self.environment = {name: environment.get(name) for name in ("CARGO_BUILD_JOBS", "CARGO_INCREMENTAL")}
        self.environment["CARGO_TARGET_DIR"] = budget.portable(str(target))
        self.passes = {}

    @staticmethod
    def size(path):
        import budget
        total = budget.walk([path])
        return max(total["logical"], total["allocated"])

    def stage(self, label, name, run):
        import budget
        samples, failure = [], []

        def measure():
            host = budget.observe_host(self.cfg)
            samples.append({"core_target": self.size(self.target), "cargo_home": self.size(self.home)})
            return host

        def body():
            try:
                run()
            except Exception as error:
                failure.append(error)
                raise
        started = time.monotonic()
        record = budget.stage(f"{self.cfg['name']}:{self.card}:{label}:{name}", body, measure, self.policy)
        part = {"stage": name, "status": record["status"], "problems": [budget.portable(p) for p in record["problems"]],
                "seconds": round(time.monotonic() - started, 3), "observations": len(record["observations"])}
        part.update({key: record[key] for key in ("pre_stage", "peak_observed", "post_stage")})
        for kind in ("core_target", "cargo_home"):
            values = [sample[kind] for sample in samples]
            part[kind] = {"pre": values[0], "peak": max(values), "post": values[-1]} if values else None
        self.passes.setdefault(label, {"stages": []})["stages"].append(part)
        if failure:
            raise failure[0]
        if record["status"] != "pass":
            raise RuntimeError(f"K16 stage {label} {name} failed: " + "; ".join(part["problems"]))
        return part

    def finish(self, label, cleared, stages, binaries):
        done = self.passes.setdefault(label, {"stages": []})
        units = {s["name"]: s["units"] for s in stages}
        for part in done["stages"]:
            part["units"] = units.get(part["stage"])
        done.update(cleared=cleared, binaries=binaries,
                    peak_observed=max(s["peak_observed"] for s in done["stages"]),
                    core_target_peak=max(s["core_target"]["peak"] for s in done["stages"]),
                    seconds=round(sum(s["seconds"] for s in done["stages"]), 3))

    def record(self, key):
        return {"card": self.card, "host": self.cfg["name"], "h_bytes": self.policy["hard_limit_bytes"],
                "warning_bytes": self.policy["warning_bytes"], "build_key_sha256": key_digest(key),
                "definition": {"cold": "every build generation under the controlled CARGO_TARGET_DIR removed first; "
                                       "the cargo home's downloaded crates kept",
                               "warm": "the same prepare again, on what the cold pass left"},
                "measurement": "each stage: the host total before, during (every observation interval) and after it, "
                               "as budget.stage() observes a K16 stage; core_target and cargo_home are walked at the "
                               "same moments",
                "environment": self.environment, "passes": self.passes,
                "calibration": "pending: ci/v4/budget-policy.json takes measured numbers only once CORE-061, "
                               "EXT-072, EXT-073 and DESK-001 have all measured"}


def cargo(name, mode, profile, command, timeout, environment, logs, target, records):
    """Run one cargo stage, add its record to records and write its log: cargo's text, without the
    JSON lines it reports artifacts in. Returns the text; raises when it fails or hangs."""
    import budget
    record = {"name": name, "mode": mode, "profile": profile, "command": command, "exit_code": None,
              "timeout_seconds": timeout, "timed_out": False}
    records.append(record)
    started = time.monotonic()
    try:
        process = budget.execute(command, cwd=ROOT, env=environment, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        (logs / (name + ".txt")).write_bytes((error.stdout or b"") + (error.stderr or b""))
        record.update(timed_out=True, seconds=round(time.monotonic() - started, 3))
        raise RuntimeError(name + " timed out; see " + name + ".txt") from error
    text, artifacts = [], []
    for line in process.stdout.decode("utf-8", errors="replace").splitlines():
        try:
            message = json.loads(line) if line.startswith("{") else None
        except ValueError:
            message = None
        if not isinstance(message, dict) or "reason" not in message:
            text.append(line)
        elif message["reason"] == "compiler-artifact":
            artifacts.append(message)
    output = "\n".join(text)
    (logs / (name + ".txt")).write_bytes((output + "\n").encode("utf-8") + process.stderr)
    record.update(exit_code=process.returncode, seconds=round(time.monotonic() - started, 3),
                  units={"compiled": sum(not a["fresh"] for a in artifacts), "fresh": sum(a["fresh"] for a in artifacts)},
                  yuki_core=[unit(a, target) for a in artifacts if a["target"]["name"] == "yuki-core"])
    if process.returncode:
        raise RuntimeError(name + " failed; see " + name + ".txt")
    return output


def unit(message, target):
    """One yuki-core compiler artifact, as cargo reported it."""
    import budget

    def place(path):
        if path is None:
            return None
        for inside, root in ((Path(path), Path(target)), (Path(path).resolve(), Path(target).resolve())):
            with contextlib.suppress(ValueError):
                return inside.relative_to(root).as_posix()
        return budget.portable(path)
    settings = message["profile"]
    return {"kind": message["target"]["kind"], "test": settings["test"], "opt_level": settings["opt_level"],
            "debuginfo": settings["debuginfo"], "debug_assertions": settings["debug_assertions"],
            "overflow_checks": settings["overflow_checks"], "fresh": message["fresh"],
            "metadata_only": all(f.endswith(".rmeta") for f in message["filenames"]),
            "executable": place(message.get("executable"))}


def prepare(spec, logs, environment, target, key, records, footprint=None, label=None):
    """The Rust checks under key: each stage's build directory stamped with its generation, then the
    stages of STAGES this card needs, each recorded in records as it starts. Returns the binaries by
    role and the required cases' results. The tests that ran must be the harness the test build
    made, and the service binary a bin build where cases run it, never that harness."""
    logs.mkdir(parents=True, exist_ok=True)
    features = spec.get("features", [])
    outputs = {}
    for name, mode, profile, arguments, timeout in STAGES:
        if name == "rust-release" and not spec.get("release"):
            continue
        command = ["cargo", *arguments]
        if profile:
            stamp(target, key, profile)
            command = ["cargo", arguments[0], "--locked", "--offline", "--profile", profile,
                       *(["--features", ",".join(features)] if features else []), *arguments[1:]]

        def run(name=name, mode=mode, profile=profile, command=command, timeout=timeout):
            outputs[name] = cargo(name, mode, profile, command, timeout, environment, logs, target, records)
        if footprint:
            footprint.stage(label, name, run)
        else:
            run()
    stages = {record["name"]: record for record in records}
    harness = [a for a in stages["rust-test-build"]["yuki_core"] if a["test"] and a["executable"]]
    if len(harness) != 1:
        raise RuntimeError("the test build made no single test harness")
    ran = [a for a in stages["rust-writer-tests"]["yuki_core"] if a["test"]]
    if [(a["executable"], a["fresh"]) for a in ran] != [(harness[0]["executable"], True)]:
        raise RuntimeError("the tests that ran are not the harness the test build made")
    cases = {case: "test store::tests::" + case + " ... ok" in outputs["rust-writer-tests"]
             for case in REQUIRED_RUST_CASES}
    binaries = {"test": dict(binary(target, harness[0]), mode="test-harness")}
    for name, role, profile in (("rust-build", "service", "ci"), ("rust-release", "release", "release")):
        if name not in stages:
            continue
        built = [a for a in stages[name]["yuki_core"] if a["executable"]]
        where = profile + "/yuki-core" + (".exe" if os.name == "nt" else "")
        if [(a["kind"], a["test"], a["executable"]) for a in built] != [(["bin"], False, where)]:
            raise RuntimeError(f"{name} made no {role} binary of its own at {where}")
        binaries[role] = dict(binary(target, built[0]), mode=stages[name]["mode"])
        if binaries[role]["sha256"] == binaries["test"]["sha256"]:
            raise RuntimeError(f"the {role} binary is the test executable")
    return binaries, cases


def binary(target, artifact):
    return {"path": artifact["executable"], "sha256": digest((Path(target) / artifact["executable"]).read_bytes())}


def work(args, spec, out, manifest, command, prepared):
    """The card itself: its consumer inputs, its Rust checks, prepared or run here, then its case in
    the worker. It runs inside the card's K16 stage, or the stage of the process it inherited the
    slot from, so a cold download is measured and refused over H like a build."""
    import budget

    if spec.get("consumer_matrix"):
        from compat_matrix import prepare as consumer_inputs

        manifest["network"] = "fixed-public-inputs-then-python-loopback-only"
        manifest["consumer_inputs"] = consumer_inputs(ROOT)
    if spec.get("rust") and prepared is not None:
        # The suite creates this in memory from a successful card in THIS job, which it reuses only
        # under this card's own build key and only while its binaries are still the ones it built.
        # A standalone card always runs the compiler, lint and writer checks.
        anchor, receipt = prepared
        if receipt["source"] != manifest["source"] or receipt["lock_sha256"] != manifest["lock_sha256"]:
            raise RuntimeError("prepared Rust checks belong to a different checkout")
        environment = rust_environment()
        key = build_key(manifest["source"], environment, spec.get("features", []))
        changed = sorted(name for name in key if receipt["build_key"].get(name) != key[name])
        if changed:
            raise RuntimeError("the prepared build's key differs in " + ", ".join(changed))
        target = target_dir(environment)
        for role, entry in receipt["binaries"].items():
            if role == "release" and not spec.get("release"):
                continue
            path = target / entry["path"]
            if not path.is_file() or digest(path.read_bytes()) != entry["sha256"]:
                raise RuntimeError(f"the prepared {role} binary is not the one its build made: {entry['path']}")
        stages = [stage for stage in receipt["stages"] if spec.get("release") or stage["name"] != "rust-release"]
        if spec.get("release") and not any(stage["name"] == "rust-release" for stage in stages):
            raise RuntimeError("release build was not prepared")
        for name in [stage["name"] + ".txt" for stage in stages] + ["rust-test-executable.txt", "rust-build.json"]:
            data = (anchor / name).read_bytes()
            if digest(data) != receipt["artifacts"][name]:
                raise RuntimeError("prepared Rust evidence changed: " + name)
            (out / name).write_bytes(data)
        manifest.update(stages=stages, rust_cases=receipt["rust_cases"], binaries=receipt["binaries"],
                        cargo_lock_sha256=receipt["cargo_lock_sha256"], rust_checks_from=receipt["card"],
                        build_key=key, build_key_sha256=receipt["build_key_sha256"])
        manifest["tools"].update({k: receipt["tools"][k] for k in ("rustc", "cargo")})
    elif spec.get("rust"):
        environment = rust_environment()
        rustc = probe(["rustc", "--version"], environment)
        if not rustc.startswith("rustc 1.96.0 "):
            raise RuntimeError("locked Rust 1.96.0 required: " + rustc)
        manifest["tools"]["rustc"] = rustc
        manifest["tools"]["cargo"] = probe(["cargo", "--version"], environment)
        manifest["cargo_lock_sha256"] = digest((ROOT / "Cargo.lock").read_bytes())
        key = build_key(manifest["source"], environment, spec.get("features", []))
        manifest.update(build_key=key, build_key_sha256=key_digest(key), stages=[])
        target = target_dir(environment)
        # A card that records its footprint prepares twice: cold, once every generation has gone, then
        # warm. In the suite it reuses the prepared build like any other card and measures nothing.
        footprint = Footprint(manifest["card"], target, environment) if spec.get("footprint") else None
        try:
            for label in ("cold", "warm") if footprint else (None,):
                cleared = manifest["generations"] = clear_generations(target, None if label == "cold" else key)
                manifest["stages"] = []
                binaries, cases = prepare(spec, out / label if label == "cold" else out, environment, target, key,
                                          manifest["stages"], footprint, label)
                if footprint:
                    footprint.finish(label, cleared, manifest["stages"], binaries)
        finally:
            if footprint:  # what was measured, a failed pass included
                (out / "cold-warm-footprint.json").write_text(json.dumps(footprint.record(key), indent=2) + "\n",
                                                              encoding="utf-8")
        manifest.update(binaries=binaries, rust_cases=cases)
        (out / "rust-test-executable.txt").write_text(str(target / binaries["test"]["path"]), encoding="utf-8")
        if not all(cases.values()):
            raise RuntimeError("required Rust cleanup boundary test did not pass")
        (out / "rust-build.json").write_text(json.dumps(
            {"card": manifest["card"], "tools": {k: manifest["tools"][k] for k in ("rustc", "cargo")},
             **{k: manifest[k] for k in ("build_key", "build_key_sha256", "stages", "binaries", "generations",
                                          "rust_cases")}}, indent=2) + "\n", encoding="utf-8")
    try:
        process = budget.execute(command, cwd=ROOT, env=clean_environment(),
                                 capture_output=True, timeout=spec["timeout_seconds"])
        manifest["exit_code"] = process.returncode
        (out / "stdout.txt").write_bytes(process.stdout)
        (out / "stderr.txt").write_bytes(process.stderr)
    except subprocess.TimeoutExpired as error:
        (out / "stdout.txt").write_bytes(error.stdout or b"")
        (out / "stderr.txt").write_bytes(error.stderr or b"")
        raise RuntimeError("case timeout") from error


if __name__ == "__main__":
    sys.exit(main())
