"""A stopped 0187 restore point, a real WAL, and a new writer with irreversible effects."""
from contextlib import closing
import fcntl
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys

from tests.harness import python_upgrade, writer_nodes
from tests.harness.compact import Owner
from tests.harness.handoff import Snapshot
from tests.harness.service import Service


def run(ctx):
    stopped = Snapshot(ctx)
    python_upgrade.scenes(ctx, stopped.source)
    source = ctx.working / "original"
    source.mkdir()
    db = source / "yuki.sqlite"
    shutil.copyfile(stopped.source, db)
    for filename in ("core.lock", "extensions.lock", "desktop.lock", ".env", "plugins.lock",
                     "environment.lock", "volumes.lock", "volume/home", "plugins/example"):
        path = source / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text("original " + filename)
    lock = source / "yuki.sqlite.application.lock"
    manifest = ctx.working / "restore-point.json"

    def inventory(mark):
        files = {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in source.rglob("*") if p.is_file() and p != lock}
        manifest.write_text(json.dumps(dict(root=str(source.resolve()), database=db.name, watermark=mark,
                                            files=files, forgotten=["erased"])))
        return files

    def prepare(service, ok=True):
        return service.command("cutover", "prepare", "--manifest", str(manifest),
                               accepted=ok, name="capture stopped owner" if ok else "reject incomplete cutover")

    def standby(name):
        service = Service(ctx, ctx.working / name)
        service.command("init", "--memory-mode", "lexical-only", name="initialize isolated standby")
        return service

    inventory(3)
    expired = stopped.owner.command("cutover", "prepare", "--manifest", str(manifest),
                                    "--timeout-seconds", "0", accepted=False, name="expired offline migration")
    ctx.check("expired migration grants no new authority",
              "window expired" in expired and not (stopped.owner.data / "handoff.sqlite").exists())
    clean = prepare(stopped.owner)
    ctx.equal("clean close needs no WAL", clean["import"]["watermark"], 3)
    stopped.owner.command("migrate", accepted=False)
    stopped.owner.command("cutover", "rollback", "--reader", "179", accepted=False)
    retired = stopped.owner.command("cutover", "rollback", "--reader", "187")
    ctx.equal("interrupted transfer retires an unchanged standby", retired["status"], "retired")
    stopped.owner.command("migrate", accepted=False)

    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE parent(id INTEGER PRIMARY KEY);
            CREATE TABLE child(id INTEGER REFERENCES parent(id));
            INSERT INTO child VALUES (1);
        """)
    inventory(3)
    bad = standby("bad-fk")
    ctx.check("foreign key failure cannot reach the live writer",
              "foreign key" in prepare(bad, False) and not (bad.data / "handoff.sqlite").exists())
    bad.command("migrate", accepted=False)
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            INSERT INTO parent VALUES (1);
            CREATE TABLE runtime_protocol_refs(sha256 TEXT);
            CREATE TABLE runtime_protocol_objects(sha256 TEXT,byte_size INTEGER,deleting INTEGER);
        """)
        key = hashlib.sha256(b"protocol").hexdigest()
        connection.execute("INSERT INTO runtime_protocol_refs VALUES (?)", (key,))
        connection.execute("INSERT INTO runtime_protocol_objects VALUES (?,8,0)", (key,))
        connection.commit()
    inventory(3)
    ctx.check("missing protocol bytes prevent adoption",
              "owned backup input missing" in prepare(standby("missing-protocol"), False))
    protocol = source / "work-protocol" / key[:2] / key[2:]
    protocol.parent.mkdir(parents=True)
    protocol.write_bytes(b"protocol")

    # A stopped process with a committed frame but no final checkpoint. Opening
    # the original with SQLite after this point would silently change the test.
    subprocess.run([sys.executable, "-B", "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("INSERT INTO chat_events VALUES(4,'scene','alive','only-in-wal','2025-11-01T00:11:25Z',NULL)")
db.commit()
os._exit(0)
""", str(db)], check=True, timeout=10)
    files = inventory(4)
    wal = source / "yuki.sqlite-wal"
    ctx.check("fixture has an uncheckpointed transaction", wal.stat().st_size > 32 and "yuki.sqlite-shm" in files)
    owner = Owner(ctx, "success")
    service = owner.svc
    with lock.open("a+b") as original:
        fcntl.flock(original, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ctx.check("live legacy writer excludes standby", "original writer" in prepare(service, False))
    detached = ctx.working / "detached-wal"
    wal.rename(detached)
    try:
        ctx.check("missing committed WAL stops cutover", "inventory changed" in prepare(service, False))
    finally:
        detached.rename(wal)
    inventory(3)
    ctx.check("last event must match the frozen watermark",
              "last committed event" in prepare(standby("bad-watermark"), False))
    inventory(4)
    prepared = prepare(service)
    raw = service.data / ".cutover/original"
    ctx.equal("original database sidecars and volumes are byte exact",
              {name: hashlib.sha256((raw / name).read_bytes()).hexdigest() for name in files}, files)
    ctx.check("repeated preparation does not execute imported work", prepare(service)["replayed"])
    ctx.equal("checkpointed projection includes committed WAL event",
              prepared["import"]["watermark"], 4)
    with closing(sqlite3.connect((service.data / "handoff.sqlite").as_uri() + "?mode=ro", uri=True)) as history:
        ctx.equal("WAL row survives without the erased author",
                  history.execute("SELECT count(*) FROM history WHERE domain='chat_events' AND source_key='4'").fetchone(),
                  (1,))
        ctx.check("redacted source is not restored",
                  not history.execute("SELECT 1 FROM history WHERE payload LIKE '%private-canary%'").fetchone())
    env = source / ".env"
    original_env = env.read_bytes()
    env.write_text("drift")
    try:
        service.command("cutover", "activate", accepted=False)
        service.command("migrate", accepted=False)
    finally:
        env.write_bytes(original_env)
    service.command("cutover", "activate")
    with lock.open("a+b") as legacy:
        fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        service.command("migrate", accepted=False)

    paid = []
    with service.running():
        with lock.open("a+b") as legacy:
            try:
                fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                excluded = True
            else:
                excluded = False
            ctx.check("active Rust owner fences upstream autostart", excluded)
        service.command("cutover", "inspect", accepted=False)
        first = owner.human("new event for paid operation")
        execution = owner.op("ingress", "claim", first)["execution"]
        owner.op("effect", "intent", execution, "paid-key", owner.actor, "external", "fixture", "{}")
        if owner.op("effect", "dispatch", execution, "paid-key", owner.actor)["dispatch_now"]:
            paid.append("paid-key")
        owner.op("effect", "settle", execution, "paid-key", "unknown", "null")
        second = owner.human("new event subsequently forgotten")
        owner.op("privacy", "erase", "erase-after-handoff", owner.actor, json.dumps([second]))
    report = service.command("cutover", "inspect")
    ctx.check("new data requires forward repair", report["changed"] and report["retain_current"])
    ctx.check("rollback cannot undo a payment or erasure",
              "preserve deltas" in service.command("cutover", "rollback", "--reader", "187", accepted=False))
    ctx.check("reimport after payment is inert", prepare(service)["replayed"])
    with service.running():
        if owner.op("effect", "dispatch", execution, "paid-key", owner.actor)["dispatch_now"]:
            paid.append("paid-key")
        ctx.equal("one paid call remains unknown under its original key",
                  (paid, owner.op("effect", "read", execution, "paid-key", owner.actor)["state"]),
                  (["paid-key"], "unknown"))
        ctx.equal("two new messages and the deletion watermark survive",
                  owner.rows("SELECT id, EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id) "
                             "FROM events e WHERE id IN (?,?) ORDER BY id", first, second),
                  [(first, 0), (second, 1)])
    writer_nodes.run(ctx)
    ctx.write("cutover-recovery.json", dict(clean=clean, prepared=prepared, forward=report,
                                             messages=[first, second], fixture_calls=paid))
    return report
