"""Pack one Core revision and one extension revision for a W17 driver, and run its scenarios in the container.

Imported by the driver on both sides; it is not a command.
"""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import zipfile

from w17_inputs import CORE, LOCK, committed, git

OUT = Path("/tmp/yuki/out")
EXT_BASE = "eaea4486722cbbf0c8b41a1167a9b301c09268e0"
YUKI = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
HOST = ("Cargo.lock Cargo.toml build.rs rust-toolchain.toml build character config fixtures migrations native protocol "
        "sdk/rust sdk/python tests/peers/aux-model/peer.py tests/peers/control/configuration.py "
        "tests/harness/json_file.py src tests/fixtures/import/model-v4/settings-defaults.json").split()
EXTENSION = ("Cargo.toml Cargo.lock rust-toolchain.toml LICENSE catalog ci compat connector deploy examples handbook "
             "packages plugins releases templates tests/cases tests/peers tools vendor").split()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def record(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def tree(root, commit, paths):
    """What `commit` holds under `paths`, whatever the checkout looks like."""
    objects = {}
    for row in git(root, "ls-tree", "-rz", commit, "--", *paths).decode().split("\0"):
        if row:
            meta, name = row.split("\t", 1)
            mode, kind, oid = meta.split()
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise ValueError("unexpected build input: " + name)
            objects[name] = oid
    return committed(root, commit, objects)


def pack(core, ext, stream, preparation):
    from source import head

    extension = head(ext)
    if extension["dirty"]:
        raise ValueError("expected a clean EXT candidate")
    git(ext, "merge-base", "--is-ancestor", EXT_BASE, extension["commit"])
    revision = git(core, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    files, tools = {}, None
    with zipfile.ZipFile(stream, "w") as archive:
        def put(name, data, expected=None):
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or str(path) != name or name in files:
                raise ValueError("invalid transfer path: " + name)
            files[name] = sha(data)
            if expected is not None and files[name] != expected:
                raise ValueError("input digest mismatch: " + name)
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)

        for name in ("w17_pack.py", "w17_inputs.py"):
            put(name, Path(__file__).with_name(name).read_bytes())
        for name, data in tree(core, revision, HOST):
            put("host/" + name, data)
        for name, data in tree(ext, extension["commit"], EXTENSION):
            put("ext/" + name, data)
            if name == LOCK:
                tools = json.loads(data)
        if not tools or tools["commit"] != CORE:
            raise ValueError("unreviewed K16 tool revision")
        for name, digest in tools["files"].items():
            put("core/" + name, git(core, "cat-file", "blob", CORE + ":" + name), digest)
        source = dict(host_commit=revision, extension=extension, preparation=preparation, files=files,
                      tree_sha256=sha(json.dumps(files, sort_keys=True).encode()))
        archive.writestr(zipfile.ZipInfo("source.json"), json.dumps(source).encode(),
                         compress_type=zipfile.ZIP_DEFLATED)
    return source


def build_host(root, revision):
    cmd = ["cargo", "build", "--locked", "--profile", "ci", "--bin", "yuki-core"]
    binary = root / "yuki-core"
    target = Path(os.environ["CARGO_TARGET_DIR"])
    result = subprocess.run(cmd, cwd=root / "host", env=dict(os.environ, YUKI_SERVER_REVISION=revision),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    (OUT / "host-build.txt").write_bytes(result.stdout)
    if result.returncode:
        print(result.stdout[-2400:].decode(errors="replace"), flush=True)
        result.check_returncode()
    shutil.move(target / "ci/yuki-core", binary)
    digest = sha(binary.read_bytes())
    record(OUT / "host-build.json", dict(commit=revision, binary_sha256=digest, command=cmd,
                                         cargo_lock=sha((root / "host/Cargo.lock").read_bytes())))
    # Room for the extension's own build: this container's intermediates are not used again.
    import budget
    budget.empty(target)
    os.environ.update(YUKI_HOST_BINARY=str(binary), YUKI_HOST_SHA256=digest, YUKI_HOST_COMMIT=revision)


def guest(digest, scenarios):
    root = Path.cwd()
    if (not __debug__ or root != Path("/tmp/yuki/work") or not os.environ.get("YUKI_WIN_IMAGE")
            or platform.machine() != "x86_64" or not Path("/.dockerenv").is_file()):
        raise RuntimeError("requires win Linux amd64 Docker slot with assertions")
    source = json.loads((root / "source.json").read_bytes())
    for name, expected in source["files"].items():
        path = root / name
        if path.resolve() != path or not path.is_file() or sha(path.read_bytes()) != expected:
            raise ValueError("snapshot changed: " + name)
    record(OUT / "source-record.json", source)
    record(OUT / "transfer.json", dict(sha256=digest, image=os.environ["YUKI_WIN_IMAGE"]))
    os.environ.update(YUKI_V4_HOST="win", YUKI_CORE_TOOLS_DIR=str(root / "core"), YUKI_SOURCE_SNAPSHOT_SHA256=digest)
    sys.path.insert(0, str(root / "core/ci/v4"))
    import budget
    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots())
    with budget.Lease(cfg["lock"], "win:backend", policy, cfg) as lease:
        os.environ.update(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]))
        os.environ.update(budget.toolchain_env(cfg))
        os.environ.update(CARGO_PROFILE_TEST_DEBUG="0", CARGO_INCREMENTAL="0", PYTHONDONTWRITEBYTECODE="1",
                          CARGO_BUILD_JOBS=str(min(32, len(os.sched_getaffinity(0)))))
        result = budget.stage("win:backend", lambda: scenarios(root, source, lease), lambda: budget.observe_host(cfg),
                              policy, lease=lease, save=lambda value: record(OUT / "k16-stage.json", value),
                              reclaim=lease.reclaim, switch=lease.reclaim_inactive,
                              cleanup=lambda: budget.empty(Path(os.environ["TMPDIR"])))
    print("backend stage", result["status"], result["problems"], flush=True)
    return int(result["status"] != "pass")
