"""Start the real Rust owner with private local IPC and a disposable data directory."""
import hashlib
import sqlite3
from contextlib import closing
import json
import os
import subprocess
from contextlib import contextmanager
from tests.harness.cargo_target import cargo_binary

class Service:
    def __init__(self, ctx, data, profile="ci"):
        self.ctx = ctx
        self.data = data
        self.profile = profile
        self.binary = cargo_binary(ctx.root, profile=profile)
        self.argv = [str(self.binary), "--data", str(data)]

    def command(self, *args, accepted=True):
        result = subprocess.run([*self.argv, *args], capture_output=True, text=True, timeout=20)
        if accepted and result.returncode:
            self.ctx.write("failed-command.json", {"args":args,"stderr":result.stderr,"exit_code":result.returncode})
        self.ctx.equal("command " + " ".join(args) + (" succeeds" if accepted else " rejects"),
                       (result.returncode == 0, result.stderr if accepted else ""), (accepted, ""))
        return json.loads(result.stdout) if accepted else result.stderr.strip()

    @contextmanager
    def running(self, *, environment=None):
        cargo_binary(self.ctx.root, profile=self.profile)  # the owner starts only the bytes cargo reported
        server = subprocess.Popen([*self.argv, "run"], stdout=subprocess.PIPE, text=True, env=environment)
        try:
            boot = json.loads(server.stdout.readline())
            self.ctx.equal("owner listening", boot["status"], "ready")
            self.address = boot["listen"]
            yield self
            self.command("operator", "shutdown")
            self.ctx.equal("owner shutdown", server.wait(timeout=10), 0)
        finally:
            if server.poll() is None:
                server.kill()
                server.wait(timeout=10)
            server.stdout.close()


def previous_schema(ctx, data, version):
    data.mkdir()
    (data / "yuki.toml").write_text('format_version = 1\nlisten = "127.0.0.1:0"\n[memory]\nmode="lexical-only"\n')
    with closing(sqlite3.connect(data / "core.sqlite")) as db:
        db.executescript("""
            CREATE TABLE _sqlx_migrations(version BIGINT PRIMARY KEY, description TEXT NOT NULL,
                installed_on TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, success BOOLEAN NOT NULL,
                checksum BLOB NOT NULL, execution_time BIGINT NOT NULL);
        """)
        for file in sorted((ctx.root/"migrations").glob("[0-9]*_*.sql")):
            sequence, description = file.stem.split("_", 1)
            if int(sequence) > version:
                continue
            sql = file.read_bytes()
            # Install one historical migration and its checksum atomically.
            # Without BEGIN each DDL statement flushes its own disk journal.
            db.executescript("BEGIN;\n" + sql.decode())
            db.execute("INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time) VALUES(?,?,1,?,0)",
                       (int(sequence),description.replace("_"," "),hashlib.sha384(sql).digest()))
            db.commit()
