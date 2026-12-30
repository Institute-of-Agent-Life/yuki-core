"""Extract raw reference nodeids or collect the pinned Yuki suites on ssh win.

w17_collection.py reference --audit AUDIT --inputs DIR --out REFERENCE
w17_collection.py win --audit AUDIT --inputs DIR --upstream YUKI --core CORE --ext EXT
    --reference REFERENCE/collection.json --out NEW_DIRECTORY

Reference mode reads DIR/fullcheck/. Win mode reads the pinned dev.txt,
connector-req.txt and semantic.tar.gz from DIR and uses YUKI's Git object database.
No invocation of this tool records candidate outcomes or permits real agent calls.
"""
import argparse
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shlex
import sys
import tarfile
import zipfile

TARGET = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
AUDIT = {
    "source-map.json": "4b7eb2887de5b4c129590cc0936ce7068e91b1e85ad58b8b3ef180fbc1ab113c",
    "upstream-sources.json": "4076e274b863b289f8166d15221d16ae25d3c80855552fdb165a11c32af8bd3c",
    "upstream-tests.json": "0ff547e31ac53d3fb16ece0e7ed97872c70bb595b3055be166eb9bf5cb0558ea",
    "collected-nodes.json": "796de5368100d9a6a71789bb3bf34219fdff90b6e05f6fd961578a0e73fa95a9",
}
DEPS = {
    "dev.txt": "cc94fd5216063b961b589de6cfe2cb41f6fe0ca37254cc50eeaaba11b0905033",
    "connector-req.txt": "3371515c42bda41479b550aa4f46776173038d65673735893c82b9fba568fb98",
    "semantic.tar.gz": "0e2cad3ad0f16e710e39f6fd2c9513c0a4c889ca54617ad6fdcb599f313a6ab4",
}
GROUPS = ("tests", "packages", "docs", "plugins", "examples")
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


def inputs(root):
    data = {}
    for name, digest in AUDIT.items():
        content = (root / name).read_bytes()
        require(sha(content) == digest, "audit mismatch " + name)
        data[name] = json.loads(content)
    rows = data["upstream-tests.json"]["rows"]
    mapping = {(r["file"], r["test"]): r["id"] for r in rows}
    ledger = data["source-map.json"]["items"]
    baseline = data["collected-nodes.json"]
    require(len(mapping) == len(rows) == 4787 and set(mapping.values()) == baseline["nodes"].keys(),
            "incomplete inventory")
    return mapping, ledger, baseline, data["upstream-sources.json"]


def group_node(mapping, row, seen):
    key = mapping[row["file"], row["test"]]
    node = row["node"]
    require(node not in seen and node.startswith(row["file"] + "::" + row["test"])
            and sha(node.encode()) == row["digest"], "invalid or duplicated raw node " + key)
    seen.add(node)
    return key


def verify(nodes, baseline, ledger):
    require(nodes.keys() == baseline["nodes"].keys(), "node definition coverage")
    unique = set()
    for key, names in nodes.items():
        expected = set(baseline["nodes"][key])
        require(len(names) >= (ledger[key]["minimum_variants"] or 1)
                and {sha(name.encode()) for name in names} == expected == set(ledger[key]["reference_nodes"]),
                "reference mismatch " + key)
        unique.update(names)
    require(len(unique) == sum(map(len, nodes.values())) == 8173, "reference count")


def reference(args):
    mapping, ledger, baseline, _ = inputs(args.audit)
    raw = args.inputs / "fullcheck"
    sources = {}
    nodes = {k: [] for k in sorted(mapping.values())}
    seen = set()
    markers = Counter()
    groups = Counter()
    for name in ("tests", "packages", "docs", "allnodes"):
        file = name + ".json"
        content = (raw / file).read_bytes()
        sources[file] = sha(content)
        for row in json.loads(content):
            group = row["file"].split("/")[0]
            # Initial mixed collection had Connector errors. Only the two isolated
            # plugin families use it. The rest use their own clean collection.
            if name == "allnodes" and group not in ("plugins", "examples"):
                continue
            require(name == "allnodes" or name == group, "misfiled reference")
            key = group_node(mapping, row, seen)
            nodes[key].append(row["node"])
            groups[group] += 1
            markers.update(row["markers"])
    verify(nodes, baseline, ledger)
    for file in ("ids.json", "tf.json", "collect.py", "suites.py", "collection.log",
                 "main.log", "pkgs.log", "doc.log", "nodes.py"):
        sources[file] = sha((raw / file).read_bytes())
    require(json.loads((raw / "ids.json").read_bytes()) ==
            {f"{k}-{i}": n for k, v in nodes.items() for i, n in enumerate(v, 1)}, "ids.json mismatch")
    args.out.mkdir(parents=True)
    save(args.out / "collection.json", dict(upstream=TARGET, collected_only=True, platform=baseline["platform"],
                                           nodes=nodes))
    save(args.out / "sources.json", dict(raw="fullcheck", sha256=sources, audit=AUDIT, groups=groups,
         selection={"tests": "tests.json", "packages": "packages.json", "docs": "docs.json",
                    "plugins": "allnodes.json", "examples": "allnodes.json"},
         excluded="Incomplete mixed collection outside examples/ and plugins/.", markers=markers,
         roles=Counter(row["role"] for row in json.loads((args.audit / "upstream-tests.json").read_bytes())["rows"]),
         native=baseline["native"],
         fixtures=baseline["fixture_nodes"], collection_sha256=sha((args.out / "collection.json").read_bytes())))
    print("Reference only:", len(nodes), len(seen), groups)


# Each group uses a fresh interpreter to avoid module collisions. Nothing executes
# under the pytest runtest hook, including skipped or opt-in cases.
HOOK = r"""
import hashlib, json, platform, sys
from pathlib import Path
root = Path.cwd()
out, group = sys.argv[1:]
tools = root.parent
sys.path[:0] = [str(root), str(root/'packages/yuki-agent-connector/src'), str(root/'packages/yuki-agent-connector/tests'), str(tools/'semantic'),
                str(tools/'libs'), str(tools/'connector')]
import pytest
class Collector:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        if not session.config.option.collectonly or session.config.rootpath != root:
            raise RuntimeError("collection mode or root changed")
        items = [dict(file=str(it.path.relative_to(root)), test=it.originalname, node=it.nodeid,
                      digest=hashlib.sha256(it.nodeid.encode()).hexdigest(),
                      markers=sorted({m.name for m in it.iter_markers()}), fixtures=sorted(it.fixturenames),
                      origin=it.location[:2]) for it in session.items]
        Path(out).write_text(json.dumps(dict(args=args, python=platform.python_version(),
            pytest=pytest.__version__, items=items), ensure_ascii=False), encoding='utf-8')
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session):
        return True
args = ['--collect-only', '-qq', '-p', 'no:cacheprovider', '-p', 'pytest_asyncio.plugin', '--rootdir=.']
if group in ('examples', 'plugins'):
    args.append('--import-mode=importlib')
args.extend(json.loads((tools/(group+'.files')).read_bytes()))
sys.exit(pytest.main(args, plugins=[Collector()]))
"""


def collect(root, lease):
    import budget
    mapping, ledger, baseline, _ = inputs(root / "audit")
    ref = json.loads((root / "reference.json").read_bytes())
    require(ref["upstream"] == TARGET and ref["collected_only"] is True, "wrong reference")
    verify(ref["nodes"], baseline, ledger)
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR")}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", LC_ALL="C.UTF-8")
    for name, target in (("dev.txt", "libs"), ("connector-req.txt", "connector")):
        require(lease.still_held(), "lost slot")
        cmd = [sys.executable, "-B", "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
               "install", "--index-url", "https://pypi.tuna.tsinghua.edu.cn/simple", "--timeout", "100", "--no-input", "--no-cache-dir", "--only-binary=:all:", "--no-compile",
               "--require-hashes", "--no-deps", "--target", target, "-r", name]
        result = budget.execute(cmd, cwd=root, env=env, capture_output=True, timeout=480)
        (OUT / (target + ".log")).write_bytes(result.stdout + result.stderr)
        require(result.returncode == 0, "wheel install failed " + target)
    with tarfile.open(root / "semantic.tar.gz") as archive:
        for item in archive:
            path = Path(item.name)
            if item.isfile() and path.parts[1:3] == ("src", "yuki_participation") and path.suffix == ".py":
                require(".." not in path.parts, "semantic path")
                dest = root / "semantic" / Path(*path.parts[2:])
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.extractfile(item).read())
    observed = {k: [] for k in ref["nodes"]}
    seen, failed = set(), []
    (OUT / "collector.py").write_text(HOOK)
    for group in GROUPS:
        require(lease.still_held(), "lost slot")
        files = sorted({p for p, _ in mapping if p.startswith(group + "/")})
        save(root / (group + ".files"), files)
        raw = OUT / (group + ".raw.json")
        cmd = [sys.executable, "-I", "-B", str(OUT / "collector.py"), str(raw), group]
        result = budget.execute(cmd, cwd=root / "upstream", env=env, capture_output=True, timeout=240)
        (OUT / (group + ".log")).write_bytes(result.stdout + result.stderr)
        save(OUT / (group + ".command.json"), dict(argv=cmd, cwd=str(root / "upstream"),
                                                  files=files, exit=result.returncode))
        if result.returncode or not raw.is_file():
            failed.append(group)
            continue
        for row in json.loads(raw.read_bytes())["items"]:
            require(row["file"] in files, "out of group item")
            observed[group_node(mapping, row, seen)].append(row["node"])
    save(OUT / "linux.json", dict(upstream=TARGET, collected_only=True, failed_groups=failed, nodes=observed))
    require(not failed, "failed collection: " + ", ".join(failed))
    extra, missing, union = {}, {}, {}
    for key, names in ref["nodes"].items():
        added = sorted(set(observed[key]) - set(names))
        absent = sorted(set(names) - set(observed[key]))
        if added:
            extra[key] = added
        if absent:
            missing[key] = absent
        union[key] = names + added
    require(len({n for v in union.values() for n in v}) == sum(map(len, union.values())), "cross-definition drift")
    save(OUT / "difference.json", dict(extra_on_linux=extra, absent_on_linux=missing))
    save(OUT / "collection.json", dict(upstream=TARGET, collected_only=True,
         platforms=[ref["platform"], "Linux amd64 / ssh win Docker"], nodes=union))
    print("Collection only:", len(observed), len(seen), "extras", sum(map(len, extra.values())),
          "missing on Linux", sum(map(len, missing.values())), flush=True)


def guest(digest):
    root = Path.cwd()
    require(__debug__ and root == Path("/tmp/yuki/work") and Path("/.dockerenv").is_file()
            and platform.machine() == "x86_64" and sys.version_info[:2] == (3, 12)
            and os.environ.get("YUKI_WIN_IMAGE"), "requires ssh win Docker amd64")
    source = json.loads((root / "source.json").read_bytes())
    for name, expected in source["files"].items():
        require(sha((root / name).read_bytes()) == expected, "transfer mismatch " + name)
    # The zip holds the Git blob for the sole symbolic link, not the followed file.
    link = root / "upstream/src/yuki/handbook/CHANGELOG.md"
    require(link.read_text() == "../../../CHANGELOG.md", "unexpected handbook link")
    link.unlink()
    link.symlink_to("../../../CHANGELOG.md")
    save(OUT / "source.json", dict(**source, transfer=digest, image=os.environ["YUKI_WIN_IMAGE"]))
    os.environ.update(YUKI_V4_HOST="win", YUKI_CORE_TOOLS_DIR=str(root / "core"), YUKI_SOURCE_SNAPSHOT_SHA256=digest)
    sys.path.insert(0, str(root / "core/ci/v4"))
    import budget
    policy = budget.load_policy()
    cfg = budget.host(budget.load_roots())
    require((policy["hard_limit_bytes"], policy["warning_bytes"]) == (3 * 1024**3, 5 * 1024**3 // 2),
            "unexpected slot limits")
    with budget.Lease(cfg["lock"], "win:w17-collection", policy, cfg) as lease:
        os.environ.update(budget.controlled_env(policy, cfg["controlled_root"], cfg["env_root"]))
        os.environ.update(budget.toolchain_env(cfg))
        result = budget.stage("win:w17-collection", lambda: collect(root, lease), lambda: budget.observe_host(cfg),
                              policy, lease=lease, save=lambda data: save(OUT / "k16-stage.json", data),
                              reclaim=lease.reclaim, switch=lease.reclaim_inactive,
                              cleanup=lambda: budget.empty(Path(os.environ["TMPDIR"])))
    print("collection stage", result["status"], result["problems"], flush=True)
    return int(result["status"] != "pass" or not (OUT / "collection.json").is_file())


def pack(core, args, stream):
    from w17_inputs import committed, git, CORE, LOCK

    _, ledger, baseline, source = inputs(args.audit)
    repo = args.upstream
    require(git(repo, "rev-parse", TARGET + "^{tree}").decode().strip() == source["git_tree"], "wrong tree")
    raw = args.reference.read_bytes()
    ref = json.loads(raw)
    require(ref["upstream"] == TARGET and ref["collected_only"] is True, "wrong reference")
    verify(ref["nodes"], baseline, ledger)
    files = {}
    with zipfile.ZipFile(stream, "w") as archive:
        def put(name, body, expected=None):
            path = Path(name)
            require(not path.is_absolute() and ".." not in path.parts and str(path) == name and name not in files,
                    "unexpected snapshot path")
            files[name] = sha(body)
            require(expected is None or files[name] == expected, "input changed " + name)
            archive.writestr(zipfile.ZipInfo(name), body, compress_type=zipfile.ZIP_DEFLATED)

        put("driver.py", Path(__file__).read_bytes())
        put("reference.json", raw)
        for name, expected in AUDIT.items():
            put("audit/" + name, (args.audit / name).read_bytes(), expected)
        for name, expected in DEPS.items():
            put(name, (args.inputs / name).read_bytes(), expected)
        for name, body in committed(repo, TARGET, source["files"]):
            put("upstream/" + name, body)
        lock = json.loads((args.ext / LOCK).read_bytes())
        require(lock["commit"] == CORE, "unexpected budget toolkit")
        for name, digest in lock["files"].items():
            put("core/" + name, git(core, "cat-file", "blob", CORE + ":" + name), digest)
        archive.writestr(zipfile.ZipInfo("source.json"),
                         json.dumps(dict(upstream=TARGET, git_tree=source["git_tree"], files=files)))


def win_driver(core):
    """Use the shared monitor and runner from the specified Core checkout."""
    root = core.resolve(strict=True)
    sys.path.insert(0, str(root / "ci"))
    try:
        import win_docker as win
    finally:
        sys.path.pop(0)
    require(win.ROOT.resolve() == root, "win_docker does not belong to --core")
    return win


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    raw = modes.add_parser("reference", allow_abbrev=False)
    remote = modes.add_parser("win", allow_abbrev=False)
    for mode in (raw, remote):
        for name in ("inputs", "audit", "out"):
            mode.add_argument("--" + name, type=Path, required=True)
    for name in ("core", "ext", "upstream", "reference"):
        remote.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must be new")
    if args.mode == "reference":
        return reference(args)
    win = win_driver(args.core)

    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        pack(win.ROOT, args, stream)
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        digest = sha(stream.getvalue())
        extract = ("import hashlib,io,sys,zipfile; data=sys.stdin.buffer.read(); "
                   "hashlib.sha256(data).hexdigest()==sys.argv[1] or sys.exit('transfer digest mismatch'); "
                   "zipfile.ZipFile(io.BytesIO(data)).extractall()")
        command = ("set -eu\nmkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out\ncd /tmp/yuki/work\n"
                   f"python3 -B -c {shlex.quote(extract)} {digest}\n"
                   f"exec python3 -B driver.py --guest {digest}")
        return win.run(image, args.out.resolve(), stream, history, command=command, stage_name="win-docker:w17-collection")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        sys.exit(guest(sys.argv[2]))
    sys.exit(main())
