"""A synthetic, stopped database exercising original Yuki 0187 column names.

The fixture contains no deployment data and uses no live transports. Only
columns consumed by the importer are represented here.
"""
from contextlib import closing
import hashlib
import json
import sqlite3
from tests.harness.service import Service


class Snapshot:
    def __init__(self, ctx):
        self.ctx = ctx
        self.owner = Service(ctx, ctx.working / "target")
        self.owner.command("init", "--memory-mode", "lexical-only")
        # Query the target binary before taking the stopped-owner import lock.
        with self.owner.running():
            ctx.write("sqlite-build.json", self.owner.command("operator", "database-info"))
        self.source = ctx.working / "stopped.sqlite"
        self.target = self.owner.data / "handoff.sqlite"
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("""
            CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
            INSERT INTO alembic_version VALUES('0187');
            CREATE TABLE persons(id TEXT PRIMARY KEY,enabled INTEGER,revision INTEGER);
            INSERT INTO persons VALUES('alive',1,4),('erased',1,8);
            CREATE TABLE accounts(id TEXT PRIMARY KEY,platform TEXT,external_account_id TEXT);
            INSERT INTO accounts VALUES('a','qq','123'),('b','qq','forgotten-account');
            CREATE TABLE account_assignments(id TEXT PRIMARY KEY,account_id TEXT,kind TEXT,person_id TEXT,status TEXT);
            INSERT INTO account_assignments VALUES('x','a','person','alive','active'),('y','b','person','erased','active');
            CREATE TABLE spaces(id TEXT PRIMARY KEY,enabled INTEGER);
            INSERT INTO spaces VALUES('group',1);
            CREATE TABLE space_bindings(id TEXT PRIMARY KEY,space_id TEXT,platform TEXT,external_space_id TEXT);
            INSERT INTO space_bindings VALUES('binding','group','qq','111');
            CREATE TABLE canonical_conversations(id TEXT PRIMARY KEY,kind TEXT,space_id TEXT,generation INTEGER,person_id TEXT);
            INSERT INTO canonical_conversations VALUES('scene','group','group',3,NULL);
            CREATE TABLE chat_events(id INTEGER PRIMARY KEY,canonical_conversation_id TEXT,author_person_id TEXT,
                content TEXT,occurred_at TEXT,reply_to_event_id INTEGER);
            INSERT INTO chat_events VALUES(1,'scene','alive','hello','2025-11-01T00:11:22Z',NULL),
                (2,'scene','erased','private-canary','2025-11-01T00:11:23Z',NULL),
                (3,'scene','alive','orphan','2025-11-01T00:11:24Z',2);
            CREATE TABLE memory_facts(id INTEGER PRIMARY KEY,kind TEXT,scope_type TEXT,canonical_subject_person_id TEXT,
                status TEXT,content TEXT,canonical_subject_space_id TEXT,canonical_visibility_person_id TEXT,canonical_visibility_space_id TEXT);
            INSERT INTO memory_facts(id,kind,scope_type,canonical_subject_person_id,status,content) VALUES(1,'episode','person','alive','active','shared'),
                (2,'fact','person','alive','active','private-canary'),(3,'fact','person','alive','active','tea');
            CREATE TABLE memory_evidence(id INTEGER PRIMARY KEY,fact_id INTEGER,event_id INTEGER);
            INSERT INTO memory_evidence VALUES(1,1,1),(2,2,2),(3,3,1);
            CREATE TABLE memory_distill_pending(fact_id INTEGER PRIMARY KEY);
            INSERT INTO memory_distill_pending VALUES(1);
            CREATE TABLE skills(id TEXT PRIMARY KEY,version INTEGER,teacher_person_id TEXT);
            INSERT INTO skills VALUES('skill',2,'alive');
            CREATE TABLE skill_versions(id INTEGER PRIMARY KEY,skill_id TEXT,version INTEGER,author_person_id TEXT,source_event_id INTEGER);
            INSERT INTO skill_versions VALUES(9,'skill',2,'alive',1);
            CREATE TABLE memory_jobs(id INTEGER PRIMARY KEY);
            CREATE TABLE memory_rebuild_runs(id INTEGER PRIMARY KEY);
            CREATE TABLE legacy_group_scores(id INTEGER PRIMARY KEY);
            INSERT INTO memory_jobs VALUES(999);
            INSERT INTO memory_rebuild_runs VALUES(999);
            INSERT INTO legacy_group_scores VALUES(999);
            """)

    def extend(self, script):
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript(script)

    def run(self, *, watermark=7, forgotten=True, ok=True, digest=None):
        original = hashlib.sha256(self.source.read_bytes()).hexdigest()
        result = self.owner.command("import-history", "--snapshot", str(self.source),
                                    "--sha256", digest or original, "--watermark", str(watermark),
                                    *(["--forgotten", "erased"] if forgotten else []),
                                    name="import completes" if ok else "import refuses unsafe input",
                                    accepted=ok)
        self.ctx.equal("the stopped source stays byte identical",
                       hashlib.sha256(self.source.read_bytes()).hexdigest(), original)
        return result

    def rows(self, query, *args):
        with closing(sqlite3.connect(self.target.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(query, args).fetchall()

    def item(self, table, key):
        state, payload = self.rows("SELECT disposition,payload FROM history WHERE domain=? AND source_key=?",
                                   table, str(key))[0]
        return state, json.loads(payload) if payload is not None else None
