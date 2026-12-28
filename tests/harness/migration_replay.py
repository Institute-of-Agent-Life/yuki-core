"""CORE-062: real Alembic migrations on isolated databases from the pinned tree."""
import hashlib
import json
import shutil
import sqlite3

from sqlalchemy import event
from oracle_0187 import Replay, verify_sources


def compare_schema(left, right):
    # SQLite keeps the DDL text. Alembic may emit table constraints in a
    # different order when it rebuilds a table. Keep columns, indexes, trigger
    # bodies and the exact multiset of complete constraint clauses.
    def key(entry):
        kind, name, table, sql = entry
        if kind != "table" or not sql or not sql.endswith("\n)"):
            return entry
        fixed, constraints = [], []
        for line in sql.splitlines():
            if line.lstrip().startswith(("CONSTRAINT ", "FOREIGN KEY", "UNIQUE ", "CHECK ")):
                constraints.append(line.rstrip().removesuffix(","))
            else:
                fixed.append(line)
        return (kind, name, table, tuple(fixed), tuple(sorted(constraints)))

    if [key(e) for e in left] != [key(e) for e in right]:
        raise ValueError("fresh and upgraded schemas differ")
    return [a[1] for a, b in zip(left, right) if a != b]


def state(path):
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert not db.execute("pragma foreign_key_check").fetchall()
        schema = db.execute("select type,name,tbl_name,sql from sqlite_schema order by type,name").fetchall()
        content = {}
        for kind, name, _, sql in schema:
            if kind != "table" or (sql or "").upper().startswith("CREATE VIRTUAL TABLE"):
                continue
            rows = sorted(repr(row) for row in db.execute('select * from "' + name.replace('"','""') + '"'))
            content[name] = [len(rows), hashlib.sha256(json.dumps(rows).encode()).hexdigest()]
        indexes = []
        for name in content:
            for _, index, unique, origin, partial in db.execute("SELECT * FROM pragma_index_list(?)", (name,)):
                keys = db.execute("SELECT * FROM pragma_index_xinfo(?) ORDER BY seqno", (index,)).fetchall()
                # SQLite assigns autoindex ordinals by declaration order. Named index
                # identities and all index key sequences remain significant.
                indexes.append((name, index if origin == "c" else "", unique, origin, partial, keys))
        indexes.sort()
        return dict(schema=schema, data=content, indexes=indexes)


def seed(path):
    with sqlite3.connect(path) as db:
        db.execute("""insert into model_invocations
            (task,profile_id,provider,model,success,latency_seconds,created_at)
            values('fixture','old','offline','test',1,0.4,'2026-01-01')""")
        for key in ("memory.rebuild_limit", "conversation.autonomous_batch_limit", "unrelated"):
            db.execute("""insert into runtime_config_overrides
                (config_key,scope_type,value_json,value_type,apply_mode,version,created_at,updated_at,updated_by)
                values(?,'global','1','integer','hot',1,'2026-01-01','2026-01-01','fixture')""", (key,))


def refused(action):
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError("invalid migration accepted")


def run(root, audit, out):
    chain = verify_sources(root, audit)
    replay = Replay(root)
    empty = out / "empty.db"
    replay.upgrade(empty, None, "0187")
    fresh = state(empty)
    db = out / "legacy.db"
    replay.upgrade(db, None, "0171")
    replay.upgrade(db, "0171", "0181")
    seed(db)
    initial = state(db)
    direct = out / "direct.db"
    shutil.copyfile(db, direct)
    replay.upgrade(direct, "0181", "0187")
    upgraded = state(direct)
    reordered = compare_schema(fresh["schema"], upgraded["schema"])
    if fresh["indexes"] != upgraded["indexes"]:
        print("index mismatch", [entry for entry in fresh["indexes"] if entry not in upgraded["indexes"]][:3])
        raise ValueError("index columns, collation or uniqueness differ")
    changed = list(upgraded["schema"])
    pos = next(i for i, entry in enumerate(changed) if entry[1] == "ix_model_invocations_plan_created")
    changed[pos] = (*changed[pos][:3], changed[pos][3].replace("!=", "="))
    if changed[pos] == upgraded["schema"][pos]:
        raise ValueError("missing partial index predicate")
    rejected = refused(lambda: compare_schema(fresh["schema"], changed))
    damaged = out / "bad-source"
    versions = damaged / "migrations/versions"
    versions.mkdir(parents=True)
    for row in chain.values():
        (damaged / row["path"]).hardlink_to(root / row["path"])
    results = {}
    for n in range(182, 188):
        prev, version = f"{n-1:04}", f"{n:04}"
        before = state(db)
        bad_head = refused(lambda: replay.upgrade(db, version, version))
        original = root / chain[version]["path"]
        trial = damaged / chain[version]["path"]
        trial.unlink()
        missing = refused(lambda: verify_sources(damaged, audit))
        trial.write_bytes(original.read_bytes() + b"\n# same ID from another branch")
        swapped = refused(lambda: verify_sources(damaged, audit))
        trial.unlink()
        trial.hardlink_to(original)
        verify_sources(damaged, audit)

        class Interrupted(Exception):
            pass

        def interrupt(conn, cursor, statement, params, context, many):
            if statement.startswith("UPDATE alembic_version"):
                raise Interrupted(version)

        event.listen(replay.engine, "before_cursor_execute", interrupt)
        try:
            replay.upgrade(db, prev, version)
        except Interrupted:
            pass
        else:
            raise AssertionError("version stamp was not interrupted")
        finally:
            event.remove(replay.engine, "before_cursor_execute", interrupt)
        assert state(db) == before
        replay.upgrade(db, prev, version)
        after = state(db)
        replay.upgrade(db, version, version)
        assert state(db) == after
        results[version] = dict(wrong_head=bad_head, missing=missing, swapped=swapped, rolled_back=True,
                                rerun_unchanged=True, before=before, after=after)
    assert state(direct) == state(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT config_key FROM runtime_config_overrides").fetchall() == [("unrelated",)]
        assert conn.execute("""SELECT route_head_id,reported_cost,plan_account,plan_credits
                               FROM model_invocations WHERE task='fixture'""").fetchall() == [(None,)*4]
    def check_bill(conn):
        if conn.execute("SELECT 1 FROM model_invocations WHERE task='fixture' AND "
                        "(plan_account IS NOT NULL OR plan_credits IS NOT NULL)").fetchone():
            raise ValueError("unverifiable historical billing backfill")

    with sqlite3.connect(db) as conn:
        check_bill(conn)
        conn.execute("UPDATE model_invocations SET plan_credits=1 WHERE task='fixture'")
        backfill = refused(lambda: check_bill(conn))
        conn.rollback()
    assert state(db) == upgraded
    return dict(backfill_refused=backfill, revisions=list(chain), empty=fresh, legacy=initial, transitions=results,
                reordered_constraints=reordered, changed_index_refused=rejected)
