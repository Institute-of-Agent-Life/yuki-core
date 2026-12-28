"""Replay pinned main migration bytes against disposable SQLite copies."""
import ast
import hashlib
import json
import sqlite3
import sys

from alembic import context
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


def verify_sources(root, audit):
    source = json.loads((audit / "upstream-sources.json").read_bytes())
    chain = json.loads((audit / "alembic-chain.json").read_bytes())
    if source["commit"] != "704dd0bb48d25cd2997aa7cb1deb61aa456221d8":
        raise ValueError("wrong source")
    files = {p.relative_to(root).as_posix() for p in (root / "migrations/versions").glob("*.py")}
    if files != {v["path"] for v in chain.values()}:
        raise ValueError("unexpected migrations")
    last = None
    for version, row in chain.items():
        path = root / row["path"]
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("missing or altered migration " + version)
        oid = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        if oid != source["files"][row["path"]] or oid != row["blob_sha"]:
            raise ValueError("unexpected Git object " + version)
        if row["down_revision"] != last or row["revision"] != version:
            raise ValueError("wrong parent " + version)
        last = version
    if next(iter(chain)) != "0048" or last != "0187":
        raise ValueError("wrong chain")
    return chain


class Replay:
    def __init__(self, root):
        sys.path.insert(0, str(root / "src"))
        self.config = Config()
        self.config.set_main_option("script_location", str(root / "migrations"))
        self.script = ScriptDirectory.from_config(self.config)
        if self.script.get_heads() != ["0187"] or self.script.get_bases() != ["0048"]:
            raise ValueError("unexpected Alembic graph")
        # Use upstream's SQLite transaction boundary and 0145 rebuild. The module's
        # entry point would open the configured user database, so load only this function.
        env = root / "migrations/env.py"
        body = [node for node in ast.parse(env.read_bytes()).body if isinstance(node, ast.FunctionDef)
                and node.name == "_run_sqlite_migrations"]
        # This runs upgrades only. Schema autogeneration is deliberately disabled.
        scope = {"context": context, "Connection": object, "target_metadata": None}
        exec(compile(ast.Module(body=body, type_ignores=[]), str(env), "exec"), scope)
        self.apply = scope["_run_sqlite_migrations"]
        self.engine = create_engine("sqlite://", poolclass=NullPool, creator=lambda: sqlite3.connect(self.path))

    def upgrade(self, path, expected, target):
        if not path.exists() and expected is not None:
            raise ValueError("missing migration input")
        self.path = path
        with self.engine.connect() as connection:
            heads = connection.exec_driver_sql("select name from sqlite_schema where name='alembic_version'").all()
            actual = connection.exec_driver_sql("select version_num from alembic_version").scalars().all() if heads else []
            connection.commit()
            if actual != ([] if expected is None else [expected]):
                raise ValueError("unexpected database revision")
            with EnvironmentContext(self.config, self.script, destination_rev=target,
                                    fn=lambda heads, ctx: self.script._upgrade_revs(target, heads)):
                self.apply(connection)
            if connection.exec_driver_sql("select version_num from alembic_version").scalars().all() != [target]:
                raise ValueError("missing version stamp")
