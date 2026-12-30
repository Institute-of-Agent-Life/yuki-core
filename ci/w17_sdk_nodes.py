"""Run API 10 SDK contracts, exports and unchanged pytest nodes in one win Docker slot.

python3 -B ci/w17_sdk_nodes.py --upstream /path/to/Yuki --core /path/to/yuki-core \\
    --ext /path/to/yuki-extensions --desk /path/to/Yuki-Desktop --out artifacts/ci/w17-sdk-01

The upstream commit is pinned. Each candidate is the named repository's HEAD.
Desktop is recorded for tuple identity only. See sdk-suite.json and the three group reports.

This isolates the compatibility unit file from monolith fixtures and preserves the
subscription package's own conftest. The pytest worker excludes upstream src and the
extension SDK. The export checks isolate the two SDKs in separate processes. Native-agent and external-provider tests are excluded.
"""
import argparse
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import platform
import runpy
import shlex
import subprocess
import sys
import tempfile
import zipfile

WORK = Path("/tmp/yuki/work")
BOOK = "docs/taskbook/main/audit"
UNIT = "tests/unit/test_plugin_api_compatibility.py"
PACKAGE = "ext/compat/plugin-api10"
ECHO = "examples/plugins/com.example.echo/"
MONITOR = "plugins/subscription-monitor/"
SUITES = (ECHO + "tests/test_echo_plugin.py", MONITOR + "tests/test_feeds.py",
          MONITOR + "tests/test_polling.py", UNIT)
TARGETS = {f"T{number:04}" for number in (*range(3, 7), *range(328, 343), 3548, 3549)}
TARGET = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
AUDIT = {
    "public-coverage.json": "23f60f2469192b6a6d20dfff6aedb31731ed543e3bcdcc10efeffe4348c192e8",
    "source-map.json": "4b7eb2887de5b4c129590cc0936ce7068e91b1e85ad58b8b3ef180fbc1ab113c",
    "upstream-sources.json": "4076e274b863b289f8166d15221d16ae25d3c80855552fdb165a11c32af8bd3c",
    "upstream-tests.json": "0ff547e31ac53d3fb16ece0e7ed97872c70bb595b3055be166eb9bf5cb0558ea",
    "collected-nodes.json": "796de5368100d9a6a71789bb3bf34219fdff90b6e05f6fd961578a0e73fa95a9",
}
OUT = Path("/tmp/yuki/out")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def require(ok, what):
    if not ok:
        raise ValueError(what)


def save(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
        stream.write("\n")


def catalog(root):
    docs = {}
    for name, expected in AUDIT.items():
        content = (root / BOOK / name).read_bytes()
        require(sha(content) == expected, "modified audit " + name)
        docs[name] = json.loads(content)
        require(docs[name]["commit"] == TARGET, "unexpected reference commit")
    tests = docs["upstream-tests.json"]["rows"]
    baseline = docs["collected-nodes.json"]
    ledger = docs["source-map.json"]["items"]
    rows = {r["id"]: r for r in tests if r["file"] in SUITES}
    require(len(tests) == 4787 and rows.keys() == TARGETS and not TARGETS.intersection(baseline["native"]),
            "SDK definition drift")
    for key, row in rows.items():
        nodes = baseline["nodes"][key]
        req = ledger[key]
        require(len(set(nodes)) == len(nodes) == row["collected_count"]
                and set(nodes) == set(req["reference_nodes"]) and req["owner"] == row["owner"]
                and req["expected"] == "passed" and not req.get("native_agent"), "bad node index " + key)
        row["nodes"] = nodes
    require(sum(len(r["nodes"]) for r in rows.values()) == 37, "unexpected node count")
    return rows, docs["upstream-sources.json"]["files"]


def materialize(root, tree):
    rows, upstream = catalog(root)
    check = root / "ci/plugin_api10.py"
    require(sha(check.read_bytes()) == "77a34a599bb06d8c727e5c445ae689788d317b867f072a67a64aa403dcf2442f",
            "SDK verifier differs from candidate")
    lock = runpy.run_path(str(check))["verify_sources"](root)
    require(lock["upstream"] == TARGET, "SDK revision mismatch")
    ext = root / PACKAGE
    raw = (ext / "source.lock.json").read_bytes()
    require(sha(raw) == "239f5b2dd1017f8ce6cb395938b86c5771f83b97d6f685f4a50902b602f544b3", "wrong bundle")
    release = json.loads(raw)
    reqs = ext / "requirements-linux-amd64.txt"
    require(release["revision"] == TARGET and sha(reqs.read_bytes()) == release["requirements"], "dependency lock")
    files = {}
    for name, oid in upstream.items():
        if name != UNIT and not name.startswith((ECHO, MONITOR)):
            continue
        src = (root / "upstream" if name == UNIT else ext) / name
        require(src.resolve() == src and src.is_file(), "missing or linked test input " + name)
        data = src.read_bytes()
        require(hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == oid, "wrong upstream blob " + name)
        if name != UNIT:
            require(sha(data) == release["files"][name], "wrong extension input " + name)
        dest = tree / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)
        files[name] = sha(data)
    require(all(name in files for name in SUITES), "missing SDK tests")
    return rows, reqs, files


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.bind", "subprocess.Popen", "os.system"):
        raise RuntimeError("external activity refused in SDK tests")


def probe(sdk, wheels, destination):
    tree = Path.cwd()
    require(tree.is_relative_to(WORK.parent) and sdk == WORK / "sdk/plugin-api-10"
            and os.environ.get("YUKI_WIN_IMAGE") and __debug__, "SDK worker outside win")
    sys.path[:0] = [str(sdk), str(wheels)]
    sys.addaudithook(offline)
    import pytest
    require(pytest.__version__ == "8.4.2", "wrong pytest version")
    rows, _ = catalog(WORK)
    lookup = {(v["file"], v["test"]): k for k, v in rows.items()}
    bindings = {}
    observed = {}
    paths = {str(sdk) + "/": "sdk/", str(tree) + "/": "candidate/"}
    current = None

    traced_reads = {str(tree / ECHO / "echo_plugin.py"), str(tree / ECHO / "plugin.toml")}

    def reads(event, args):
        if current is not None and event == "open" and args[0] in traced_reads:
            observed[current]["reads"].add(str(Path(args[0]).relative_to(tree)))

    def calls(frame, event, arg):
        if event == "call":
            filename = frame.f_code.co_filename
            for prefix, kind in paths.items():
                if filename.startswith(prefix):
                    relative = filename.removeprefix(prefix)
                    if relative not in SUITES:
                        observed[current]["calls"].add(kind + relative)
                    break

    def verify_bindings():
        for name, module in tuple(sys.modules.items()):
            if name in ("yuki", "yuki.plugin_host"):
                require(all(Path(path).resolve().is_relative_to(sdk) for path in module.__path__), name)
                continue
            if name.startswith("yuki.") or name == "yuki_plugin_sdk" or name.startswith("yuki_plugin_sdk."):
                base = sdk
            elif name == "subscription_monitor" or name.startswith("subscription_monitor."):
                base = tree / MONITOR
            else:
                continue
            path = Path(module.__file__).resolve()
            require(path.is_relative_to(base), "non-candidate import " + name)
            bindings[name] = dict(file=str(path.relative_to(base)), sha256=sha(path.read_bytes()))

    class Recorder:
        @pytest.hookimpl(trylast=True)
        def pytest_collection_finish(self, session):
            require(not session.config.option.collectonly and session.config.rootpath == tree, "wrong test mode")
            grouped = {key: set() for key in TARGETS}
            for item in session.items:
                file = str(item.path.resolve().relative_to(tree))
                key = lookup[file, item.originalname]
                row = rows[key]
                code = inspect.unwrap(item.obj).__code__
                require(Path(code.co_filename).resolve() == tree / file and code.co_name == row["test"]
                        and code.co_firstlineno == row["span"][0], "wrong callable " + key)
                digest = sha(item.nodeid.encode())
                require(item.nodeid not in observed and digest in row["nodes"], "unknown pytest node " + key)
                grouped[key].add(digest)
                observed[item.nodeid] = dict(id=key, node_sha256=digest, calls=set(), reads=set(), phases=[])
            require(len(observed) == 37 and all(grouped[k] == set(rows[k]["nodes"]) for k in TARGETS),
                    "incomplete reference collection")
            verify_bindings()

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_call(self, item):
            nonlocal current
            current = item.nodeid
            previous = sys.getprofile()
            try:
                sys.setprofile(calls)
                return (yield)
            finally:
                sys.setprofile(previous)
                current = None

        def pytest_runtest_logreport(self, report):
            observed[report.nodeid]["phases"].append(dict(phase=report.when, outcome=report.outcome,
                duration_seconds=report.duration, xfail=hasattr(report, "wasxfail")))

    sys.addaudithook(reads)
    args = ["--rootdir=.", "-q", "-p", "no:cacheprovider", "-p", "pytest_asyncio.plugin",
            "--import-mode=importlib", "-o", "asyncio_mode=auto", "--tb=short", *SUITES]
    code = pytest.main(args, plugins=[Recorder()])
    verify_bindings()
    require({"yuki_plugin_sdk", "yuki_plugin_sdk.api", "yuki.plugin_host.manifest",
             "yuki_plugin_sdk.testing.fake_services", "subscription_monitor.feeds",
             "subscription_monitor.polling"} <= bindings.keys(), "missing candidate bindings")
    for row in observed.values():
        for key in ("calls", "reads"):
            row[key] = sorted(row[key])
    save(destination, dict(pytest=pytest.__version__, python=platform.python_version(), exit_code=int(code),
                           args=args, bindings=bindings, observed=observed))
    return int(code)


def reached(key, proof):
    calls = set(proof["calls"])
    if key == "T0005":
        return ECHO + "echo_plugin.py" in proof["reads"]
    if key == "T0006":
        return ECHO + "plugin.toml" in proof["reads"]
    if key in {"T0003", "T0004"}:
        return ("candidate/" + ECHO + "echo_plugin.py" in calls
                and any(name.startswith("sdk/yuki_plugin_sdk/") for name in calls))
    if key in {"T3548", "T3549"}:
        return "sdk/yuki_plugin_sdk/api.py" in calls
    if key <= "T0338":
        return "candidate/" + MONITOR + "subscription_monitor/feeds.py" in calls
    return ("candidate/" + MONITOR + "subscription_monitor/polling.py" in calls
            and any(name.startswith("sdk/yuki_plugin_sdk/") for name in calls))


def run(root, out, lease=None):
    root, out = Path(root).resolve(), Path(out).resolve()
    require(__debug__ and root == WORK and out.is_relative_to(WORK.parent) and os.environ.get("YUKI_WIN_IMAGE")
            and Path("/.dockerenv").is_file() and sys.version_info[:2] == (3, 12)
            and platform.machine() == "x86_64", "requires win Docker")
    out.mkdir(exist_ok=True, parents=True)
    report = out / "sdk-nodes-results.json"
    require(not report.exists(), "new SDK evidence directory required")
    candidate = json.loads((root / "source.json").read_bytes())["candidate"]
    summary = dict(upstream=TARGET, candidate=candidate, core=candidate["CORE"], extension=candidate["EXT"],
                   runner_sha256=sha(Path(__file__).read_bytes()),
                   scope="isolated API 10, Echo and subscription package pytest files",
                   monolith_conftest=False, evidence={}, missing=sorted(TARGETS))

    def held():
        require(lease is None or lease.still_held(), "lost SDK lease")

    try:
        held()
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="nodes-") as directory:
            temp = Path(directory)
            tree, wheels = temp / "consumer", temp / "libs"
            rows, requirements, files = materialize(root, tree)
            summary["consumer_files"] = files
            for index in ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"):
                held()
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                     "--no-cache-dir", "install", "--target", wheels, "--no-deps", "--no-compile",
                     "--only-binary=:all:", "--require-hashes", "-r", requirements, "--index-url", index],
                    cwd=temp, capture_output=True, timeout=180)
                if not proc.returncode:
                    break
            if proc.returncode:
                (out / "sdk-nodes-install.txt").write_bytes(proc.stderr)
                raise RuntimeError("pytest dependency installation failed")
            held()
            proof = out / "sdk-nodes-pytest.json"
            result = subprocess.run([sys.executable, "-I", "-B", "-S", Path(__file__).resolve(), "--probe",
                                     root / "sdk/plugin-api-10", wheels, proof], cwd=tree, timeout=180,
                                    env=dict(PATH=os.defpath, HOME=str(temp), TMPDIR=str(temp), LANG="C.UTF-8",
                                             YUKI_WIN_IMAGE=os.environ["YUKI_WIN_IMAGE"], PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"),
                                    capture_output=True)
            held()
            (out / "sdk-nodes-pytest.txt").write_bytes(result.stdout + result.stderr)
            require(proof.is_file(), "missing pytest proof")
            verified = json.loads(proof.read_bytes())
            require(verified["exit_code"] == result.returncode and result.returncode in (0, 1), "pytest setup failed")
            require(all(sha((tree / name).read_bytes()) == digest for name, digest in files.items()),
                    "consumer source changed")
            runpy.run_path(str(root / "ci/plugin_api10.py"))["verify_sources"](root)
            observed = verified["observed"]
            ref = dict(file=proof.name, sha256=sha(proof.read_bytes()), status="passed")
            summary["nodes"] = {}
            for key, row in rows.items():
                nodes = {name: item for name, item in observed.items() if item["id"] == key}
                summary["nodes"][key] = sorted(nodes)
                require(len(nodes) == len(row["nodes"]) and {sha(node.encode()) for node in nodes} == set(row["nodes"]),
                        "pytest variant mismatch " + key)
                passed = [("setup", "passed", False), ("call", "passed", False), ("teardown", "passed", False)]
                if all([(p["phase"], p["outcome"], p["xfail"]) for p in item["phases"]] == passed
                       and reached(key, item) for item in nodes.values()):
                    summary["evidence"][key] = dict(**ref, owner=row["owner"], test=row["test"],
                        variants={name: ref for name in nodes}, test_source=row["file"])
            summary["missing"] = sorted(TARGETS - summary["evidence"].keys())
            summary["pytest_exit"] = result.returncode
            if result.returncode or summary["missing"]:
                raise RuntimeError("SDK regression or incomplete binding: " + ", ".join(summary["missing"]))
    except Exception as exc:
        summary["failure"] = str(exc)[:320]
        raise
    finally:
        save(report, summary)
    return summary


def run_suite(root, out, lease, candidate):
    """Keep one lease across the three checks. A failed group cannot produce a green suite."""
    import w17_sdk
    import w17_sdk_extra

    ledger = json.loads((root / BOOK / "source-map.json").read_bytes())["items"]
    api = {name for name in ledger if name.startswith("sdk/")}
    extras = {name for name in ledger if name.partition("/")[0] in w17_sdk_extra.COUNTS}
    require(len(api) == 271 and len(extras) == 103, "SDK inventory mismatch")
    checks = (
        ("sdk", w17_sdk.run, "sdk-results.json", api),
        ("extra", w17_sdk_extra.run, "sdk-extra-results.json", extras),
        ("nodes", run, "sdk-nodes-results.json", TARGETS),
    )
    groups = {}
    for name, check, filename, expected in checks:
        require(lease.still_held(), "lost SDK lease")
        path = out / filename
        try:
            result = check(root, out, lease)
            require(result == json.loads(path.read_bytes()) and result["upstream"] == TARGET,
                    "inconsistent " + filename)
            require(not result.get("errors") and not result.get("failure") and not result["missing"]
                    and result["evidence"].keys() == expected, "incomplete " + filename)
            groups[name] = dict(status="passed", count=len(expected))
        except Exception as error:
            groups[name] = dict(status="failed", reason=str(error)[:320])
        require(lease.still_held(), "lost SDK lease")
        if path.is_file():
            groups[name].update(file=filename, sha256=sha(path.read_bytes()))
    failed = [name for name, group in groups.items() if group["status"] != "passed"]
    save(out / "sdk-suite.json", dict(upstream=TARGET, candidate=candidate,
                                      scope="isolated Python SDK and plugin consumers",
                                      groups=groups, status="failed" if failed else "passed"))
    require(not failed, "SDK groups failed: " + ", ".join(failed))


def pack(args, stream):
    from w17_inputs import CORE as TOOLKIT, LOCK, committed, git

    files = {}
    candidate = {role: git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
                 for role, repo in (("CORE", args.core), ("EXT", args.ext), ("DESK", args.desk))}
    # Desktop identifies the candidate tuple. These Python tests never launch Electron.
    package = git(args.desk, "cat-file", "blob", candidate["DESK"] + ":package.json")
    require(json.loads(package)["name"] == "yuki-desktop", "unexpected Desktop repository")
    with zipfile.ZipFile(stream, "w") as archive:
        def put(name, body, expected=None):
            path = Path(name)
            require(not path.is_absolute() and ".." not in path.parts and str(path) == name and name not in files,
                    "unexpected snapshot path")
            files[name] = sha(body)
            require(expected is None or files[name] == expected, "input changed " + name)
            archive.writestr(zipfile.ZipInfo(name), body, compress_type=zipfile.ZIP_DEFLATED)

        def collect(repo, revision, prefix, paths):
            objects = {}
            for row in git(repo, "ls-tree", "-rz", revision, "--", *paths).decode().split("\0"):
                if row:
                    meta, name = row.split("\t", 1)
                    mode, kind, oid = meta.split()
                    require(kind == "blob" and mode in ("100644", "100755"), "unexpected file " + name)
                    objects[name] = oid
            require(objects, "empty source " + revision)
            for name, body in committed(repo, revision, objects):
                put(prefix + name, body)

        put("driver.py", Path(__file__).read_bytes())
        for module in ("w17_sdk.py", "w17_sdk_extra.py"):
            put(module, Path(__file__).with_name(module).read_bytes())
        for name, digest in AUDIT.items():
            path = BOOK + "/" + name
            put(path, git(args.core, "cat-file", "blob", candidate["CORE"] + ":" + path), digest)
        collect(args.core, candidate["CORE"], "",
                ["ci/plugin_api10.py", "sdk/plugin-api-10", "tests/fixtures/CORE-074/plugin-api-10"])
        collect(args.ext, candidate["EXT"], "ext/", ["compat/plugin-api10"])
        put("upstream/" + UNIT, git(args.upstream, "cat-file", "blob", TARGET + ":" + UNIT))
        tools = git(args.ext, "cat-file", "blob", candidate["EXT"] + ":" + LOCK)
        require(sha(tools) == "ff5fc78b1726459d97b58531724ddeb4e252c00a141292de1e5c63d612aa1c86",
                "unreviewed budget tools")
        lock = json.loads(tools)
        require(lock["commit"] == TOOLKIT, "budget lock mismatch")
        for name, digest in lock["files"].items():
            put("core/" + name, git(args.core, "cat-file", "blob", TOOLKIT + ":" + name), digest)
        archive.writestr(zipfile.ZipInfo("source.json"), json.dumps(
            dict(upstream=TARGET, candidate=candidate, core=candidate["CORE"], extension=candidate["EXT"],
                 desktop_package_sha256=sha(package), files=files)))


def guest(digest):
    root = Path.cwd()
    require(__debug__ and root == Path("/tmp/yuki/work") and Path("/.dockerenv").is_file()
            and platform.machine() == "x86_64" and sys.version_info[:2] == (3, 12)
            and os.environ.get("YUKI_WIN_IMAGE"), "requires ssh win Docker amd64")
    source = json.loads((root / "source.json").read_bytes())
    require(source["upstream"] == TARGET and source["candidate"].keys() == {"CORE", "EXT", "DESK"},
            "unexpected SDK candidate tuple")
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
    with budget.Lease(cfg["lock"], "win:w17-sdk", policy, cfg) as lease:
        os.environ.update(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]))
        os.environ.update(budget.toolchain_env(cfg))
        result = budget.stage("win:w17-sdk", lambda: run_suite(root, OUT, lease, source["candidate"]),
                              lambda: budget.observe_host(cfg),
                              policy, lease=lease, save=lambda data: save(OUT / "k16-stage.json", data),
                              reclaim=lease.reclaim, switch=lease.reclaim_inactive,
                              cleanup=lambda: budget.empty(Path(os.environ["TMPDIR"])))
    print("SDK suite stage", result["status"], result["problems"], flush=True)
    return int(result["status"] != "pass" or not (OUT / "sdk-suite.json").is_file())


def main():
    import win_docker as win
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    for role in ("upstream", "ext", "core", "desk"):
        parser.add_argument("--" + role, type=Path, required=True, metavar="REPO")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be new")
    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        pack(args, stream)
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        digest = sha(stream.getvalue())
        extract = ("import hashlib,io,sys,zipfile; data=sys.stdin.buffer.read(); "
                   "hashlib.sha256(data).hexdigest()==sys.argv[1] or sys.exit('transfer digest mismatch'); "
                   "zipfile.ZipFile(io.BytesIO(data)).extractall()")
        command = ("set -eu\nmkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out\ncd /tmp/yuki/work\n"
                   f"python3 -B -c {shlex.quote(extract)} {digest}\n"
                   f"exec python3 -B driver.py --guest {digest}")
        return win.run(image, args.out.resolve(), stream, history, command=command, stage_name="win-docker:w17-sdk")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        sys.exit(guest(sys.argv[2]))
    if sys.argv[1:2] == ["--probe"]:
        sys.exit(probe(*map(Path, sys.argv[2:])))
    sys.exit(main())
