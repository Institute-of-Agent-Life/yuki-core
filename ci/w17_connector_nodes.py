"""W17 isolated Connector nodes. No real agents, external peers or native screen.

w17_connector_nodes.py --core CORE --ext EXT --desk DESK --upstream YUKI
    --audit AUDIT --collection WIN_COLLECTION --out NEW_DIRECTORY

Uses the win Docker collection and both immutable Git trees, never a copy of the
upstream implementation. The proof index is intentionally partial.
"""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import zipfile

from w17_collection import AUDIT, OUT, TARGET, group_node, inputs, require, save, sha, win_driver

PACKAGE = "packages/yuki-agent-connector/"
TESTS = PACKAGE + "tests/"
RAW = "f1336b00f5b035ddd32275f17bdba67f663cffb49bd2aa1b474e7255f60d3176"
UNION = "4d61e335bed5f75222b9ac37e230c9504622d9a9b4784024d914d91aab672b4a"
TOOLS = {"pytest", "pytest_asyncio", "pygments", "pluggy", "packaging", "iniconfig"}


def plan(audit, raw, union):
    mapping, ledger, baseline, _ = inputs(audit)
    require(sha(raw) == RAW and sha(union) == UNION, "unreviewed win collection")
    nodes = json.loads(union)["nodes"]
    matrix = {}
    seen = set()
    for row in json.loads(raw)["items"]:
        key = group_node(mapping, row, seen)
        require(row["file"].startswith(TESTS) and ledger[key]["expected"] == "passed", "not regression")
        reason = None
        if key in baseline["native"]:
            reason = "native agent: " + baseline["native"][key]
        elif key in ("T0107", "T0183"):
            reason = "Windows only"
        elif key == "T0060":
            reason = "native Chrome"
        elif row["file"].endswith(("/test_screen_native.py", "/test_window_native.py")):
            reason = "native screen or window"
        require(reason or "real_agent" not in row["markers"], "unclassified live agent")
        matrix[row["node"]] = dict(id=key, file=row["file"], test=row["test"], owner=ledger[key]["owner"],
                                  pending=reason)
    ids = {key for (name, _), key in mapping.items() if name.startswith(TESTS)}
    require(len(ids) == 323 and len(matrix) == 624, "unexpected Connector inventory")
    for key in ids:
        names = {name for name, row in matrix.items() if row["id"] == key}
        require(names == set(nodes[key]) and {sha(n.encode()) for n in names} == set(ledger[key]["reference_nodes"]),
                "wrong win or reference node " + key)
    require(sum(not row["pending"] for row in matrix.values()) == 604, "review changed exclusions")
    return matrix


def wheel_plan(directory, locks):
    """Use logs for Linux filename selection only. URLs, sizes and hashes come from committed locks."""
    wheels = {}
    for log, lock in locks.items():
        paths = re.findall(r"Downloading https://pypi\.tuna\.tsinghua\.edu\.cn/(packages/[^ ]+\.whl)",
                           (directory / log).read_text())
        matches = re.findall(r'url = "https://files\.pythonhosted\.org/(packages/[^"]+\.whl)", '
                             r'hash = "sha256:([0-9a-f]{64})", size = (\d+)', lock.decode())
        valid = {path: (digest, int(size)) for path, digest, size in matches}
        for path in paths:
            name = Path(path).name
            if log == "libs.log" and name.split("-")[0] not in TOOLS:
                continue
            require(path in valid and name not in wheels, "wrong wheel " + name)
            digest, size = valid[path]
            wheels[name] = dict(path=path, sha256=digest, size=size)
    require(len(wheels) == 44 and sum(v["size"] for v in wheels.values()) < 170_000_000, "dependency set")
    return wheels


def wheel(spec):
    for host in ("pypi.tuna.tsinghua.edu.cn", "files.pythonhosted.org"):
        result = subprocess.run(["curl", "-q", "-fsS", "--proto", "=https", "--connect-timeout", "10",
                                 "--max-time", "240", "--max-filesize", str(spec["size"]), "--retry", "1",
                                 "https://" + host + "/" + spec["path"]], stdout=subprocess.PIPE)
        if (result.returncode == 0 and len(result.stdout) == spec["size"]
                and sha(result.stdout) == spec["sha256"]):
            return result.stdout
    raise RuntimeError("no verified Linux wheel " + Path(spec["path"]).name)


def pack(args, stream):
    from w17_inputs import committed, git, CORE, LOCK

    candidate = {k: git(path, "rev-parse", "HEAD^{commit}").decode().strip()
                 for k, path in (("CORE", args.core), ("EXT", args.ext), ("DESK", args.desk))}
    require(not git(args.ext, "status", "--porcelain", "--", PACKAGE), "dirty candidate Connector")
    raw = (args.collection / "packages.raw.json").read_bytes()
    union = (args.collection / "collection.json").read_bytes()
    matrix = plan(args.audit, raw, union)
    _, _, _, reference = inputs(args.audit)
    require(git(args.upstream, "rev-parse", TARGET + "^{tree}").decode().strip() == reference["git_tree"],
            "wrong upstream tree")
    ext = candidate["EXT"]
    pin = json.loads(git(args.ext, "show", ext + ":" + PACKAGE + "source.lock.json"))
    require(pin["commit"] == TARGET, "wrong source lock")
    trees = {name: git(repo, "rev-parse", rev + ":" + PACKAGE + kind).decode().strip()
             for name, repo, rev, kind in (("implementation", args.ext, ext, "src"),
                                            ("tests", args.upstream, TARGET, "tests"))}
    wheels = wheel_plan(args.collection, {
        "connector.log": git(args.ext, "show", ext + ":" + PACKAGE + "uv.lock"),
        "libs.log": git(args.upstream, "show", TARGET + ":uv.lock")})
    files = {}
    with zipfile.ZipFile(stream, "w") as archive:
        def put(name, body, expected=None):
            path = Path(name)
            require(not path.is_absolute() and ".." not in path.parts and name == str(path) and name not in files,
                    "invalid snapshot path")
            files[name] = sha(body)
            require(not expected or files[name] == expected, "wrong input " + name)
            archive.writestr(zipfile.ZipInfo(name), body,
                             compress_type=zipfile.ZIP_STORED if name.endswith(".whl") else zipfile.ZIP_DEFLATED)

        put("driver.py", Path(__file__).read_bytes())
        put("w17_collection.py", Path(__file__).with_name("w17_collection.py").read_bytes())
        for name, digest in AUDIT.items():
            put("audit/" + name, (args.audit / name).read_bytes(), digest)
        put("packages.raw.json", raw)
        put("collection.json", union)
        testfiles = {name: oid for name, oid in reference["files"].items()
                     if name.startswith(TESTS) or name == "pyproject.toml"}
        require({r["file"] for r in matrix.values()} <= testfiles.keys(), "test source missing")
        for name, body in committed(args.upstream, TARGET, testfiles):
            put("suite/" + name, body)
        package = {}
        for entry in git(args.ext, "ls-tree", "-rz", ext, "--", PACKAGE + "src").decode().split("\0"):
            if entry:
                meta, name = entry.split("\t", 1)
                package[name] = meta.split()[-1]
        require(set(package) == {PACKAGE + k for k in pin["files"] if k.startswith("src/")}, "candidate drift")
        for name, body in committed(args.ext, ext, package):
            put("suite/" + name, body, pin["files"][name[len(PACKAGE):]])
        for name in ("uv.lock", "pyproject.toml"):
            put("suite/" + PACKAGE + name, git(args.ext, "show", ext + ":" + PACKAGE + name), pin["files"][name])
        lock = json.loads((args.ext / LOCK).read_bytes())
        require(lock["commit"] == CORE, "wrong K16 toolkit")
        for name, digest in lock["files"].items():
            put("core/" + name, git(args.core, "cat-file", "blob", CORE + ":" + name), digest)
        with ThreadPoolExecutor(8) as pool:
            for name, content in zip(wheels, pool.map(wheel, wheels.values())):
                put("wheels/" + name, content, wheels[name]["sha256"])
        source = dict(candidate=candidate, upstream=TARGET, trees=trees, files=files, workers=args.workers,
                      collection_sha256=UNION, wheels=wheels, network="none")
        archive.writestr("source.json", json.dumps(source).encode(), compress_type=zipfile.ZIP_DEFLATED)


def worker(directory):
    """Run unmodified pytest items. Record phase and location, never fixture output."""
    import pytest
    import yuki_agent_connector
    root = Path.cwd()
    package = root / PACKAGE / "src/yuki_agent_connector"
    require(Path(yuki_agent_connector.__file__).resolve() == package / "__init__.py", "wrong Connector import")
    matrix = json.loads((directory / "selection.json").read_bytes())
    expected = {node: info for node, info in matrix.items() if not info["pending"]}
    reports = defaultdict(dict)
    selected = set()

    class Evidence:
        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config, items):
            found, keep, exclude = set(), [], []
            for item in items:
                key = item.nodeid
                row = matrix[key]
                require(key not in found and item.originalname == row["test"]
                        and item.path.resolve() == root / row["file"], "unexpected pytest item")
                found.add(key)
                if key in expected:
                    keep.append(item)
                    selected.add(key)
                else:
                    exclude.append(item)
            require(found == matrix.keys(), "candidate collection changed")
            config.hook.pytest_deselected(items=exclude)
            items[:] = keep

        def pytest_runtest_logreport(self, report):
            require(report.nodeid in expected, "unexpected execution")
            phases = reports[report.nodeid]
            require(report.when not in phases, "duplicate pytest phase")
            result = phases[report.when] = dict(outcome=report.outcome, duration=report.duration)
            if hasattr(report, "wasxfail"):
                result["outcome"] = "xfail-or-xpass"
            if report.failed:
                crash = getattr(report.longrepr, "reprcrash", None)
                if crash:
                    result.update(file=Path(crash.path).name, line=crash.lineno,
                                  error=crash.message.split(":")[0].splitlines()[0][:50]
                                  if re.match(r"^\w+Error:", crash.message) else "failure")

    argv = ["-qq", "--tb=no", "--disable-warnings", "--rootdir=.", "-p", "no:cacheprovider",
            "-p", "pytest_asyncio.plugin", *sorted({row["file"] for row in matrix.values()})]
    code = pytest.main(argv, plugins=[Evidence()])
    modules = {}
    for name, mod in list(sys.modules.items()):
        if name == "yuki_agent_connector" or name.startswith("yuki_agent_connector."):
            file = Path(mod.__file__).resolve()
            require(file.is_relative_to(package), "unexpected Connector module")
            modules[str(file.relative_to(root))] = sha(file.read_bytes())
    save(directory / "report.json", dict(args=argv, python=platform.python_version(), pytest=pytest.__version__,
         selected=sorted(selected), modules=modules, reports=reports, exit=int(code)))
    return int(code)


def exercise(root, source, lease):
    import budget

    matrix = plan(root / "audit", (root / "packages.raw.json").read_bytes(), (root / "collection.json").read_bytes())
    env = dict(PATH="/usr/local/bin:/usr/bin:/bin", HOME=os.environ["HOME"], TMPDIR=os.environ["TMPDIR"],
               LC_ALL="C.UTF-8", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", CI="1")
    require(lease.still_held(), "lost slot")
    wheels = sorted(str(p) for p in (root / "wheels").glob("*.whl"))
    installed = budget.execute([sys.executable, "-B", "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                    "install", "--no-index", "--no-deps", "--only-binary=:all:", "--no-compile", "--target",
                    str(root / "libs"), *wheels], cwd=root, env=env, capture_output=True, timeout=180)
    (OUT / "install.log").write_bytes(installed.stdout + installed.stderr)
    require(installed.returncode == 0, "wheel installation failed")
    # Keep the real agent bundled in the wheel outside the executable test environment.
    bundled = root / "libs/claude_agent_sdk/_bundled"
    if bundled.exists():
        for path in bundled.rglob("*"):
            if path.is_file():
                path.chmod(0o400)
    count = source["workers"]
    files = sorted({row["file"] for row in matrix.values()})

    def shard(index):
        require(lease.still_held(), "lost slot")
        folder = OUT / f"shard-{index}"
        folder.mkdir()
        cwd = root / f"s{index}"
        shutil.copytree(root / "suite", cwd)
        home, tmp = cwd / "home", cwd / "tmp"
        home.mkdir()
        tmp.mkdir()
        chosen = {n: row for n, row in matrix.items() if row["file"] in files[index::count]}
        save(folder / "selection.json", chosen)
        paths = [cwd / PACKAGE / "src", cwd / TESTS, root / "libs"]
        proc = budget.execute([sys.executable, "-B", str(root / "driver.py"), "--worker", str(folder)],
            env=dict(env, PYTHONPATH=os.pathsep.join(map(str, paths)), HOME=str(home), TMPDIR=str(tmp)),
            cwd=cwd, capture_output=True, timeout=600)
        # No captured test data leaves the guest. Keep only exception classes and source locations.
        diagnostics = re.findall(rb'(?m)^(?:E\s+)?([a-zA-Z_][\w.]*?(?:Error|Exception)):', proc.stdout + proc.stderr)
        save(folder / "process.json", dict(exit=proc.returncode, errors=[e.decode() for e in diagnostics[:15]]))
        for name, digest in source["files"].items():
            if name.startswith("suite/"):
                require(sha((cwd / name[6:]).read_bytes()) == digest, "test or implementation changed " + name)
        require(lease.still_held(), "lost slot")
        return folder, proc.returncode, chosen

    with ThreadPoolExecutor(count) as pool:
        shards = list(pool.map(shard, range(count)))
    proof, failures, pending = {}, {}, {}
    for folder, code, chosen in shards:
        file = folder / "report.json"
        for node, row in chosen.items():
            if row["pending"]:
                pending[node] = row
        if not file.is_file():
            failures[folder.name] = "no pytest report"
            continue
        raw = file.read_bytes()
        report = json.loads(raw)
        expected = {k for k, v in chosen.items() if not v["pending"]}
        require(report["modules"] and all(source["files"]["suite/" + path] == digest
                for path, digest in report["modules"].items()), "unverified Connector source")
        require(report["exit"] == code and set(report["selected"]) == expected, "selection drift")
        if code:
            failures[folder.name] = "pytest exit " + str(code)
        for node in expected:
            phases = report["reports"].get(node, {})
            if (set(phases) != {"setup", "call", "teardown"}
                    or any(value["outcome"] != "passed" for value in phases.values())):
                failures[node] = phases
                continue
            proof[node] = dict(file=str(file.relative_to(OUT)), sha256=sha(raw), status="passed")
    results = {}
    for key in {v["id"] for v in matrix.values()}:
        nodes = [n for n, row in matrix.items() if row["id"] == key]
        if all(n in proof for n in nodes):
            first = proof[nodes[0]]
            results[key] = dict(**first, owner=matrix[nodes[0]]["owner"], candidate=source["candidate"],
                upstream=TARGET, variants={name: proof[name] for name in nodes})
    save(OUT / "connector-nodes.json", dict(upstream=TARGET, candidate=source["candidate"], scope="offline subset",
         complete=False, results=results, pending=pending, failures=failures,
         passed_nodes=len(proof), collection_sha256=UNION, source_sha256=sha((OUT / "source.json").read_bytes())))
    print("Offline Connector:", len(proof), "passed,", len(pending), "excluded,", len(failures), "failures", flush=True)
    require(not failures and len(proof) == 604 and len(results) == 303, "incomplete offline Connector execution")


def guest(digest):
    root = Path.cwd()
    require(__debug__ and root == Path("/tmp/yuki/work") and Path("/.dockerenv").is_file()
            and platform.machine() == "x86_64" and sys.version_info[:2] == (3, 12)
            and os.environ.get("YUKI_WIN_IMAGE"), "requires ssh win Docker amd64")
    require({p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}, "network is not isolated")
    source = json.loads((root / "source.json").read_bytes())
    for name, expected in source["files"].items():
        require(sha((root / name).read_bytes()) == expected, "transfer mismatch " + name)
    save(OUT / "source.json", dict(**source, transfer=digest, image=os.environ["YUKI_WIN_IMAGE"]))
    os.environ.update(YUKI_V4_HOST="win", YUKI_CORE_TOOLS_DIR=str(root / "core"), YUKI_SOURCE_SNAPSHOT_SHA256=digest)
    sys.path.insert(0, str(root / "core/ci/v4"))
    import budget
    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots())
    require((policy["hard_limit_bytes"], policy["warning_bytes"]) == (3 * 1024**3, 5 * 1024**3 // 2),
            "unexpected slot limits")
    with budget.Lease(cfg["lock"], "win:w17-connector", policy, cfg) as lease:
        os.environ.update(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]))
        os.environ.update(budget.toolchain_env(cfg))
        result = budget.stage("win:w17-connector", lambda: exercise(root, source, lease),
                              lambda: budget.observe_host(cfg), policy, lease=lease,
                              save=lambda value: save(OUT / "k16-stage.json", value),
                              reclaim=lease.reclaim, switch=lease.reclaim_inactive,
                              cleanup=lambda: budget.empty(Path(os.environ["TMPDIR"])))
    print("Connector stage", result["status"], result["problems"], flush=True)
    return int(result["status"] != "pass" or not (OUT / "connector-nodes.json").is_file())


def offline_run(win, *args, **kwargs):
    """Keep the shared supervisor and narrow the test container to loopback only."""
    remote = win.remote

    def isolated(action, *options, **extra):
        if action == "run":
            require("--name" in options and "yuki-core-win-ci" in options, "unexpected container")
            options = ("--network=none", *options)
        return remote(action, *options, **extra)

    win.remote = isolated
    try:
        return win.run(*args, **kwargs)
    finally:
        win.remote = remote


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("core", "ext", "desk", "upstream", "collection", "audit", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=6)
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be new")
    win = win_driver(args.core)
    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        pack(args, stream)
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        digest = sha(stream.getvalue())
        extract = ("import hashlib,io,sys,zipfile; data=sys.stdin.buffer.read(); "
                   "hashlib.sha256(data).hexdigest()==sys.argv[1] or sys.exit('transfer digest mismatch'); "
                   "zipfile.ZipFile(io.BytesIO(data)).extractall()")
        command = ("set -eu\nmkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out\ncd /tmp/yuki/work\n"
                   f"python3 -B -c {shlex.quote(extract)} {digest}\nexec python3 -B driver.py --guest {digest}")
        return offline_run(win, image, args.out.resolve(), stream, history, command=command,
                           stage_name="win-docker:w17-connector")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        sys.exit(guest(sys.argv[2]))
    if sys.argv[1:2] == ["--worker"]:
        sys.exit(worker(Path(sys.argv[2])))
    sys.exit(main())
