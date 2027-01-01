"""A small memory world for recall cases: people, groups and facts one owner holds, search_memory calls in a
scripted Main turn, and a loopback embedding provider whose answers the case decides."""
import hashlib
import json
import queue
import sqlite3
import struct
import threading
import time
from contextlib import closing

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply

CATEGORY = "resident-e2e"


def group(number):
    return json.dumps(["qq", "compact", str(number)], separators=(",", ":"))


def vectors(rows):
    return {"data": [{"index": i, "embedding": list(v)} for i, v in enumerate(rows)],
            "usage": {"prompt_tokens": len(rows)}}, 0


class Embeddings:
    """Answers every embedding request with answer(inputs), and keeps each request's arrival time and inputs."""

    def __init__(self, peer, answer):
        self.peer, self.answer, self.requests = peer, answer, []
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.pump, daemon=True)

    def pump(self):
        while not self.stopped.is_set():
            try:
                raw, q = self.peer.receive(timeout=0.1)
            except queue.Empty:
                continue
            inputs = json.loads(raw)["input"]
            self.requests.append((time.monotonic(), inputs))
            q.put(self.answer(inputs))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stopped.set()
        self.thread.join(timeout=5)


class World:
    def __init__(self, ctx, path):
        self.ctx, self.o = ctx, Owner(ctx, path, 63)
        self.people = {"me": (self.o.actor, self.o.user["account"])}
        self.serial = 0

    # ---- while the service runs
    def person(self, label, name=""):
        n = 5000 + len(self.people)
        who = "00000000-0000-4000-8000-%012d" % n
        self.o.op("person", "create", who, "--name", name)
        account = self.o.op("account", "open", "qq", "compact", str(n), 1, "--person", who, "--start", 1)["account"]
        self.people[label] = (who, account)
        return who

    def id(self, label):
        return self.people[label][0]

    def say(self, label, text, space=None, accept=False, group_name=None):
        """A message from this person, with the group name its platform sent; only an accepted one starts a turn."""
        o = self.o
        o.seq += 1
        frame = {"source": "recall-%d" % o.seq, "account": self.people[label][1], "bot_stage": o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": 100 * o.seq, "observed": 100 * o.seq,
                 "segments": [{"type": "text", "text": text}]}
        if space:
            frame["space"] = space
        if group_name is not None:
            frame["group_name"] = group_name
        return o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *(["--accept"] if accept else []))["event"]

    def claim(self, label):
        """An execution of this person's own, for operator retrieval. Only before Main is configured."""
        event = self.say(label, "记忆检索", accept=True)
        execution = self.o.op("ingress", "claim", event)["execution"]
        self.o.op("model", "root", execution, 20, 100000)
        return execution

    def entry(self, event):
        return self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]

    def retrieve(self, execution, label, text, *flags):
        self.serial += 1
        return self.o.svc.command("operator", "memory", "retrieve", execution, self.id(label),
                                  "recall-%d" % self.serial, text, *map(str, flags),
                                  name="memory retrieve %d answers" % self.serial)

    def withdraw(self, execution, label, fact):
        """The person withdraws one of their own facts, through the operator's edit."""
        row = self.o.op("memory", "read", execution, self.id(label), "--fact", fact)["items"][0]
        self.o.op("memory", "edit", execution, self.id(label), "withdraw-" + fact, json.dumps({
            "action": "retract", "fact": fact, "revision": row["revision"], "proof": row["proof"]}))

    def searches(self, model, event, calls):
        """One turn of the message `event` that makes every call at once; each result as the model reads it."""
        seen = self.answers(model, calls)
        self.o.finished(event)
        return seen

    def answers(self, model, calls, last=""):
        _, q = self.o.wire(model)
        reply(q, calls=[call(key, "search_memory", args) for key, args in calls.items()])
        wire, q = self.o.wire(model)
        seen = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") in calls}
        reply(q, last)
        return seen

    # ---- while it is stopped
    def write(self, *statements):
        with closing(sqlite3.connect(self.o.svc.data / "core.sqlite")) as db:
            for sql, args in statements:
                db.execute(sql, args)
            db.commit()

    def facts(self, execution, rows, profile=None):
        """Store facts as an extraction leaves them: name -> {kind, person, space, body, ...}; with a profile,
        also the vector each row gives. Returns name -> the number the model knows the fact by."""
        numbers = {}
        with closing(sqlite3.connect(self.o.svc.data / "core.sqlite")) as db:
            for name, row in rows.items():
                self.serial += 1
                fact, key = "recall-fact-%d" % self.serial, row.get("key", "resident:" + name)
                category, kind = row.get("category", CATEGORY), row.get("kind", "person")
                entry = row.get("entry")
                visibility = row.get("visibility", "subject")
                db.execute(
                    "INSERT INTO memory_facts(id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,status)"
                    " VALUES(?,?,?,?,?,?,?,?,'active')",
                    (fact, kind, row.get("person"), row.get("space"), visibility, entry, key, execution))
                numbers[name] = db.execute("SELECT number FROM memory_facts WHERE id=?", (fact,)).fetchone()[0]
                db.execute("INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,?,?)",
                           (fact, row["body"], row.get("confidence", 0.8), execution))
                db.execute("INSERT INTO extract_fact_details(fact,category,kind,importance,valid_from) VALUES(?,?,'fact',?,?)",
                           (fact, category, row.get("importance", 3), row.get("valid_from")))
                if profile:
                    text = "Kind: fact\nCategory: %s\nKey: %s\nFact: %s" % (category, key, row["body"])
                    vector = row["vector"]
                    db.execute("INSERT INTO fact_vectors VALUES(?,?,'document',?,?,1,?)",
                               (fact, profile, len(vector), hashlib.sha256(text.encode()).hexdigest(),
                                struct.pack("<%df" % len(vector), *vector)))
            db.commit()
        return numbers

    def retire(self):
        self.write(("UPDATE memory_facts SET status='retracted' WHERE status='active'", ()))

    def hybrid(self, peer, dimensions, batch=16, model="recall"):
        (self.o.svc.data / "yuki.toml").write_text(
            'format_version=1\nlisten="127.0.0.1:0"\n[memory]\nmode="hybrid"\n[memory.embedding]\n'
            'provider="openai_compatible"\nmodel="%s"\nbase_url="%s"\ndimensions=%d\nbatch_size=%d\n'
            % (model, peer.url.removesuffix("/embeddings"), dimensions, batch), encoding="utf-8")


def names(result, numbers):
    """The facts one result lists, by the names the case gave them, in order."""
    known = {number: name for name, number in numbers.items()}
    return [known.get(row["fact_id"], row["fact_id"]) for row in result[("memories" if "memories" in result else "items")]]


space_id = outcome.space
