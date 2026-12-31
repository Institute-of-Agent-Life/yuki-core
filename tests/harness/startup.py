"""What a start requires of an existing store, on copies damaged while no owner runs."""
import shutil
import sqlite3
import subprocess
from contextlib import closing

from tests.harness.service import Service


class Stores:
    """Copies of one initialized store. Each is changed offline, then started by the service binary."""

    def __init__(self, ctx, name):
        self.ctx, self.name, self.count = ctx, name, 0
        self.template = Service(ctx, ctx.working / name)
        self.template.command("init", "--memory-mode", "lexical-only", name="initialize a store to damage")

    def damaged(self, change):
        """A copy whose database change(db) altered with SQLite's own defaults, so without foreign keys."""
        self.count += 1
        service = Service(self.ctx, self.ctx.working / f"{self.name}-{self.count}")
        shutil.copytree(self.template.data, service.data)
        with closing(sqlite3.connect(service.data / "core.sqlite")) as db:
            change(db)
            db.commit()
        return service

    def refuses(self, name, change, message):
        service = self.damaged(change)
        before = versions(service)
        ran = subprocess.run([*service.checked_argv(), "run"], capture_output=True, text=True, timeout=20)
        self.ctx.write(f"startup/{self.name}-{self.count}.json",
                       {"claim": name, "exit_code": ran.returncode, "stdout": ran.stdout, "stderr": ran.stderr})
        self.ctx.equal(name, (ran.returncode, ran.stdout, message in ran.stderr, versions(service)),
                       (1, "", True, before))


def versions(service):
    with closing(sqlite3.connect((service.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT version FROM _sqlx_migrations ORDER BY version").fetchall()


def dangling(db):
    """Two rows whose owner never existed: only an offline audit finds them."""
    db.execute("PRAGMA foreign_keys=OFF")
    db.executemany("INSERT INTO device_origins VALUES(?,'missing-person')", [("lost-1",), ("lost-2",)])


def violations(service):
    with closing(sqlite3.connect((service.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return len(db.execute("PRAGMA foreign_key_check").fetchall())


def store_tests(ctx, claims):
    """Run named tests of this run's compiled store writer. claims maps a test to the assertion it earns."""
    executable = (ctx.output / "rust-test-executable.txt").read_text().strip()
    names = {"store::tests::writer::" + test: claim for test, claim in claims.items()}
    ran = subprocess.run([executable, "--exact", *names], capture_output=True, text=True, timeout=90)
    ctx.write("store-writer-tests.json", {"exit_code": ran.returncode, "stdout": ran.stdout, "stderr": ran.stderr})
    passed = set(ran.stdout.splitlines())
    for test, claim in names.items():
        ctx.check(claim, f"test {test} ... ok" in passed)
    ctx.equal("every requested store writer test ran", ran.returncode, 0)
