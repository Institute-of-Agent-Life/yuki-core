"""A real owner without a model, whose stored messages are read back through the operator's chat query.

Each scene uses its own people and groups. A reader reaches every conversation, as Main does, so a search that names
neither a target nor a source is asked of the reader's own one.
"""

import json
import sqlite3
from contextlib import closing

from tests.harness.service import Service

DAY = 86_400_000
# 2026-09-01T00:00:00Z, which is 08:00 at UTC+8.
EARLY = 1_788_220_800_000


def text(value):
    return {"type": "text", "text": value}


def media(kind, reference="fixture"):
    return {"type": "media", "kind": kind, "reference": reference}


def ids(result, part="events"):
    return [row["event_id"] for row in result[part]]


class Ledger:
    def __init__(self, ctx, path):
        self.ctx = ctx
        self.svc = Service(ctx, ctx.working / path)
        self.svc.command("init", "--memory-mode", "lexical-only")
        self.people = 0
        self.serial = 0
        self.at = EARLY + 30 * DAY

    def op(self, *args, ok=True, why="an operator step of the history scenes"):
        """One operator command. Its assertion carries no ID, which would differ in every run."""
        return self.svc.command("operator", *map(str, args), accepted=ok,
                                name=why + (" succeeds" if ok else " rejects"))

    def rows(self, sql, *args):
        with closing(sqlite3.connect((self.svc.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def write(self, change):
        """A fixture written beside the owner: what an earlier run, or a fault, left in the store."""
        with closing(sqlite3.connect(self.svc.data / "core.sqlite", timeout=10)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            value = change(db)
            db.commit()
            return value

    def account(self, native, person=None, platform="qq"):
        """An account of a person, or without one Yuki's own."""
        opened = self.op("account", "open", platform, "ledger", native, 1,
                         *(["--person", person] if person else []), "--start", 1)
        return {**opened, "platform": platform, "native": native, "person": person}

    def person(self, name=""):
        """A new person with one QQ account."""
        self.people += 1
        who = "00000000-0000-4000-8000-%012d" % (67000 + self.people)
        self.op("person", "create", who, *(["--name", name] if name else []))
        return self.account(str(670000 + self.people), who)

    def frame(self, who, content, bot, group=None, **fields):
        """A message as a gateway records it. content is its text or its segments."""
        self.serial += 1
        self.at += 1000
        value = {"source": "ledger-%d" % self.serial, "account": who["account"], "bot_stage": bot["assignment"],
                 "kind": "message", "occurred": self.at, "observed": self.at,
                 "segments": [text(content)] if isinstance(content, str) else content, **fields}
        if group:
            value["space"] = json.dumps([bot["platform"], "ledger", str(group)], separators=(",", ":"))
        return value

    def record(self, frame, *, accept=False, ok=True):
        done = self.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *(["--accept"] if accept else []),
                       ok=ok, why="recording a message")
        return done["event"] if ok else done

    def say(self, who, content, bot, group=None, *, accept=False, **fields):
        return self.record(self.frame(who, content, bot, group, **fields), accept=accept)

    def claim(self, event):
        return self.op("ingress", "claim", event, why="claiming a message")["execution"]

    def entry(self, event):
        return self.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]

    def reader(self, who, event):
        """Reads as the author of an accepted message, from the conversation it came in."""
        execution = self.claim(event)

        def read(**request):
            if request.get("view") == "search" and "source" not in request:
                request.setdefault("target", {"conversation_id": read.home})
            return self.op("history", "chat-query", execution, who["person"],
                           json.dumps(request, ensure_ascii=False), why="reading history")
        read.execution, read.event, read.home = execution, event, self.entry(event)
        return read

    def transcribe(self, read, who, *parts):
        self.op("history", "transcribe", read.execution, who["person"], read.event, json.dumps(
            [{"source": source, "segment_index": index, "text": said} for source, index, said in parts],
            ensure_ascii=False), why="storing a transcript")

    def erase(self, who, event):
        self.op("privacy", "erase", "ledger-erase-%d" % event, who["person"], json.dumps([event]),
                why="erasing a message")

    def sent(self, db, read, who, bot, said, number):
        """A confirmed send of the reader's own turn, as its delivery leaves it. Returns its operation and event."""
        operation = "00000000-0000-4000-9000-%012d" % number
        db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                   " VALUES(?,?,'external','send','{}','confirmed','{}')", (read.execution, operation))
        self.at += 1000
        row = db.execute("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,observed_at)"
                         " VALUES(?,?,?,?,?,?,?,?)",
                         (bot["assignment"], read.home, "sent-%d" % number, read.execution, operation, who["person"],
                          json.dumps({"message": [{"type": "text", "data": {"text": said}}]}), self.at)).lastrowid
        return operation, db.execute("SELECT event FROM personal_deliveries WHERE outbound=?", (row,)).fetchone()[0]

    def window(self, db, entry):
        """A new context window begins in this conversation."""
        db.execute("INSERT INTO main_windows(conversation,generation) VALUES(?,2)"
                   " ON CONFLICT(conversation) DO UPDATE SET generation=generation+1", (entry,))

    def bulk(self, db, who, bot, entry, texts, attachments=()):
        """Many stored messages at once, in order. Returns their events."""
        made = []
        for said in texts:
            self.serial += 1
            self.at += 1000
            made.append(db.execute(
                "INSERT INTO events(source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,"
                "observed_at,occurred_at,envelope,mentions) VALUES('fixture.bulk',?,?,?,?,?,?,?,?,?,'[]')",
                (str(self.serial), entry, who["account"], who["person"], who["assignment"], bot["assignment"],
                 self.at, self.at, json.dumps({"kind": "message", "segments": [text(said), *attachments]},
                                              ensure_ascii=False))).lastrowid)
        return made
