"""Start the real Rust owner with private local IPC and a disposable data directory."""
import hashlib
import sqlite3
from contextlib import closing
import json
import os
import subprocess
from contextlib import contextmanager
from tests.harness import unpaced  # noqa: F401  sets what every owner started here inherits
from tests.harness.cargo_target import cargo_binary

WINDOWS = os.name == "nt"
# Scenes of open groups do not each wait for a quiet group, as upstream's do not (test_ordinary_input_handoff_wire.py:69);
# the ones about that wait set it.
os.environ.setdefault("CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS", "0")

class Service:
    """An owner process on binary: the one cargo reported for profile in this run's build, unless a
    caller sets another. argv[0] may name a copy, under any name, but it runs only while its bytes are
    the binary's, checked before each command and each start."""

    def __init__(self, ctx, data, profile="ci"):
        self.ctx = ctx
        self.data = data
        self.profile = profile
        self.binary = cargo_binary(ctx.root, profile=profile)
        self.argv = [str(self.binary), "--data", str(data)]

    @property
    def binary(self):
        return self._binary

    @binary.setter
    def binary(self, path):
        self._binary, self._sha256 = path, _sha256(path)

    def checked_argv(self):
        """argv, once argv[0] is found to have the bytes of the binary this owner was given."""
        if _sha256(self.argv[0]) != self._sha256:
            raise RuntimeError(f"{os.path.basename(str(self.argv[0]))} does not have the bytes of the binary "
                               f"this owner was given, {os.path.basename(str(self._binary))}; it was not run")
        return list(self.argv)

    def command(self, *args, accepted=True, name=None):
        # name: the assertion's name, for args that carry a value varying from run to run.
        result = subprocess.run([*self.checked_argv(), *args], capture_output=True, text=True, timeout=20)
        if accepted and result.returncode:
            self.ctx.write("failed-command.json", {"args":args,"stderr":result.stderr,"exit_code":result.returncode})
        self.ctx.equal(name or "command " + " ".join(args) + (" succeeds" if accepted else " rejects"),
                       (result.returncode == 0, result.stderr if accepted else ""), (accepted, ""))
        return json.loads(result.stdout) if accepted else result.stderr.strip()

    @contextmanager
    def running(self, *, environment=None, log=None):
        # log: an open file for what the owner writes to its error output.
        server = subprocess.Popen([*self.checked_argv(), "run"], stdout=subprocess.PIPE, stderr=log, text=True,
                                  env=environment)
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


_DIGESTS = {}


def _sha256(path):
    """The SHA-256 of the file at path, hashed again whenever its size, times or file id change. On
    Windows st_ctime_ns is the file's creation time, which a rewrite of the same length that keeps the
    mtime leaves as it was, so there NTFS's ChangeTime, which every write moves, takes its place; a file
    whose ChangeTime cannot be read is hashed every time."""
    info = os.stat(path)
    changed = info.st_ctime_ns
    if WINDOWS:
        from ci.v4 import inventory
        changed = inventory.windows_change_time(path)
    key = (os.path.abspath(str(path)), info.st_size, info.st_mtime_ns, changed, info.st_ino, info.st_dev)
    if changed is None or key not in _DIGESTS:
        with open(path, "rb") as stream:
            found = hashlib.file_digest(stream, "sha256").hexdigest()
        if changed is None:
            return found
        _DIGESTS[key] = found
    return _DIGESTS[key]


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
