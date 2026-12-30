"""Run the candidate CORE-062 oracle and record individual SQLite transitions.

python3 -B ci/w17_migrations.py --source /path/to/Yuki --core ../core-main-pr186 \
    --ext /path/to/yuki-extensions --desk /path/to/Yuki-Desktop --out artifacts/ci/w17-migrations-01

The fragment covers migration/* only. E12/E69 and Rust cutover need separate receipts.
"""
import argparse
from contextlib import ExitStack, closing
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

UPSTREAM = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
OUT = Path("/tmp/yuki/out")
SELF = "w17_migrations.py"


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout


def prepare(args):
    from win_migrations import snapshot

    candidate = {}
    for role, root, repo in (("CORE", args.core, "yuki-core"), ("EXT", args.ext, "yuki-extensions"),
                             ("DESK", args.desk, "Yuki-Desktop")):
        remote = git(root, "remote", "get-url", "origin").decode().strip().rstrip("/")
        require(remote.split("/")[-1].removesuffix(".git").lower() == repo.lower(), "wrong repo: " + role)
        head = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        require(re.fullmatch("[a-f0-9]{40}", head), "bad commit: " + role)
        candidate[role] = head
    files = snapshot(args.source)
    del files["inputs.json"]
    # The driver lives in the integration tree. Refuse divergent candidate code or audit inputs.
    for path in ("ci/v4/oracle_0187.py", "ci/v4/run_migrations.py", "tests/harness/migration_replay.py",
                 "ci/win_migrations.py"):
        data = git(args.core, "show", candidate["CORE"] + ":" + path)
        require(data == Path(__file__).resolve().parents[1].joinpath(path).read_bytes(), "changed " + path)
        if path != "ci/win_migrations.py":
            require(files[Path(path).name] == data, "snapshot mismatch " + path)
    for path, data in files.items():
        if path.startswith("audit/"):
            require(data == git(args.core, "show", candidate["CORE"] + ":docs/taskbook/main/" + path),
                    "candidate audit mismatch " + path)
    files["candidate.json"] = encode(candidate)
    files[SELF] = Path(__file__).read_bytes()
    files["inputs.json"] = encode({name: digest(data) for name, data in files.items()})
    return candidate, files


def launch(args):
    import win_docker as win

    out = args.out.resolve()
    with win.Journal(win.HISTORY) as history, io.BytesIO() as packed:
        candidate, files = prepare(args)
        with tarfile.open(mode="w:gz", fileobj=packed) as archive:
            for name, data in files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        manifest = digest(files["inputs.json"])
        command = f"""set -eu
mkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out
cd /tmp/yuki/work
tar -xzf -
python3 -B {SELF} {manifest}
"""
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        code = win.run(image, out, packed, history, command=command, stage_name="W17:CORE-062")
        if code:
            return code
        fragment = json.loads((out / "migration-results.json").read_bytes())
        require(fragment["candidate"] == candidate and fragment["upstream"] == UPSTREAM
                and fragment["source_snapshot"] == manifest and fragment["image"] == image["image_id"]
                and (out / "inputs.json").read_bytes() == files["inputs.json"], "candidate or runner changed")
        chain = json.loads(files["audit/alembic-chain.json"])
        require(set(fragment["results"]) == {"migration/" + v for v in chain}, "incomplete receipts")
        require(fragment["replay"] == digest((out / "migration-replay.json").read_bytes()), "replay changed")
        for version in chain:
            row = fragment["results"]["migration/" + version]
            path = f"migration/{version}.json"
            require(row["candidate"] == candidate and row["status"] == "passed" and row["file"] == path
                    and row["sha256"] == digest((out / path).read_bytes()), "wrong receipt " + version)
        return 0


def summary(state):
    return {name: {"entries": len(items), "sha256": digest(encode(items))}
            for name, items in state.items()}


def compare_state(oracle, actual, expected, version):
    oracle.compare_schema(actual["schema"], [tuple(entry) for entry in expected["schema"]])
    for key in ("indexes", "data"):
        if encode(actual[key]) != encode(expected[key]):
            changed = ""
            if key == "data":
                changed = ", ".join(sorted(k for k in actual[key].keys() | expected[key].keys()
                                           if actual[key].get(k) != expected[key].get(k)))
            raise ValueError(f"{version} {key} differ after resume {changed}")


def verify_seed(db, version):
    # All fixtures are generated in this disposable slot by the candidate seed function.
    required = {"0182": ["memory_distill_pending"], "0183": ["client_device_grants"],
                "0184": ["skills", "skill_versions", "skill_installs", "skill_directories"],
                "0187": ["client_update_offers", "client_update_operations", "client_update_selections"]}
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        empty = [table for rev, tables in required.items() if rev <= version for table in tables]
        for table in empty:
            require(conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,), "backfill " + table)
        columns = ["profile_id"]
        if version >= "0184":
            columns.extend(["route_head_id", "reported_cost"])
        if version >= "0185":
            columns.extend(["plan_account", "plan_credits"])
        rows = conn.execute(f"SELECT {','.join(columns)} FROM model_invocations WHERE task='fixture'").fetchall()
        require(rows == [("old",) + (None,) * (len(columns) - 1)], "rewritten billing history " + version)
        keys = [k for (k,) in conn.execute("SELECT config_key FROM runtime_config_overrides ORDER BY config_key")]
        require(keys == (["conversation.autonomous_batch_limit", "unrelated"] if version < "0186"
                         else ["unrelated"]), "override retirement " + version)
        return dict(empty=empty, historical_model=dict(zip(columns, rows[0])), retained_overrides=keys)


def identity_inputs(stack, engine, records, *, capture):
    # 0121/0132 generate app and ACP presences. 0141 converts both to accounts
    # ordered by presence id. Supply the same inputs, never rewrite output rows.
    for version, values in records.items():
        module = engine.script.get_revision(version).module
        for name, original in (("uuid4", module.uuid4), ("now", module.datetime.now)):
            if name == "now" and version == "0141":
                continue  # no clock-derived assignment proof or config on this empty fixture
            calls = values.setdefault(name, [])

            def take(*args, calls=calls, original=original):
                if capture:
                    value = original(*args)
                    calls.append((args, value))
                    return value
                require(bool(calls), "extra identity input")
                expected, value = calls.pop(0)
                require(args == expected, "different identity input arguments")
                return value

            if name == "uuid4":
                stack.enter_context(patch.object(module, name, take))
            else:
                stack.enter_context(patch.object(module, "datetime", SimpleNamespace(now=take)))


def run_reference(runner):
    records = {version: {} for version in ("0121", "0132", "0141")}
    install = runner.install
    with ExitStack() as stack:
        def observe_after_install():
            install()
            with patch.object(sys, "path", [str(runner.ROOT / "deps"), *sys.path]):
                from oracle_0187 import Replay
            upgrade = Replay.upgrade

            def observe(engine, path, expected, target):
                if expected is None and target == "0171":
                    with ExitStack() as inputs:
                        identity_inputs(inputs, engine, records, capture=True)
                        return upgrade(engine, path, expected, target)
                return upgrade(engine, path, expected, target)

            stack.enter_context(patch.object(Replay, "upgrade", observe))

        stack.enter_context(patch.object(runner, "install", observe_after_install))
        runner.main()
    for version, values in records.items():
        expected = {"uuid4": 2} if version == "0141" else {"uuid4": 1, "now": 1}
        require({key: len(calls) for key, calls in values.items()} == expected, "input count " + version)
    return records


def exercise(manifest):
    require(__debug__ and sys.version_info[:2] == (3, 12), "expected Python 3.12 with assertions")
    require(os.environ.get("YUKI_WIN_IMAGE") and Path.cwd() == Path("/tmp/yuki/work"), "win slot only")
    require(digest(Path("inputs.json").read_bytes()) == manifest, "wrong manifest")
    for path, expected in json.loads(Path("inputs.json").read_bytes()).items():
        require(digest(Path(path).read_bytes()) == expected, "changed input " + path)
    import run_migrations as runner

    records = run_reference(runner)
    import migration_replay as oracle

    chain = oracle.verify_sources(runner.SOURCE, runner.AUDIT)
    replay = (OUT / "migration-replay.json").read_bytes()
    index = json.loads((OUT / "delta-oracle-index.json").read_bytes())
    require(index["source_snapshot"] == manifest and index["replay"] == digest(replay)
            and index["upstream"] == UPSTREAM and index["versions"] == list(chain)
            and len(chain) == 137, "invalid CORE-062 result")
    original = json.loads(replay)
    candidate = json.loads(Path("candidate.json").read_bytes())
    common = dict(candidate=candidate, upstream=UPSTREAM, owner="CORE-062")
    evidence = dict(source_snapshot=manifest, image=os.environ["YUKI_WIN_IMAGE"], replay=index["replay"])
    (OUT / "migration").mkdir()
    results = {}
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp, ExitStack() as inputs:
        database = Path(tmp) / "step.db"
        engine = oracle.Replay(runner.SOURCE)
        identity_inputs(inputs, engine, records, capture=False)
        previous = before = None
        for version, source in chain.items():
            revision = engine.script.get_revision(version)
            require(revision.revision == version and revision.down_revision == previous, "wrong link " + version)
            engine.upgrade(database, previous, version)
            after = oracle.state(database)
            engine.upgrade(database, version, version)
            again = oracle.state(database)
            require(after == again, "rerun changed SQLite state " + version)
            detail = dict(before=summary(before) if before else None, after=summary(after),
                          rerun=summary(again), integrity="ok", foreign_key_errors=0)
            if version in records:
                require(not any(records[version].values()), "unused identity input " + version)
                detail["identity_inputs_from"] = "0171 reference path"
            if version == "0181":
                oracle.seed(database)
                after = oracle.state(database)
                compare_state(oracle, after, original["legacy"], version)
                detail["seeded"] = summary(after)
            if version >= "0182":
                fault = original["transitions"][version]
                compare_state(oracle, before, fault["before"], previous)
                compare_state(oracle, after, fault["after"], version)
                require(fault["rolled_back"] is True and fault["rerun_unchanged"] is True
                        and all(fault[k] for k in ("wrong_head", "missing", "swapped")), "missing fault " + version)
                detail["faults"] = {key: value for key, value in fault.items() if key not in ("before", "after")}
                detail["observations"] = verify_seed(database, version)
            key = "migration/" + version
            body = encode(dict(**common, **evidence, source=source, transition=detail, id=key,
                               scope="candidate CORE-062 Alembic replay"))
            path = key + ".json"
            (OUT / path).write_bytes(body)
            results[key] = dict(**common, status="passed", file=path, sha256=digest(body))
            previous, before = version, after
    (OUT / "migration-results.json").write_bytes(encode(dict(**common, **evidence, results=results)))


if __name__ == "__main__":
    if len(sys.argv) == 2 and re.fullmatch("[0-9a-f]{64}", sys.argv[1]):
        exercise(sys.argv[1])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        for key in ("source", "core", "ext", "desk", "out"):
            parser.add_argument("--" + key, type=Path, required=True)
        sys.exit(launch(parser.parse_args()))
