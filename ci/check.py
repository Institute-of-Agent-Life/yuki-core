"""python ci/check.py CORE-NNN --out a/new/attempt-directory"""

import argparse
import collections
import contextlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import stat
import sys
import time
import tomllib
import uuid
from pathlib import Path

sys.dont_write_bytecode = True  # a formal run writes nothing into the checkout
from source import digest, source_identity


ROOT = Path(__file__).resolve().parents[1]
BUILD_KEY = Path(__file__).resolve().parent / "v4/build-key.json"  # the schema of a prepared build's key
JSON = "--message-format=json-render-diagnostics"  # cargo's artifacts as JSON, its diagnostics as text
# The prepare, in order: name, compiler mode, profile, cargo arguments and the seconds after which a
# stage is taken to hang. Every check, the test harness and the service binary build under the ci
# profile; release builds only for a card that packages, benchmarks or releases ("release" in
# checks.json).
STAGES = (
    ("rust-format", "format", None, ["fmt", "--all", "--", "--check"], 600),
    ("rust-clippy", "check+lint", "ci", ["clippy", "--all-targets", JSON, "--", "-D", "warnings"], 3600),
    ("rust-test-build", "test-harness", "ci", ["test", "--bin", "yuki-core", "--no-run", JSON], 3600),
    ("rust-writer-tests", "test-run", "ci", ["test", "--bin", "yuki-core", JSON, "--", "--nocapture"], 1200),
    ("rust-build", "service-binary", "ci", ["build", "--bin", "yuki-core", JSON], 3600),
    ("rust-release", "release-binary", "release", ["build", "--bin", "yuki-core", JSON], 3600),
)
# How long a card waits for a running cargo to release a build directory it would stamp or build over.
GENERATION_WAIT_SECONDS = 600
# The locks cargo 1.96 takes on a build directory, in the order it takes them (layout.rs): the build
# lock, .cargo-lock, then the artifact lock.
LOCKS = (".cargo-build-lock", ".cargo-lock", ".cargo-artifact-lock")
# The stage whose cargo reports each binary role, and the profile it builds under.
ROLES = (("rust-test-build", "test", "ci"), ("rust-build", "service", "ci"), ("rust-release", "release", "release"))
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
               "YUKI_V4_HOST", "YUKI_V4_POLICY_PATH", "YUKI_V4_ROOTS_PATH", "YUKI_V4_LEASE",
               # A run from a snapshot, as in the Mac's linux-aarch64 container, has no checkout of the
               # workspace to find it from: its container names it, for {workspace} in evidence.
               "YUKI_V4_WORKSPACE"}
    result = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    # K16 (taskbook §5.4): CI never reuses incremental state, which roughly doubles a target, and
    # ignores caller-supplied parallelism. Only the guarded Docker target gets parallel Cargo.
    result.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0",
                  CARGO_BUILD_JOBS="1", UV_OFFLINE="1", NO_PROXY="127.0.0.1,::1,localhost")
    if (result.get("YUKI_V4_HOST") == "win" and result.get("YUKI_V4_LEASE")
            and result.get("CARGO_TARGET_DIR") == "/tmp/yuki/cargo-target"
            and os.environ.get("YUKI_WIN_IMAGE", "").startswith("sha256:")
            and sys.platform == "linux" and Path("/.dockerenv").is_file()):
        result["CARGO_BUILD_JOBS"] = str(min(32, len(os.sched_getaffinity(0))))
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
    """A tool's answer from the program a stage would run, asked from ROOT as cargo is asked, so the
    toolchain the checkout selects answers. Windows' CreateProcess would search this process's PATH
    instead of the child's, so there the name is found on the child's."""
    import budget
    if os.name == "nt":
        command = budget.on_path(command, environment)
    return subprocess.check_output(command, cwd=ROOT, env=environment, text=True).strip()


def schema():
    return json.loads(BUILD_KEY.read_text(encoding="utf-8"))


def cargo_configs(environment):
    """Each cargo configuration file cargo, run from ROOT in environment, reads, highest precedence
    first, as (label, bytes, table, base): .cargo/config or .cargo/config.toml in ROOT and in every
    directory above it, then config or config.toml in CARGO_HOME; where both sit in one directory,
    cargo reads config alone, and so does this. base is the directory a relative path the file gives
    is relative to: the one holding its .cargo directory. A label names a file by where it sits
    relative to the checkout or the cargo home, never by this machine's paths. One that includes other
    files, or moves cargo's build or target directory, is refused: the key would not follow what it
    reads, and the cleaner and the footprint would not see what it writes."""
    home = Path(environment.get("CARGO_HOME") or Path.home() / ".cargo")
    places = [("checkout" + "/.." * depth + "/.cargo", folder / ".cargo")
              for depth, folder in enumerate([ROOT, *ROOT.parents])] + [("CARGO_HOME", home)]
    found, seen = [], set()
    for label, folder in places:
        for name in ("config", "config.toml"):
            path = folder / name
            if not path.is_file() or path.resolve() in seen:
                continue
            seen.add(path.resolve())
            if name == "config.toml" and (folder / "config").is_file():
                continue  # cargo reads config alone where both are
            data = path.read_bytes()
            try:
                table = tomllib.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
                raise RuntimeError(f"cargo configuration {label}/{name} is not TOML: {error}") from error
            build = table.get("build") if isinstance(table.get("build"), dict) else {}
            moved = ["include"] * ("include" in table) + ["build." + key for key in ("build-dir", "target-dir")
                                                          if key in build]
            if moved:
                raise RuntimeError(f"cargo configuration {label}/{name} sets {', '.join(moved)}, which CI refuses: "
                                   "the build key cannot follow an included file, and a moved build or target "
                                   "directory leaves the controlled CARGO_TARGET_DIR")
            found.append((label + "/" + name, data, table, folder.parent))
    return found


def configured(configs, *keys):
    """The value the highest-precedence configuration gives at keys, or None."""
    return next((value for value, _ in settings(configs, *keys)), None)


def settings(configs, *keys):
    """Each value a configuration gives at keys, highest precedence first, with the directory a relative
    path in it is relative to."""
    for _, _, table, base in configs:
        value = table
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        if value is not None:
            yield value, base


def named(environment, names):
    """The values of names in environment, each name matched as the platform matches it."""
    fold = (lambda name: name.upper()) if os.name == "nt" else (lambda name: name)
    values = {fold(name): value for name, value in environment.items()}
    return {name: values[fold(name)] for name in names if fold(name) in values}


def identify(program, environment, setting=None, base=None):
    """A native tool as a build in environment runs it: the program named, the setting that named it
    (None for a platform default), the file it resolves to (portable), that file's SHA-256, and the
    first line its --version prints. A name without a directory is found on the build's PATH; a
    relative path a cargo configuration gives is relative to base. Path and digest are None when it is
    not found, which is refused, with RuntimeError, for a tool a setting names: the build runs it, and
    the key could not tell it from another."""
    import budget
    given = Path(program)
    if base is not None and (os.sep in program or "/" in program) and not given.is_absolute():
        given = Path(base) / given
    if os.sep in program or "/" in program:
        path = str(given) if given.is_file() else None
    else:
        path = shutil.which(program, path=named(environment, ["PATH"]).get("PATH", ""))
    if not path:
        if setting:
            raise RuntimeError(f"the native tool {budget.portable(program)} that {setting} names cannot be found, so "
                               "the build key cannot identify a tool the build runs")
        return {"program": program, "setting": None, "path": None, "sha256": None, "version": None}
    try:
        said = subprocess.run([path, "--version"], cwd=ROOT, env=environment, capture_output=True, timeout=60)
        lines = [line.strip() for line in (said.stdout + said.stderr).decode("utf-8", "replace").splitlines()]
        version = next((line for line in lines if line), None)
    except (OSError, subprocess.SubprocessError):
        version = None
    return {"program": program, "setting": setting, "path": budget.portable(str(Path(path).absolute())),
            "sha256": digest(Path(path).read_bytes()), "version": version}


def build_environment(environment, configs):
    """environment as cargo hands it to build scripts: each [env] variable of the cargo configurations
    added, the highest-precedence one's, unless environment already sets it and the entry does not
    force it; a relative one made absolute against its configuration's base. Returns the variables,
    and where each [env] one came from."""
    found, origin = dict(environment), {}
    present = {name.upper() if os.name == "nt" else name for name in environment}
    for label, _, table, base in reversed(configs):  # the highest precedence applied last
        for name, entry in (table.get("env") or {}).items():
            spec = entry if isinstance(entry, dict) else {"value": entry}
            if not isinstance(spec.get("value"), str):
                continue
            if (name.upper() if os.name == "nt" else name) in present and not spec.get("force"):
                continue
            found[name] = str(Path(base) / spec["value"]) if spec.get("relative") else spec["value"]
            origin[name] = f"[env] {name} in {label}"
    return found, origin


def native_tools(environment, triple, configs, host):
    """The native tools a build for triple runs, each identified as identify() does, by the setting that
    names it: the C compiler, C++ compiler and archiver the cc crate picks, from the variables build
    scripts get ([env] included; CC_<triple>, CC_<triple_with_underscores>, TARGET_CC or HOST_CC, then
    CC, and the same for CXX and AR), else its default for the target; the linker rustc runs
    (CARGO_TARGET_<TRIPLE>_LINKER, else target.<triple>.linker), else its default; target.<triple>.ar
    as TARGET_AR when set, which cargo 1.96 no longer runs; and RUSTC_WRAPPER and
    RUSTC_WORKSPACE_WRAPPER (or build.rustc-wrapper and build.rustc-workspace-wrapper) when set, which
    run every rustc. A tool a setting names that cannot be found is refused."""
    msvc, mingw = triple.endswith("-windows-msvc"), triple.endswith("-windows-gnu")
    underscored = triple.replace("-", "_")
    variables, origin = build_environment(environment, configs)
    defaults = {"CC": "cl" if msvc else "gcc" if mingw else "cc", "CXX": "cl" if msvc else "g++" if mingw else "c++",
                "AR": "lib" if msvc else "ar"}
    kind = "HOST" if triple == host else "TARGET"
    tools = {}
    for role, default in defaults.items():
        names = [f"{role}_{triple}", f"{role}_{underscored}", f"{kind}_{role}", role]
        given = named(variables, names)
        name = next((n for n in names if given.get(n)), None)
        tools[role] = identify(given[name], variables, origin.get(name, name)) if name else identify(default, variables)
    linker = "CARGO_TARGET_" + underscored.upper().replace(".", "_") + "_LINKER"
    configured_linker = next(settings(configs, "target", triple, "linker"), None)
    if named(environment, [linker]).get(linker):
        tools["LINKER"] = identify(named(environment, [linker])[linker], environment, linker)
    elif configured_linker:
        tools["LINKER"] = identify(configured_linker[0], environment, f"target.{triple}.linker", configured_linker[1])
    else:
        tools["LINKER"] = identify("link" if msvc else "gcc" if mingw else "cc", environment)
    archiver = next(settings(configs, "target", triple, "ar"), None)
    if archiver:
        try:
            tools["TARGET_AR"] = identify(archiver[0], environment, f"target.{triple}.ar", archiver[1])
        except RuntimeError:  # cargo does not run it, so not finding it refuses nothing
            tools["TARGET_AR"] = {"program": archiver[0], "setting": f"target.{triple}.ar", "path": None,
                                  "sha256": None, "version": None}
    for role, key in (("RUSTC_WRAPPER", "rustc-wrapper"), ("RUSTC_WORKSPACE_WRAPPER", "rustc-workspace-wrapper")):
        from_environment = named(environment, [role]).get(role)
        from_config = next(settings(configs, "build", key), None)
        if from_environment:
            tools[role] = identify(from_environment, environment, role)
        elif from_config and from_config[0]:
            tools[role] = identify(from_config[0], environment, f"build.{key}", from_config[1])
    return tools


def build_key(source, environment, features):
    """The key of the Rust build cargo would make from source in environment (ci/v4/build-key.json):
    every input cargo or the native toolchain reads that changes what they write. A prepared build is
    reused only under an equal key."""
    layout = schema()
    rustc = probe(["rustc", "-vV"], environment)
    host = next((line.split(":", 1)[1].strip() for line in rustc.splitlines() if line.startswith("host:")), None)
    configs = cargo_configs(environment)
    triple = named(environment, ["CARGO_BUILD_TARGET"]).get("CARGO_BUILD_TARGET") or configured(configs, "build", "target")
    if isinstance(triple, list):
        if len(triple) != 1:
            raise RuntimeError("CI builds for one target; the cargo configuration names " + str(triple))
        triple = triple[0]
    explicit = triple is not None
    triple = triple or host
    if not triple:
        raise RuntimeError("rustc -vV names no host, and no target is set")
    files = source["files"]

    def tree(prefixes):
        return digest(json.dumps({name: sha for name, sha in files.items() if name.startswith(tuple(prefixes))},
                                 sort_keys=True).encode())

    def rustflags(table):
        found = {"build": (table.get("build") or {}).get("rustflags")}
        found.update({"target." + name: spec.get("rustflags") for name, spec in (table.get("target") or {}).items()
                      if isinstance(spec, dict)})
        return {name: value for name, value in found.items() if value is not None}
    native = layout["native_toolchain"]
    toolchain = named(environment, native["environment"])
    toolchain.update({name: value for name, value in environment.items()
                      if name.upper().startswith(tuple(native["prefixes"])) and name.upper() not in native["except"]})
    inputs = layout["build_script_inputs"]
    key = {
        "source_tree_sha256": source["tree_sha256"], "source_dirty": source["dirty"],
        "cargo_lock_sha256": files.get("Cargo.lock"), "rustc": rustc,
        "target": {"triple": triple, "explicit": explicit},
        "features": sorted(features), "profile": layout["profile"],
        "rustflags": {"environment": named(environment, layout["rustflags"]),
                      "configuration": {label: flags for label, _, table, _ in configs if (flags := rustflags(table))}},
        "build_script_inputs_sha256": digest(json.dumps({"files": tree(inputs["paths"]), "environment": {
            name: environment.get(name) for name in inputs["environment"]}}, sort_keys=True).encode()),
        "sdk_source_sha256": tree(layout["sdk_source"]),
        "native_toolchain_sha256": digest(json.dumps(toolchain, sort_keys=True).encode()),
        "cargo_config_sha256": digest(json.dumps({label: digest(data) for label, data, _, _ in configs},
                                                 sort_keys=True).encode()),
        "native_tools": native_tools(environment, triple, configs, host),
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


def generation_dirs(key, profile):
    """The build directories cargo writes for profile under key, relative to the target directory:
    <profile>, and with an explicit target also <triple>/<profile>, its host directory staying
    <profile>."""
    return [profile] + ([key["target"]["triple"] + "/" + profile] if key["target"]["explicit"] else [])


def is_link(path):
    """Whether path is a symbolic link, a junction or any other reparse point."""
    import budget
    try:
        facts = os.lstat(path)
    except FileNotFoundError:
        return False
    return (stat.S_ISLNK(facts.st_mode) or budget.inventory.is_link(Path(path))
            or bool(getattr(facts, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def reparse_point(path):
    """The first of path's directories, from the top down to path itself, that Windows marks a reparse
    point (FILE_ATTRIBUTE_REPARSE_POINT), a junction or mount point whose path resolves to itself
    included; None when there is none, or none yet where the rest is missing."""
    for part in [*reversed(path.parents), path]:
        try:
            facts = os.lstat(part)
        except FileNotFoundError:
            return None
        if getattr(facts, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return part
    return None


def target_root(target, make=False):
    """The cargo target directory target, absolute, once it and every directory above it are found
    to be reached without any link and to be no reparse point; made first when make and it is
    missing, else None while it is missing. Refused, with RuntimeError, otherwise: nothing is listed,
    emptied, built, stamped or read through a link, a junction or another reparse point. Preparing,
    reusing a prepared build and the cleaner all reach the target through it."""
    import budget
    path = Path(target).absolute()
    for _ in ("before", "after") if make else ("now",):
        marked = reparse_point(path)
        if marked is not None:
            raise RuntimeError("the cargo target directory is reached through a reparse point: "
                               + budget.portable(str(marked)))
        try:
            found = budget.make_real_dir(path) if make else budget.real_dir(path) if os.path.lexists(path) else None
        except OSError as error:
            raise RuntimeError("the cargo target directory is reached through a link, or is no directory: "
                               + budget.portable(str(error))) from error
    return found


def inside(target, relative):
    """target/relative, a build directory of the cargo target directory target. Refused, with
    RuntimeError, when target is not reached without links, when any part of it below target is a
    link, a junction or another reparse point, or when it does not resolve inside target."""
    import budget
    base = target_root(target)
    if base is None:
        raise RuntimeError("the cargo target directory does not exist")
    path = base
    for part in Path(relative).parts:
        path = path / part
        if is_link(path):
            raise RuntimeError(f"build generation {relative} is reached through a link: {budget.portable(str(path))}")
    if os.path.lexists(path) and not path.resolve().is_relative_to(base):
        raise RuntimeError(f"build generation {relative} does not resolve inside the cargo target directory")
    return path


def made(target, relative):
    """inside(target, relative), each missing directory made after its parent was checked."""
    path = target_root(target, make=True)
    for part in Path(relative).parts:
        path = path / part
        with contextlib.suppress(FileExistsError):
            os.mkdir(path)
        inside(target, Path(path).relative_to(Path(target).absolute()))
        if not path.is_dir():
            raise RuntimeError(f"build generation {relative} is not a directory")
    return inside(target, relative)


def stamp_path(directory):
    path = directory / schema()["stamp"]
    if is_link(path):
        raise RuntimeError("the stamp of build generation " + directory.name + " is a link")
    return path


def recorded(directory):
    """The stamp of a build directory, or None when it has none it can trust: missing, unreadable or a link."""
    try:
        return json.loads(stamp_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return None


def write_stamp(directory, content):
    """Write a build directory's stamp whole: a new file beside it, then renamed over it. A stamp that is a
    link is refused, never written through."""
    path = stamp_path(directory)
    temporary = directory / (path.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(json.dumps(content, sort_keys=True).encode("utf-8"))
    os.replace(temporary, stamp_path(directory))


def cargo_locks(directory):
    """The lock files of a build directory, cargo's (LOCKS) and any other .cargo*lock beside them: a
    directory that holds one is a build directory, and emptying it keeps them."""
    return sorted(p for p in directory.glob(".cargo*lock") if p.is_file() and not is_link(p))


def is_generation(directory):
    """Whether directory is a build directory: one of a profile cargo or CI builds (debug, release, the
    schema's profiles), one with a stamp of a generation, or one laid out as cargo lays its own, with
    its lock files or fingerprints. A cache restored without cargo's lock files is found all the same."""
    stamp = recorded(directory)
    return (directory.name in {"debug", "release", *schema()["profiles"]}
            or (isinstance(stamp, dict) and isinstance(stamp.get("generation"), dict))
            or bool(cargo_locks(directory)) or (directory / ".fingerprint").is_dir())


def generations(target):
    """The build directories under the cargo target directory target, by their path relative to it:
    <profile>, or <triple>/<profile> for an explicit target, each as is_generation() finds it; and the
    entries refused because they are links. Nothing is listed through a link: target itself and every
    directory above it must be reached without one (target_root)."""
    found, refused = [], []
    base = target_root(target)
    if base is None:
        return found, refused
    for child in sorted(base.iterdir()):
        if is_link(child):
            refused.append(child.name)
        elif child.is_dir() and is_generation(child):
            found.append(child.name)
        elif child.is_dir():
            for inner in sorted(child.iterdir()):
                if is_link(inner):
                    refused.append(child.name + "/" + inner.name)
                elif inner.is_dir() and is_generation(inner):
                    found.append(child.name + "/" + inner.name)
    return found, refused


def clear_generations(target, key=None):
    """Empty each expired generation under the cargo target directory target: a build directory of a
    profile CI no longer builds, for a target this build does not name, or whose recorded generation
    is not key's. With key None every generation has expired, as before a cold build. A generation is
    emptied while every lock cargo takes on it is held, its lock files and the directory kept; one a
    running cargo holds stays whole, fingerprints and all. A generation reached through a link is
    refused, never listed or emptied. Returns the generations emptied (removed, or already empty),
    kept, in use and refused, by their path relative to target."""
    result = {"removed": [], "empty": [], "kept": [], "in_use": [], "refused": []}
    found, result["refused"] = generations(target)
    profiles = schema()["profiles"]
    for name in found:
        try:
            directory = inside(target, name)
            stamp_path(directory)
        except RuntimeError:
            result["refused"].append(name)
            continue
        profile = Path(name).name
        current = key is not None and profile in profiles and name in generation_dirs(key, profile)
        if current and (recorded(directory) or {}).get("generation") == generation(key, profile):
            result["kept"].append(name)
            continue
        removed = remove_generation(directory)
        result["in_use" if removed is None else "removed" if removed else "empty"].append(name)
    return result


@contextlib.contextmanager
def holding(directory, wait=0):
    """Hold every lock cargo 1.96 takes on a build directory (LOCKS), as a running cargo holds them.
    A lock file cargo has not made yet is made, since cargo opens that same file; none is deleted.
    The locks are tried in cargo's own order without waiting; while any is busy, every one taken is
    released and all are tried again, until wait seconds have passed, so the cleaner never waits
    holding a lock a running cargo needs next. Yields True holding all of them, else False holding
    none; no lock held is never taken as held."""
    opened, locked = [], []
    try:
        for name in LOCKS:
            path = Path(directory) / name
            if is_link(path):
                raise RuntimeError(f"cargo's lock {name} in a build generation is a link")
            opened.append(os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                                  | getattr(os, "O_BINARY", 0), 0o644))
        deadline = time.monotonic() + wait
        while True:
            for fd in opened:
                if not take(fd):
                    break
                locked.append(fd)
            if len(locked) == len(LOCKS):
                break
            while locked:
                give(locked.pop())
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        yield len(locked) == len(LOCKS)
    finally:
        while locked:
            give(locked.pop())
        for fd in opened:
            os.close(fd)


def empty_generation(directory):
    """Remove every entry of a build directory whose locks the caller holds, but cargo's lock files.
    Returns how many entries went."""
    import budget
    locks = set(cargo_locks(directory))
    removed = 0
    for child in sorted(directory.iterdir()):
        if child not in locks:
            budget.inventory_remove(child)
            removed += 1
    return removed


def remove_generation(directory):
    """Empty a build directory while holding every lock cargo takes on it, releasing them only once it
    is empty: a cargo waiting on a lock finds it empty, and locks the very file every later cargo
    locks. None, with nothing removed, while a cargo holds any; else how many entries went."""
    with holding(directory) as held:
        return empty_generation(directory) if held else None


def ready(target, key, profile, environment, logs):
    """Make profile's build directories ready for a build under key, before its first stage: each
    reached without links, inside target, and not held by a running cargo, waiting up to
    GENERATION_WAIT_SECONDS for it. One of another generation is emptied under its locks. One whose
    stamp names another source has cargo itself drop the local packages' artifacts (cargo clean -p),
    so their rebuild follows their content rather than their mtimes. Each is stamped last. Returns
    what was cleaned, and the binaries' digests the stamps of an unchanged generation record."""
    wanted = generation(key, profile)
    source = {"tree_sha256": key["source_tree_sha256"], "dirty": key["source_dirty"]}
    stale, stamped = [], {}
    for relative in generation_dirs(key, profile):
        directory = made(target, relative)
        stamp_path(directory)
        with holding(directory, GENERATION_WAIT_SECONDS) as held:
            if not held:
                raise RuntimeError(f"build generation {relative} is in use by a running cargo after "
                                   f"{GENERATION_WAIT_SECONDS} s; it was neither stamped nor built over")
            found = recorded(directory)
            if (found or {}).get("generation") != wanted:
                empty_generation(directory)
                write_stamp(directory, {"generation": wanted, "source": source})
            elif found.get("source") != source:
                stale.append(relative)
            else:
                stamped.update(found.get("binaries") or {})
    cleaned = None
    if stale:
        cleaned = clean(profile, environment, logs, key["target"]["triple"])
        restamp(target, key, profile)
    return {"directories": generation_dirs(key, profile), "source_changed": stale, "cleaned": cleaned,
            "stamped": stamped}


def restamp(target, key, profile, binaries=None):
    """Stamp each of profile's build directories with its generation and source under key, and the one
    that holds its binaries with their digests, binaries by role; under every lock cargo takes."""
    source = {"tree_sha256": key["source_tree_sha256"], "dirty": key["source_dirty"]}
    folders = generation_dirs(key, profile)
    for relative in folders:
        directory = inside(target, relative)
        with holding(directory, GENERATION_WAIT_SECONDS) as held:
            if not held:
                raise RuntimeError(f"build generation {relative} is in use by a running cargo after "
                                   f"{GENERATION_WAIT_SECONDS} s; it was not stamped")
            stamp = {"generation": generation(key, profile), "source": source}
            if binaries and relative == folders[-1]:
                stamp["binaries"] = binaries
            write_stamp(directory, stamp)


def stale_binaries(records, readied):
    """Each profile with a binary cargo called fresh whose bytes are neither the ones its generation's
    stamp records, a digest missing included, nor ones this prepare compiled, with why: cargo's
    fingerprint vouches for its inputs, never for the bytes now at the path."""
    compiled = {(a["executable"], a["sha256"]) for record in records for a in record.get("yuki_core", [])
                if a["executable"] and not a["fresh"]}
    stages, found = {record["name"]: record for record in records}, {}
    for name, role, profile in ROLES:
        for artifact in (stages.get(name) or {}).get("yuki_core", []):
            if not (artifact["executable"] and artifact["fresh"] and artifact["test"] == (role == "test")):
                continue
            want = ((readied.get(profile) or {}).get("stamped") or {}).get(role)
            if want != artifact["sha256"] and (artifact["executable"], artifact["sha256"]) not in compiled:
                found.setdefault(profile, []).append(
                    f"cargo called the {role} binary {artifact['executable']} fresh, but its generation's stamp "
                    + ("records other bytes" if want else "records no digest of it"))
    return found


def clean(profile, environment, logs, triple):
    """Have cargo drop the artifacts of every local package, the workspace and its path dependencies,
    under profile, as cargo resolves them for triple, the build's target: offline, the downloads of the
    host's crates are all a card's fetch must find (budget.fetch_crates()). Returns the packages and the
    command; the log is rust-clean-<profile>.txt, or rust-clean-<profile>-<n>.txt when a prepare cleans
    the profile again."""
    import budget
    logs = Path(logs)
    listed = budget.execute(["cargo", "metadata", "--format-version", "1", "--locked", "--offline",
                             "--filter-platform", triple], cwd=ROOT, env=environment, capture_output=True,
                            timeout=600)
    if listed.returncode:
        (logs / ("rust-clean-" + profile + ".txt")).write_bytes(listed.stdout + listed.stderr)
        raise RuntimeError("cargo metadata failed; see rust-clean-" + profile + ".txt")
    packages = sorted({p["name"] for p in json.loads(listed.stdout)["packages"] if p.get("source") is None})
    if not packages:
        raise RuntimeError("cargo metadata names no local package to clean")
    command = ["cargo", "clean", "--locked", "--offline", *[a for p in packages for a in ("-p", p)], "--profile", profile]
    done = budget.execute(command, cwd=ROOT, env=environment, capture_output=True, timeout=600)
    log, n = f"rust-clean-{profile}.txt", 1
    while (logs / log).exists():
        n += 1
        log = f"rust-clean-{profile}-{n}.txt"
    (logs / log).write_bytes(done.stdout + done.stderr)
    if done.returncode:
        raise RuntimeError("cargo clean failed; see " + log)
    return {"packages": packages, "command": command}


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

    # The evidence is committed to a public repository: its paths name {workspace} and {home}, and never the
    # lease's token, which names a linux-aarch64 run's directory.
    token = os.environ.get("YUKI_V4_LEASE")
    manifest = {
        "format_version": 1, "card": args.card, "status": "failed", "exit_code": 1,
        "command": ["python", "ci/check.py", args.card, "--out", budget.public(str(args.out), token)],
        "worker_command": [budget.public(part, token) for part in command], "platform": platform.platform(),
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
            # While a suite runs, every card it runs keeps the suite's prepared build through its stage's
            # warning-line reclaim, one that builds no Rust included: the Rust cards after it reuse it.
            keep = prepared_dirs(prepared[1]) if prepared else ()
            k16_stage(guard, lambda: work(args, spec, out, manifest, command, prepared, guard), out, manifest, keep)
        else:
            work(args, spec, out, manifest, command, prepared, guard)
        result_path = out / "case-result.json"
        if not result_path.exists():
            raise RuntimeError("worker did not produce a case result")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        manifest["assertions"] = result["assertions"]
        if manifest["exit_code"] or result["failure"]:
            raise RuntimeError(result["failure"] or "worker failed")
        if not result["assertions"]:
            raise RuntimeError("empty case")
        from assertions import platform_of
        here = platform_of(manifest)  # the registry's key: Linux by its architecture
        required, scope = required_assertions(args.card, here)
        missing = unanswered(required, result["assertions"])
        manifest["required_assertions"] = {"registry": "ci/assertions.json", "platform": here, "scope": scope,
                                           "required": sum(required.values()), "missing": missing}
        if missing:
            raise RuntimeError(f"{len(missing)} assertion(s) ci/assertions.json requires of {args.card} on {here} "
                               "did not pass as often as its verified runs passed them: " + "; ".join(missing[:5]))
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


def required_assertions(card, platform_name):
    """What ci/assertions.json requires of card's case on platform_name ("linux-x86_64", "linux-aarch64",
    "macos" or "windows"), as {name: count}, and where it came from: the assertions that platform's
    verified runs of card passed, each as often as the fewest of them passed it, or, with no verified
    run on that platform, what the runs of every platform passed ("platform" or "every platform"). They
    live apart from the case, so an edit that drops an assertion, or a repeat of one, cannot drop it
    from what the card must answer for; a case may add assertions freely."""
    registry = json.loads((ROOT / "ci/assertions.json").read_text(encoding="utf-8"))
    if registry.get("format_version") != 2:
        raise RuntimeError("ci/assertions.json must be format 2, counted per platform")
    own = (registry["platforms"].get(card) or {}).get(platform_name)
    required, scope = (own, "platform") if own else (registry["cards"].get(card), "every platform")
    if not required:
        raise RuntimeError("ci/assertions.json requires no assertion of " + card + "; every card must name its own")
    return required, scope


def unanswered(required, assertions):
    """Each required name, {name: count}, that the passed assertions answer fewer times, as
    "<name>: passed <n> of <count>", every name counted by its normalized form (ci/assertions.py), so
    a name that carries a run's UUID or temporary path answers for the registry's. A failed assertion
    answers for nothing."""
    from assertions import normalized
    passed = collections.Counter(normalized(a["name"]) for a in assertions if a.get("passed") is True)
    wanted = collections.Counter()
    for name, count in required.items():
        wanted[normalized(name)] += count
    return [f"{name}: passed {passed[name]} of {count}" for name, count in wanted.items() if passed[name] < count]


def prepared_dirs(receipt):
    """The build directories of a suite's prepared build, by the anchor's receipt: every profile's
    generation under its key, the explicit target's and the host's alike."""
    target = target_dir(rust_environment())
    return sorted({str(target / relative) for profile in schema()["profiles"]
                   for relative in generation_dirs(receipt["build_key"], profile)})


def keep_prepared(receipt):
    """Empty the shared cargo target but for the suite's prepared build, by the anchor's receipt: each of its build
    directories stays whole, and each folder above one keeps nothing else. What a card built there for itself, as
    CORE-074 builds the Rust SDK's probes, goes, an explicit target's debug/ as the host's."""
    sys.path.insert(0, str(ROOT / "ci/v4"))
    import budget
    target = target_dir(rust_environment())
    kept = {Path(path).relative_to(target).parts for path in prepared_dirs(receipt)}

    def shed(folder, prefix):
        below = [parts[len(prefix):] for parts in kept if parts[:len(prefix)] == prefix and len(parts) > len(prefix)]
        whole = {rest[0] for rest in below if len(rest) == 1}
        above = {rest[0] for rest in below} - whole
        budget.empty(folder, keep=whole | above)
        for name in above:
            shed(folder / name, prefix + (name,))
    shed(target, ())


def k16_stage(guard, work, out, manifest, keep=()):
    """Run a business build's work in its own K16 stage: refused before it starts while the host is
    over H, and failed by any observation over H. The record is written to k16-stage.json whatever
    happens, a Ctrl-C included; the work's own failure, else the stage's, fails the card. The
    warning-line reclaim keeps the paths in keep, a prepared build the work still reads."""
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
                          reclaim=lambda: lease.reclaim(keep=keep), lease=lease, save=save,
                          switch=lease.reclaim_inactive,
                          cleanup=lambda: budget.empty(cfg["env_root"] / policy["controlled_env"]["TMPDIR"]))
    if failure:
        raise failure[0]
    if record["status"] != "pass" or record["validation"]:
        raise RuntimeError("K16 stage failed: " + "; ".join(record["problems"] + record["validation"]))


class Footprint:
    """A card's cold and warm prepare, each stage between its own K16 observations of the host, with
    the controlled target's and cargo home's own bytes at the same moments. Each stage opens as any K16
    stage does: over the warning line, the slot's reclaim runs first, keeping this build's own
    generations, which later stages still read. Under the K16 guard, in the host's slot, only."""

    def __init__(self, card, target, environment, lease, keep):
        import budget
        if not os.environ.get("YUKI_V4_HOST"):
            raise RuntimeError("a footprint is measured only under the host's K16 guard")
        self.card, self.target, self.lease, self.keep = card, target, lease, [str(path) for path in keep]
        self.home = Path(environment.get("CARGO_HOME") or Path.home() / ".cargo")
        self.policy, self.cfg = budget.load_policy(), budget.host(budget.load_roots())
        self.environment = {name: environment.get(name) for name in ("CARGO_BUILD_JOBS", "CARGO_INCREMENTAL")}
        self.environment["CARGO_TARGET_DIR"] = budget.portable(str(target))
        self.passes = {}

    @staticmethod
    def size(path):
        """The bytes under path; an entry that cannot be read fails the measurement, never counts as zero."""
        import budget
        total = budget.walk([path])
        if total["unreadable"]:
            raise OSError(f"{len(total['unreadable'])} entries under {budget.portable(str(path))} could not be read, "
                          f"first {budget.portable(str(total['unreadable'][0]))}")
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
        record = budget.stage(f"{self.cfg['name']}:{self.card}:{label}:{name}", body, measure, self.policy,
                              reclaim=lambda: self.lease.reclaim(keep=self.keep), lease=self.lease)
        part = {"stage": name, "status": record["status"], "problems": [budget.portable(p) for p in record["problems"]],
                "seconds": round(time.monotonic() - started, 3), "observations": len(record["observations"]),
                "opened": budget.opening(record), "reclaim": record.get("reclaim"), "reclaimed": record["reclaimed"],
                "validation": budget.validate(record, self.policy)}
        part.update({key: record[key] for key in ("pre_stage", "peak_observed", "post_stage", "post_cleanup")})
        part["record"] = dict(record, problems=part["problems"])  # the K16 record itself, to validate as written
        for kind in ("core_target", "cargo_home"):
            values = [sample[kind] for sample in samples]
            part[kind] = {"pre": values[0], "peak": max(values), "post": values[-1]} if values else None
        self.passes.setdefault(label, {"stages": []})["stages"].append(part)
        if failure:
            raise failure[0]
        if record["status"] != "pass" or part["validation"]:
            raise RuntimeError(f"K16 stage {label} {name} failed: " + "; ".join(part["problems"] + part["validation"]))
        return part

    def finish(self, label, cleared, stages, binaries):
        done = self.passes.setdefault(label, {"stages": []})
        units = {s["name"]: s["units"] for s in stages}
        last = {part["stage"]: part for part in done["stages"]}  # a prepare that rebuilt ran its stages twice
        for part in done["stages"]:
            part["units"] = units.get(part["stage"]) if last[part["stage"]] is part else None
            if last[part["stage"]] is not part:
                part["superseded"] = True
        done.update(cleared=cleared, binaries=binaries,
                    peak_observed=max(s["peak_observed"] for s in done["stages"]),
                    core_target_peak=max(s["core_target"]["peak"] for s in done["stages"]),
                    seconds=round(sum(s["seconds"] for s in done["stages"]), 3))

    def record(self, key):
        import budget
        return {"card": self.card, "host": self.cfg["name"], "h_bytes": self.policy["hard_limit_bytes"],
                "warning_bytes": self.policy["warning_bytes"], "build_key_sha256": key_digest(key),
                "slot": "inherited" if isinstance(self.lease, budget.Inherited) else "held",
                "definition": {"cold": "every build generation under the controlled CARGO_TARGET_DIR emptied first; "
                                       "the cargo home's downloaded crates kept",
                               "warm": "the same prepare again, on what the cold pass left"},
                "measurement": "each stage: the host total before, during (every observation interval) and after it, "
                               "as budget.stage() observes a K16 stage, with the slot's warning-line reclaim before "
                               "it when it opens over the warning line, keeping this build's generations; "
                               "core_target and cargo_home are walked at the same moments, and an entry that "
                               "cannot be read fails the stage",
                "keep": [budget.portable(path) for path in self.keep],
                # In the arm64 container the target and the cargo home are each a tmpfs, whose bytes the host
                # total holds through the slot holder, which asks the container for them (budget.py contain).
                "core_target_backing": "memory (tmpfs)" if budget.mount_type(self.target) == "tmpfs" else "disk",
                "cargo_home_backing": "memory (tmpfs)" if budget.mount_type(self.home) == "tmpfs" else "disk",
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
    """One yuki-core compiler artifact, as cargo reported it, an executable with the digest it has the
    moment its stage ends, before any later stage could write over it."""
    import budget

    def place(path):
        if path is None:
            return None
        for inside, root in ((Path(path), Path(target)), (Path(path).resolve(), Path(target).resolve())):
            with contextlib.suppress(ValueError):
                return inside.relative_to(root).as_posix()
        return budget.portable(path)
    settings = message["profile"]
    executable = message.get("executable")
    return {"kind": message["target"]["kind"], "test": settings["test"], "opt_level": settings["opt_level"],
            "debuginfo": settings["debuginfo"], "debug_assertions": settings["debug_assertions"],
            "overflow_checks": settings["overflow_checks"], "fresh": message["fresh"],
            "metadata_only": all(f.endswith(".rmeta") for f in message["filenames"]),
            "executable": place(executable),
            "sha256": digest(Path(executable).read_bytes()) if executable and Path(executable).is_file() else None}


def verify(target, binaries, what):
    """Raise, naming each, unless every binary at its path under target still has the digest it was
    recorded with. Each is read only once target and the directories between it and the binary are
    found to be reached without links or reparse points (inside)."""
    def place(entry):
        relative = Path(entry["path"])
        return inside(target, relative.parent) / relative.name
    changed = [f"the {role} binary {entry['path']}" for role, entry in binaries.items()
               if not place(entry).is_file() or digest(place(entry).read_bytes()) != entry["sha256"]]
    if changed:
        raise RuntimeError(" and ".join(changed) + f" {'is' if len(changed) == 1 else 'are'} not {what}")


def prepare(spec, logs, environment, target, key, records, footprint=None, label=None):
    """The Rust checks under key: each profile's build directories made ready for its generation and
    this source before its first stage, then the stages of STAGES this card needs, each recorded in
    records as it starts. As soon as a stage that makes a binary ends, before any later stage runs, a
    binary cargo called fresh whose bytes its generation's stamp does not record, nor this prepare
    compiled, has cargo clean -p the local packages under that profile alone, and that profile's stages
    run once more from its first; so a stale test harness is rebuilt right after cargo test --no-run,
    before any test runs, and what another profile built and verified in this prepare stays as it is.
    Before the tests run, the harness is confirmed to still have the bytes its build reported. A
    prepare that verifies stamps each binary's digest. Returns the binaries by role, the required
    cases' results and what each profile's readying did. The tests that ran must be the harness the
    test build made; the service binary is the bin artifact cargo reported for rust-build, not a
    test, and the release binary the one it reported for rust-release, each with the bytes it had
    then, and neither the harness."""
    logs.mkdir(parents=True, exist_ok=True)
    features = spec.get("features", [])
    readied, rebuilt, outputs = {}, [], {}
    makes = {name for name, _, _ in ROLES}
    planned = [stage for stage in STAGES if stage[0] != "rust-release" or spec.get("release")]
    index = 0
    while index < len(planned):
        name, mode, profile, arguments, timeout = planned[index]
        index += 1
        command = ["cargo", *arguments]
        if profile:
            if profile not in readied:
                readied[profile] = ready(target, key, profile, environment, logs)
            command = ["cargo", arguments[0], "--locked", "--offline", "--profile", profile,
                       *(["--features", ",".join(features)] if features else []), *arguments[1:]]
        if name == "rust-writer-tests":  # the harness about to run is the one its build reported
            built = [a for r in records if r["name"] == "rust-test-build" for a in r["yuki_core"]
                     if a["test"] and a["executable"]]
            verify(target, {"test": {"path": a["executable"], "sha256": a["sha256"]} for a in built},
                   "what the test build reported: bytes changed before the tests ran")

        def run(name=name, mode=mode, profile=profile, command=command, timeout=timeout):
            outputs[name] = cargo(name, mode, profile, command, timeout, environment, logs, target, records)
        if footprint:
            footprint.stage(label, name, run)
        else:
            run()
        stale = stale_binaries(records, readied).get(profile) if name in makes else None
        if not stale:
            continue
        if any(profile in attempt["cleaned"] for attempt in rebuilt):
            raise RuntimeError("rebuilt from source, yet " + "; ".join(stale))
        cleaned = clean(profile, environment, logs, key["target"]["triple"])
        rebuilt.append({"because": {profile: stale}, "cleaned": {profile: cleaned["packages"]},
                        "superseded": [{k: record.get(k) for k in ("name", "units", "seconds")}
                                       for record in records if record["profile"] == profile]})
        records[:] = [record for record in records if record["profile"] != profile]
        restamp(target, key, profile)  # its stamp keeps no digest of what cargo dropped
        readied[profile]["stamped"] = {}
        index = next(i for i, stage in enumerate(planned) if stage[2] == profile)
    stages = {record["name"]: record for record in records}
    harness = [a for a in stages["rust-test-build"]["yuki_core"] if a["test"] and a["executable"]]
    if len(harness) != 1:
        raise RuntimeError("the test build made no single test harness")
    ran = [a for a in stages["rust-writer-tests"]["yuki_core"] if a["test"]]
    if [(a["executable"], a["fresh"], a["sha256"]) for a in ran] != [(harness[0]["executable"], True, harness[0]["sha256"])]:
        raise RuntimeError("the tests that ran are not the harness the test build made")
    cases = {case: "test store::tests::" + case + " ... ok" in outputs["rust-writer-tests"]
             for case in REQUIRED_RUST_CASES}
    binaries = {"test": {"path": harness[0]["executable"], "sha256": harness[0]["sha256"], "mode": "test-harness"}}
    folder = key["target"]["triple"] + "/" if key["target"]["explicit"] else ""
    for name, role, profile in (("rust-build", "service", "ci"), ("rust-release", "release", "release")):
        if name not in stages:
            continue
        built = [a for a in stages[name]["yuki_core"] if a["executable"]]
        where = folder + profile + "/yuki-core" + (".exe" if os.name == "nt" else "")
        if [(a["kind"], a["test"], a["executable"]) for a in built] != [(["bin"], False, where)]:
            raise RuntimeError(f"{name} made no {role} binary of its own at {where}")
        binaries[role] = {"path": where, "sha256": built[0]["sha256"], "mode": stages[name]["mode"]}
        if binaries[role]["sha256"] == binaries["test"]["sha256"]:
            raise RuntimeError(f"the {role} binary is the test executable")
    verify(target, binaries, "what cargo reported: bytes changed after their stage")
    for name, profile in (("rust-build", "ci"), ("rust-release", "release")):
        if name in stages:
            restamp(target, key, profile, {role: binaries[role]["sha256"] for _, role, at in ROLES
                                           if at == profile and role in binaries})
    if rebuilt:
        readied["rebuilt"] = rebuilt
    return binaries, cases, readied


def slot_lease(guard):
    """The build slot this process works in, to reclaim with: the lease it took, one it holds, or the
    one it inherited, whose token arrives in YUKI_V4_LEASE."""
    import budget
    if guard:
        return guard[0]
    token = os.environ.get("YUKI_V4_LEASE")
    held = next((lease for lease in reversed(budget.HELD) if token and lease.token == token), None)
    if held:
        return held
    if not token:
        raise RuntimeError("a footprint is measured only in the host's build slot")
    return budget.Inherited(budget.host(budget.load_roots()), budget.load_policy(), token)


def work(args, spec, out, manifest, command, prepared, guard=None):
    """The card itself: its consumer inputs, its Rust checks, prepared or run here, then its case in
    the worker. It runs inside the card's K16 stage, or the stage of the process it inherited the
    slot from, so a cold download is measured and refused over H like a build. A Rust card's case
    finds the binaries this run built or reused through rust-build.json, named in YUKI_RUST_BUILD."""
    import budget

    if spec.get("builds"):
        # The switch to this platform, by this card's stage or by an earlier holder of the slot, may have
        # emptied its cargo downloads: what the offline cache cannot give is fetched before anything
        # builds offline, inside the stage, so a cold download is measured like a build.
        budget.fetch_crates(ROOT, rust_environment())
    if spec.get("consumer_matrix"):
        from compat_matrix import prepare as consumer_inputs

        manifest["network"] = "fixed-public-inputs-then-python-loopback-only"
        manifest["consumer_inputs"] = {name: budget.portable(path) for name, path in consumer_inputs(ROOT).items()}
    if spec.get("rust") and prepared is not None:
        # The suite creates this in memory from a successful card in THIS job, which it reuses only
        # under this card's own build key and only while its binaries are still the ones it built.
        # A standalone card always runs the compiler, lint and writer checks.
        if spec.get("footprint"):
            raise RuntimeError("a footprint card measures its own cold and warm prepare; it never reuses "
                               "another card's build")
        anchor, receipt = prepared
        if receipt["source"] != manifest["source"] or receipt["lock_sha256"] != manifest["lock_sha256"]:
            raise RuntimeError("prepared Rust checks belong to a different checkout")
        environment = rust_environment()
        key = build_key(manifest["source"], environment, spec.get("features", []))
        manifest["build_key"] = key
        changed = sorted(name for name in key if receipt["build_key"].get(name) != key[name])
        if changed:
            raise RuntimeError("the prepared build's key differs in " + ", ".join(changed))
        target = target_root(target_dir(environment))  # reached without links, before any binary is read
        if target is None:
            raise RuntimeError("the prepared build's cargo target directory does not exist")
        verify(target, {role: entry for role, entry in receipt["binaries"].items()
                        if spec.get("release") or role != "release"}, "what its prepared build made")
        stages = [stage for stage in receipt["stages"] if spec.get("release") or stage["name"] != "rust-release"]
        if spec.get("release") and not any(stage["name"] == "rust-release" for stage in stages):
            raise RuntimeError("release build was not prepared")
        for name in [stage["name"] + ".txt" for stage in stages] + ["rust-build.json"]:
            data = (anchor / name).read_bytes()
            if digest(data) != receipt["artifacts"][name]:
                raise RuntimeError("prepared Rust evidence changed: " + name)
            (out / name).write_bytes(data)
        (out / "rust-test-executable.txt").write_text(str(target / receipt["binaries"]["test"]["path"]),
                                                      encoding="utf-8")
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
        manifest.update(build_key=key, build_key_sha256=key_digest(key), stages=[],
                        cargo_configs=[label for label, _, _, _ in cargo_configs(environment)])
        target = target_root(target_dir(environment), make=True)  # reached without links, before anything
        # A card that records its footprint prepares twice, in every run: cold, once every generation
        # has been emptied, then warm. It never reuses a build, so it never verifies unmeasured.
        footprint = None
        if spec.get("footprint"):
            keep = [inside(target, d) for p in schema()["profiles"] for d in generation_dirs(key, p)]
            footprint = Footprint(manifest["card"], target, environment, slot_lease(guard), keep)
        try:
            for label in ("cold", "warm") if footprint else (None,):
                cleared = manifest["generations"] = clear_generations(target, None if label == "cold" else key)
                if cleared["refused"]:
                    raise RuntimeError("the cargo target directory holds a build generation reached through a link, "
                                       "never listed, emptied or built through: " + ", ".join(cleared["refused"]))
                manifest["stages"] = []
                binaries, cases, readied = prepare(spec, out / label if label == "cold" else out, environment,
                                                   target, key, manifest["stages"], footprint, label)
                cleared["readied"] = readied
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
             "source": {k: manifest["source"].get(k) for k in ("commit", "tree_sha256", "dirty")},
             **{k: manifest[k] for k in ("build_key", "build_key_sha256", "cargo_configs", "stages", "binaries",
                                          "generations", "rust_cases")}}, indent=2) + "\n", encoding="utf-8")
    environment = clean_environment()
    if spec.get("rust"):
        environment["YUKI_RUST_BUILD"] = str(out / "rust-build.json")
    deadline = time.monotonic() + spec["timeout_seconds"]  # one timeout for a released fetch and the case together
    with contextlib.ExitStack() as fetched:
        if spec.get("plugin_api10_consumers"):
            import plugin_api10
            manifest["network"] = "fixed-public-inputs-then-python-loopback-only"
            plugin_api10.run(ROOT, out, environment, deadline)
        if spec.get("released_host"):
            # The released 1.4 Host and the released plugin zips no record ran here, fetched from their fixed
            # release URLs into a new folder of the controlled TMPDIR and verified against the signed SHA256SUMS
            # and GitHub's digests before the case's loopback guard, by a child process stopped at the deadline.
            # The folder goes with the run; a removal that fails is recorded here, and fails a run that had not
            # failed already.
            from released_host import fetched as fetching

            manifest["network"] = "fixed-public-inputs-then-python-loopback-only"
            named, inputs = fetched.enter_context(fetching(
                ROOT, deadline, lambda text: manifest.update(released_cleanup=budget.portable(text))))
            manifest["released_inputs"] = {
                "host": {key: inputs["host"][key] for key in ("sha256", "target", "emulation", "package")},
                "plugins": {tag: {"asset": entry["asset"], "sha256": entry["sha256"]}
                            for tag, entry in inputs["plugins"].items()}}
            environment["YUKI_RELEASED_HOST"] = str(named)
        if deadline <= time.monotonic():
            raise RuntimeError("the released fetch took the card's whole timeout")
        try:
            process = budget.execute(command, cwd=ROOT, env=environment,
                                     capture_output=True, timeout=deadline - time.monotonic())
            manifest["exit_code"] = process.returncode
            (out / "stdout.txt").write_bytes(process.stdout)
            (out / "stderr.txt").write_bytes(process.stderr)
        except subprocess.TimeoutExpired as error:
            (out / "stdout.txt").write_bytes(error.stdout or b"")
            (out / "stderr.txt").write_bytes(error.stderr or b"")
            raise RuntimeError("case timeout") from error


if __name__ == "__main__":
    sys.exit(main())
