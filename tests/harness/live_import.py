"""A Python Yuki 4.2.1 deployment with people, groups, chats and memories in it, upgraded in place and then used by
the Host. The database has the schema upstream's own migrations leave (tests/fixtures/import/python-0187.sql)."""
import fcntl
import hashlib
import json
import queue
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing

from tests.harness.adopted_bot import PATH, ack, expect, plain_text, prove
from tests.harness.compact import call, reply
from tests.harness.python_upgrade import WORK, Deployment
from tests.harness.service import Service
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

KEY = "live-import-synthetic-key"


def uid(number):
    return f"00000000-0000-4000-8000-{number:012d}"


# People, then their accounts' periods, groups, group addresses and conversations.
ALICE, OTHER_ALICE, BOB, DORA, ERIN = (uid(n) for n in (1, 2, 3, 4, 5))
BOT, PERIOD = uid(20), {ALICE: uid(21), OTHER_ALICE: uid(22), BOB: uid(23), DORA: uid(24), ERIN: uid(25)}
NUMBER = {BOT: "100", ALICE: "200", OTHER_ALICE: "202", BOB: "201", DORA: "203", ERIN: "205"}
RED, BLUE, RED_ADDRESS, BLUE_ADDRESS = uid(31), uid(32), uid(41), uid(42)
DM = {ALICE: uid(51), BOB: uid(52), DORA: uid(53)}
ROOM = {RED: uid(61), BLUE: uid(62)}
GROUP = {RED: "700", BLUE: "701"}
NAMES = {ALICE: "Alice", OTHER_ALICE: "Alice on her phone", BOB: "Bob", DORA: "Dora-canary", ERIN: "Erin"}


def moment(minute):
    """The way SQLAlchemy stores UTC."""
    return f"2026-05-01 {8 + minute // 60:02d}:{minute % 60:02d}:00.250000"


class Source:
    """A database with upstream's schema. put() fills what a row must have and a scene does not care about."""

    def __init__(self, ctx, path, revision="0187"):
        self.path = path
        with closing(self.open()) as db:
            db.executescript((ctx.root / f"tests/fixtures/import/python-{revision}.sql").read_text(encoding="utf-8"))

    def open(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def write(self, *rows):
        """Rows as (table, columns), or an SQL statement as text, in one transaction."""
        with closing(self.open()) as db, db:
            for row in rows:
                if isinstance(row, str):
                    db.execute(row)
                else:
                    put(db, *row)


def put(db, table, columns):
    """One row. An older revision lacks some tables and columns, so what only a newer one has is left out."""
    values = {}
    described = db.execute("SELECT name,type,\"notnull\",dflt_value,pk FROM pragma_table_info(?)", (table,)).fetchall()
    if not described:
        return
    for name, kind, required, default, key in described:
        if required and default is None and not key:
            values[name] = (moment(0) if kind == "DATETIME" else 0.0 if kind == "FLOAT" else
                            1 if name == "revision" else 0 if kind in ("INTEGER", "BOOLEAN") else "{}" if name.endswith("_json") else "")
    present = {row[0] for row in described}
    values.update({name: value for name, value in columns.items() if name in present})
    names = ",".join(f'"{name}"' for name in values)
    db.execute(f"INSERT INTO {table}({names}) VALUES({','.join('?' * len(values))})", list(values.values()))


def person(who, number, **columns):
    account = uid(number)
    return [("persons", {"id": who, "display_name": NAMES[who], "enabled": 1, **columns}),
            ("accounts", {"id": account, "platform": "qq", "external_account_id": NUMBER[who]}),
            ("account_assignments", {"id": PERIOD[who], "account_id": account, "kind": "person", "person_id": who,
                                     "status": "active"})]


def conversation(where, number, last=99, **columns):
    alias = uid(number)
    return [("conversation_legacy_aliases", {"id": alias, "conversation_id": where, "scope_key": f"old-{number}",
                                             "is_primary": 1}),
            ("canonical_conversations", {"id": where, "primary_alias_id": alias, "generation": 1,
                                         "starts_after_event_id": 0, "last_event_id": last,
                                         "last_generation_change_event_id": 0, **columns})]


def message(number, where, who, text, **columns):
    """One stored message: by a person, or by Yuki when who is None."""
    group = next((GROUP[space] for space, room in ROOM.items() if room == where), None)
    return ("chat_events", {
        "id": number, "bot_user_id": "100", "scope_type": "group" if group else "private", "group_id": group,
        "sender_user_id": NUMBER[who or BOT], "sender_nickname": NAMES.get(who, "Yuki"),
        "direction": "inbound" if who else "outbound", "event_kind": "message", "content": text,
        "segments_json": json.dumps([{"type": "text", "data": {"text": text}}]), "origin": "user" if who else "agent",
        "occurred_at": moment(number), "observed_at": moment(number), "canonical_event_id": uid(1000 + number),
        "canonical_conversation_id": where, "author_kind": "person" if who else "yuki", "author_person_id": who,
        "author_presence_id": None if who else BOT, "ingress_presence_id": BOT, "suppression_status": "keeper",
        "native_message_id": str(9000 + number), **columns})


def memory(number, event, text, scope, said=None, **columns):
    """One memory, and the message with the words it rests on."""
    return [("memory_facts", {"id": number, "scope_type": scope, "kind": "fact", "memory_key": f"key-{number}",
                              "category": "general", "content": text, "normalized_content": text.lower(),
                              "importance": 3, "confidence": 0.9, "source_type": "automatic", "authority": "self_report",
                              "status": "active", "conflict_state": "clear", "created_at": moment(event),
                              "updated_at": moment(event), **columns}),
            ("memory_evidence", {"id": number, "fact_id": number, "event_id": event, "relation": "self_statement",
                                 "excerpt": text if said is None else said, "authority": "self_report", "confidence": 0.9})]


def scene(who):
    """What upstream writes down with a task: whose it is, and where and through which Bot it runs."""
    return {"creator_user_id": NUMBER[who], "bot_user_id": "100", "current_group_id": None, "principal_kind": "person",
            "canonical_creator_person_id": who, "canonical_conversation_id": DM[who], "conversation_generation": 1,
            "canonical_presence_id": BOT, "canonical_space_id": None}


def lived_in(ctx, path, revision="0187"):
    """What a Python Yuki that has run for a while holds."""
    source = Source(ctx, path, revision)
    source.write(
        *person(ALICE, 71), *person(OTHER_ALICE, 72, merged_into_person_id=ALICE), *person(BOB, 73, is_superuser=0),
        *person(DORA, 74),
        ("accounts", {"id": uid(70), "platform": "qq", "external_account_id": "100"}),
        ("account_assignments", {"id": BOT, "account_id": uid(70), "kind": "yuki", "status": "active"}),
        # Upstream forgot this one's person. The number is all that is left.
        ("accounts", {"id": uid(76), "platform": "qq", "external_account_id": "209"}),
        *[row for space, address, name in ((RED, RED_ADDRESS, "Red room"), (BLUE, BLUE_ADDRESS, "Blue room")) for row in (
            ("spaces", {"id": space, "name": name, "enabled": 1, "require_mention": 1}),
            ("space_bindings", {"id": address, "space_id": space, "platform": "qq", "external_space_id": GROUP[space],
                                "display_name": name, "status": "active"}),
            ("space_binding_ingest_routes", {"space_binding_id": address, "ingest_presence_id": BOT,
                                             "route_generation": 1}))],
        *[("memberships", {"canonical_person_id": who, "canonical_space_id": space})
          for who, space in ((ALICE, RED), (BOB, RED), (DORA, RED), (OTHER_ALICE, BLUE))],
        *conversation(DM[ALICE], 81, kind="private", person_id=ALICE, identity_binding_id=PERIOD[ALICE],
                      entry_presence_id=BOT),
        *conversation(DM[BOB], 82, kind="private", person_id=BOB, identity_binding_id=PERIOD[BOB], entry_presence_id=BOT),
        *conversation(DM[DORA], 83, kind="private", person_id=DORA, identity_binding_id=PERIOD[DORA],
                      entry_presence_id=BOT),
        *conversation(ROOM[RED], 84, kind="space", space_id=RED, space_binding_id=RED_ADDRESS),
        *conversation(ROOM[BLUE], 85, kind="space", space_id=BLUE, space_binding_id=BLUE_ADDRESS),
        message(1, DM[ALICE], ALICE, "I collect tangerine stamps"),
        message(2, DM[ALICE], None, "Tangerine stamps, noted", caused_by_event_id=1, reply_to_event_id=1,
                reply_to_message_id="9001"),
        message(3, DM[ALICE], ALICE, "I live in Oslo"),
        message(4, DM[ALICE], ALICE, "No, I live in Bergen now"),
        message(5, DM[BOB], BOB, "bob-private-canary is my plan"),
        message(6, ROOM[RED], BOB, "red-canary is our picnic place"),
        message(7, ROOM[BLUE], OTHER_ALICE, "blue-canary is the quiz answer"),
        message(8, DM[DORA], DORA, "dora-secret-canary is my address"),
        message(9, ROOM[RED], DORA, "dora-group-canary says hello"),
        message(10, ROOM[RED], ALICE, "This answers something that is gone", reply_to_message_id="8888"),
        message(11, DM[ALICE], ALICE, "I hate coriander, or maybe not"),
        *memory(1, 1, "I collect tangerine stamps", "person", canonical_subject_person_id=ALICE),
        *memory(2, 3, "I live in Oslo", "person", canonical_subject_person_id=ALICE, status="superseded"),
        *memory(3, 4, "I live in Bergen now", "person", canonical_subject_person_id=ALICE, supersedes_id=2),
        *memory(4, 11, "I hate coriander", "person", canonical_subject_person_id=ALICE, status="invalidated",
                invalidated_reason="retracted"),
        *memory(5, 1, "Alice showed me her tangerine stamps", "self", said="I collect tangerine stamps",
                kind="episode", title="Stamps", visibility_type="private", canonical_visibility_person_id=ALICE),
        *memory(6, 5, "bob-private-canary is my plan", "self", visibility_type="private",
                canonical_visibility_person_id=BOB),
        *memory(7, 6, "red-canary is our picnic place", "group", canonical_subject_space_id=RED),
        *memory(8, 7, "blue-canary is the quiz answer", "group", canonical_subject_space_id=BLUE),
        *memory(9, 8, "dora-secret-canary is my address", "person", canonical_subject_person_id=DORA),
        ("memory_episode_indexes", {"id": 1, "owner_kind": "private", "owner_person_id": ALICE,
                                    "recent_fact_ids_json": "[5]", "memorable_json": "[]"}),
        ("character_profile", {"id": uid(90), "singleton": 1, "slug": "yuki", "display_name": "Mio"}),
        # Paid for and never heard back, with a reply of its own still on the way.
        ("runtime_work", {"id": "paid", "conversation_id": DM[ALICE], "source_key": "event:11", "state": "running"}),
        ("runtime_work_journal", {"work_id": "paid", "chain_id": "paid", "phase": "dispatched",
                                  "payload_json": "{\"text\":\"journal-canary\"}"}),
        ("runtime_delivery_intents", {"id": "reply", "work_id": "paid", "kind": "reply", "state": "unknown"}),
        ("memory_dream_runs", {"id": 1, "public_id": "night", "mode": "incremental", "status": "cancelled",
                               "scheduled_slot": "2026-05-01:04"}),
        ("automations", {"id": 1, "creator_kind": "person", "creator_user_id": "200", "bot_user_id": "100",
                         "status": "active", "canonical_creator_person_id": ALICE, "canonical_presence_id": BOT,
                         "canonical_conversation_id": DM[ALICE], "source_event_id": 1, "run_count": 2,
                         "next_run_at": "2026-05-02 09:00:00.000000", "created_from_message_id": "9001"}),
        ("automation_versions", {"id": 1, "automation_id": 1, "version": 1, "canonical_presence_id": BOT,
                                 "authority_snapshot_json": json.dumps(scene(ALICE)), "script_json": json.dumps(
            {"version": 1, "goal": "water the plants", "name": "Plants", "timezone": "Asia/Shanghai",
             "trigger": {"type": "daily", "hour": 9, "minute": 0}})}),
    )
    return source


class Live(Deployment):
    """A deployment whose Python database is one of these, and its Host afterwards."""

    def __init__(self, ctx, name, source, model=None):
        super().__init__(ctx, name, source.path, tables="")
        self.source, source.path = source, self.database
        if model is not None:
            self.environment["LLM_BASE_URL"] = model.url.removesuffix("/chat/completions")
        self.environment["ONEBOT_ACCESS_TOKEN"] = KEY
        self.svc, self.model, self.mid = Service(ctx, self.data), model, 50000

    def rows(self, sql, *args):
        with closing(sqlite3.connect((self.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def report(self, name):
        """Upgrade, and the live part of its report."""
        code, output, errors = self.upgrade()
        self.ctx.equal(name, (code, errors), (0, ""))
        return json.loads(output)["live"]["tables"]

    def host(self):
        """The settings of the Host, on a free port. Its container starts it on Compose's."""
        settings = self.data / "yuki.toml"
        text = settings.read_text(encoding="utf-8")
        settings.write_text(text.replace("0.0.0.0:8080", "127.0.0.1:0"), encoding="utf-8")
        return self.svc.running(environment={**self.environment, "MODEL_PROFILES_FILE": str(self.converted)})

    def packet(self, text, who, group=None):
        self.mid += 1
        parts = [{"type": "text", "data": {"text": text}}]
        if group:
            parts.insert(0, {"type": "at", "data": {"qq": "100"}})
        packet = {"post_type": "message", "self_id": 100, "message_type": "group" if group else "private",
                  "user_id": int(NUMBER[who]), "message_id": self.mid, "time": int(time.time()),
                  "sender": {"nickname": NAMES[who]}, "message": parts}
        if group:
            packet["group_id"] = int(GROUP[group])
        return packet

    def asks(self, peer, text, who, group=None, tool="search_memory", sent_as=None, **arguments):
        """One turn that looks through every memory it may read, or what another tool finds: its first request, and
        what the tool showed. `sent_as` has fields of the packet to replace."""
        peer.send({**self.packet(text, who, group), **(sent_as or {})})
        raw, answer = self.model.receive(timeout=20)
        reply(answer, calls=[call("look", tool, arguments or {"limit": 100})])
        shown, answer = self.model.receive(timeout=20)
        found = next(m["content"] for m in json.loads(shown)["messages"] if m.get("tool_call_id") == "look")
        reply(answer, calls=[call("say", "send", {"text": "understood"})])
        action = "send_group_msg" if group else "send_private_msg"
        sent = expect(peer, action)
        ack(peer, sent, {"message_id": 90000 + self.mid})
        self.ctx.check(f"the turn of {text!r} answers in its own conversation",
                       "understood" in plain_text(sent["params"]["message"]))
        reply(self.model.receive(timeout=20)[1])
        return json.dumps(json.loads(raw)["messages"], ensure_ascii=False), found

    def silent(self, name):
        try:
            raw = self.model.receive(timeout=2)[0]
        except queue.Empty:
            self.ctx.check(name, True)
        else:
            self.ctx.equal(name, raw[:400], "")


COUNTS = {name: f"SELECT count(*) FROM {name}" for name in (
    "persons", "accounts", "assignments", "contact_spaces", "entries", "events", "memory_facts", "memory_versions",
    "memory_evidence", "schedules", "social_outbound")}


def taken_over(ctx, live):
    """The first upgrade, before any Host has run."""
    before = live.database.read_bytes()
    tables = live.report("a deployment with people and memories is taken over without giving them up")
    ctx.equal("the Python database is byte for byte what it was", live.database.read_bytes(), before)
    ctx.equal("a merged person is still the same person, and a leftover number is nobody", (
        live.rows("SELECT id,name,current_root FROM persons WHERE id IN(?,?) ORDER BY id", ALICE, OTHER_ALICE),
        live.rows("SELECT count(*) FROM accounts WHERE native='209'"),
        tables["accounts"]["taken_over"]["left_out_belongs_to_nobody"]),
        ([(ALICE, "Alice", None), (OTHER_ALICE, "Alice on her phone", ALICE)], [(0,)], 1))
    ctx.equal("accounts keep their owner, their period and its start",
              live.rows("SELECT a.native,s.original_person,s.status,s.first_observed FROM assignments s "
                        "JOIN accounts a ON a.id=s.account_id WHERE s.id IN(?,?) ORDER BY a.native", BOT, PERIOD[BOB]),
              [("100", None, "active", 1777622400250), ("201", BOB, "active", 1777622400250)])
    ctx.equal("groups keep their number, name and switch",
              live.rows("SELECT c.name,g.native_group,g.stage,g.enabled FROM recovered_groups g JOIN contact_spaces c "
                        "ON c.space_key=json_array('qq','qq',g.native_group) ORDER BY g.native_group"),
              [("Red room", "700", BOT, 1), ("Blue room", "701", BOT, 1)])
    ctx.equal("every message keeps its number and time",
              live.rows("SELECT id,occurred_at FROM events ORDER BY id"),
              [(n, 1777622400250 + 60000 * n) for n in range(1, 12)])
    ctx.equal("a reply points at its message, and one without it is listed", (
        live.rows("SELECT event,target FROM event_reply_links WHERE state='linked'"),
        tables["chat_events"]["first"]["also_answers_a_message_that_is_not_there"]), ([(2, 1)], ["10"]))
    ctx.equal("memories keep their number and whether they still hold",
              live.rows("SELECT number,status,revision FROM memory_facts ORDER BY number"),
              [(1, "active", 1), (2, "retracted", 1), (3, "active", 1), (4, "retracted", 2), (5, "active", 1),
               (6, "active", 1), (7, "active", 1), (8, "active", 1), (9, "active", 1)])
    ctx.equal("a memory keeps the message and the words it rests on",
              live.rows("SELECT e.event,e.quote,e.author FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact "
                        "WHERE f.number=3"), [(4, "I live in Bergen now", ALICE)])
    idle = {"an extraction": "SELECT count(*) FROM extraction_events", "a model request": "SELECT count(*) FROM model_attempts",
            "a vector": "SELECT count(*) FROM embedding_requests",
            "an unread episode": "SELECT count(*) FROM memory_distill_pending",
            "a message to reflect on": "SELECT count(*) FROM events e WHERE e.entry_id IS NOT NULL AND NOT EXISTS("
                                       "SELECT 1 FROM memory_upkeep_taken t WHERE e.id>t.after AND e.id<=t.through)",
            "an unfinished execution": "SELECT count(*) FROM executions WHERE state<>'completed'",
            "an unanswered message": "SELECT count(*) FROM main_inputs WHERE consumed=0",
            "an unsent reply": "SELECT count(*) FROM operations WHERE state<>'confirmed'"}
    ctx.equal("being taken over queues nothing", {name: live.rows(sql)[0][0] for name, sql in idle.items()},
              dict.fromkeys(idle, 0))
    ctx.equal("a night the previous image used up is not run again",
              live.rows("SELECT kind,state FROM memory_upkeep_runs WHERE slot='2026-05-01:04'"), [("dream", "completed")])
    ctx.check("paid work whose outcome is unknown is named and not carried", tables["runtime_work_journal"]["reason"]
              and not any("journal-canary" in line for line in dump(live)))
    ctx.equal("a daily task goes on at a time still to come",
              live.rows("SELECT id,status,run_count,next_due>? FROM schedules", int(time.time() * 1000)), [(1, "active", 2, 1)])
    ctx.equal("a group's memories are for its members as Python had them",
              live.rows("SELECT person,space FROM memory_group_relations ORDER BY space,person"),
              [(who, f'["qq","qq","{group}"]') for who, group in ((ALICE, "700"), (BOB, "700"), (DORA, "700"), (ALICE, "701"))])
    ctx.equal("the history file keeps the states of old work and no word anybody wrote", (
        [row[0] for row in stored(live, "handoff.sqlite", "SELECT DISTINCT domain FROM history ORDER BY domain")],
        [text for text in dump(live, "handoff.sqlite") if "canary" in text or "stamps" in text]),
        (["runtime_delivery_intents", "runtime_work", "runtime_work_journal"], []))
    ctx.write("live-import-tables.json", tables)


def stored(live, name, sql):
    with closing(sqlite3.connect((live.data / name).as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql).fetchall()


def dump(live, name="core.sqlite"):
    with closing(sqlite3.connect((live.data / name).as_uri() + "?mode=ro", uri=True)) as db:
        return list(db.iterdump())


def traces(live):
    """The start of every stored row that still has Dora's name or words."""
    return [line[:120] for line in dump(live) if "canary" in line and "dora" in line.lower()]


RECEIPT = ".python-upgrade.json"
STORES = ("core.sqlite", "handoff.sqlite")


def again(ctx, live):
    """A run after a finished upgrade, one that was killed on its last step, and stores that are not the upgrade's."""
    whole, receipt = dump(live), (live.data / RECEIPT).read_bytes()
    counted = {name: live.rows(sql)[0][0] for name, sql in COUNTS.items()}

    def runs(name):
        code, output, errors = live.upgrade()
        ctx.equal(name, (code, errors, json.loads(output or "{}").get("replayed"), dump(live) == whole), (0, "", True, True))

    def refuses(name, *named):
        code, output, errors = live.upgrade()
        ctx.equal(name, (code, output, [text for text in (*named, "to start over") if text not in errors]), (1, "", []))

    runs("an upgrade of the same database again changes nothing")
    ctx.equal("taking the same database over twice adds nothing",
              {name: live.rows(sql)[0][0] for name, sql in COUNTS.items()}, counted)
    whole_receipt = json.loads(receipt)

    def killed(operation, record, moved=()):
        """A run that was killed after both stores were whole, with some of them moved and no receipt yet."""
        work = live.data / f"{WORK}{operation}"
        work.mkdir()
        (work / "operation.json").write_text(json.dumps({
            "operation": operation, "source_sha256": record["source_sha256"], "models": None, "receipt": record}))
        for store in moved:
            (live.data / store).rename(work / store)
        return work

    for name, placed in (("both stores were", STORES), ("only the second store was", STORES[:1])):
        (live.data / RECEIPT).unlink()
        killed(whole_receipt["operation"], whole_receipt, placed)
        runs(f"an upgrade killed when {name} still to be moved is finished")
        ctx.equal(f"nothing of it stays behind when {name} moved",
                  (json.loads((live.data / RECEIPT).read_bytes()), live.unfinished()), (whole_receipt, []))
    # Another run's record, beside stores and a receipt that are not its own.
    other = {**whole_receipt, "operation": "o" * 32}
    for name, beside in (("receipt", True), ("mark in the stores", False)):
        if not beside:
            (live.data / RECEIPT).unlink()
        work = killed(other["operation"], other, STORES[:0 if beside else 1])
        before = live.files()
        refuses(f"an unfinished upgrade with another {name} is refused", "nothing was moved", work.name)
        ctx.equal(f"no file moves when the {name} does not fit",
                  (live.files() == before, (work / STORES[0]).exists()), (True, not beside))
        if not beside:
            (work / STORES[0]).rename(live.data / STORES[0])
        shutil.rmtree(work)
        (live.data / RECEIPT).write_bytes(receipt)
    # The previous image wrote something after the run was killed.
    (live.data / RECEIPT).unlink()
    work = killed(whole_receipt["operation"], whole_receipt, STORES)
    original = live.database.read_bytes()
    live.source.write("UPDATE persons SET display_name='Renamed' WHERE display_name='Bob'")
    refuses("a killed upgrade is not finished from a database that has changed since", "nothing was moved", "has changed")
    ctx.equal("its stores stay where they were", [(work / store).exists() for store in STORES], [True, True])
    live.database.write_bytes(original)
    runs("with the database back it is finished")
    for store in STORES:
        kept = live.data / f"{store}.kept"
        (live.data / store).rename(kept)
        refuses(f"a receipt without {store} is not called complete", f"data/{store}", "is missing")
        ctx.equal(f"no {store} is made in its place", (live.data / store).exists(), False)
        kept.rename(live.data / store)
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        mark = db.execute("SELECT operation FROM upgrade_imports").fetchone()
        db.execute("UPDATE upgrade_imports SET operation='another'")
    refuses("the store of another upgrade is not called complete", "data/core.sqlite", "older one")
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        db.execute("UPDATE upgrade_imports SET operation=?", mark)

    with live.lock.open("rb") as running:
        fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, output, _ = live.upgrade()
        ctx.equal("a finished upgrade also waits for a Python Bot that runs again",
                  (code, json.loads(output)["status"]), (0, "waiting_for_the_python_bot_to_stop"))


def used(ctx, live):
    """The Host's first turns after the upgrade."""
    code, _, errors = live.start()
    ctx.equal("the container starts the upgraded Host", (code, errors), (0, ""))
    # The Host opens this store only now: its task's time has come since, and Dora has left the group since.
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        db.execute("UPDATE schedules SET next_due=1777800000000")
        db.execute("DELETE FROM upgrade_members WHERE person=?", (DORA,))
    due = f"SELECT status,next_due>{int(time.time() * 1000)},(SELECT opened IS NOT NULL FROM upgrade_imports) FROM schedules"
    running = live.host()

    def fails():
        """A start that opens the store and stops before anything runs: the persona's directory is not there."""
        return subprocess.run([live.binary, "--data", str(live.data), "run"], capture_output=True, timeout=30, env={
            **live.environment, "MODEL_PROFILES_FILE": str(live.converted), "SOUL_FILE": "/nowhere/SOUL.md"}).returncode

    ctx.equal("a first start that fails settles what fell due, and is not counted as the first",
              (fails() != 0, live.rows(due)), (True, [("active", 1, 0)]))
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        db.execute("UPDATE schedules SET next_due=1777800000000")
    with running as host, closing(Peer(host.address, "100", KEY, path=PATH)) as peer:
        live.silent("nothing is asked of a model because of an upgrade")
        ctx.equal("a time that came before the Host first opened the store is not caught up on", live.rows(
            "SELECT status,next_due>?,(SELECT count(*) FROM schedule_occurrences) FROM schedules",
            int(time.time() * 1000)), [("active", 1, 0)])
        packet = live.packet("I live in Oslo", ALICE)
        peer.send({**packet, "message_id": 9003, "time": 1777622400 + 180})
        live.silent("a message the previous image had is not answered when it comes again")
        peer.send({**{name: value for name, value in packet.items() if name != "time"}, "message_id": 9003})
        live.silent("nor when it comes again without its time")
        live.asks(peer, "the same number in another place", ALICE, RED, sent_as={"message_id": 9003, "time": 1777622400 + 180})
        with live.lock.open("rb") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held = True
            else:
                held = False
        ctx.check("the Host holds the lock a Python Bot would need", held)
        code, output, errors = live.upgrade()
        ctx.equal("an upgrade beside the Host says that the directory is in use, not that it is done",
                  (code, json.loads(output), errors), (0, {"status": "data_directory_busy"}, ""))
        prompt, found = live.asks(peer, "what do you know about me", ALICE)
        ctx.check("the first private turn has the earlier conversation in it",
                  "I collect tangerine stamps" in prompt and "Tangerine stamps, noted" in prompt)
        ctx.check("it finds her memories as they were corrected", all(text in found for text in (
            "I collect tangerine stamps", "I live in Bergen now", "Alice showed me her tangerine stamps")))
        ctx.check("it finds nothing that was replaced or retracted",
                  "I live in Oslo" not in found and "I hate coriander" not in found)
        ctx.check("it sees nothing of Bob's private conversation", "bob-private-canary" not in prompt + found)
        prompt, found = live.asks(peer, "where do we meet", BOB, RED)
        ctx.check("a group's turn has the group's messages and memories",
                  "red-canary" in prompt and "red-canary" in found)
        ctx.check("a group's turn sees no private memory and no other conversation",
                  not any(text in prompt + found for text in
                          ("bob-private-canary", "blue-canary", "Alice showed me her tangerine stamps")))
        for who, reads in ((ALICE, True), (DORA, False)):
            shown = live.asks(peer, "look it up", who, tool="query_chat_history", view="search", keyword="picnic")[1]
            ctx.equal(f"the history of a group is {'open' if reads else 'closed'} to somebody who "
                      f"{'is in it' if reads else 'once wrote there and has left'}", "red-canary is our" in shown, reads)
        live.svc.command("operator", "privacy", "forget", "forget-dora", DORA, name="somebody taken over is forgotten")
        until = time.monotonic() + 12
        while traces(live) and time.monotonic() < until:
            time.sleep(0.2)
    ctx.equal("nothing a forgotten person said or was called is left", traces(live), [])
    kept = live.rows("SELECT status,next_due FROM schedules")
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        db.execute("UPDATE schedules SET next_due=1777800000000")
    ctx.equal("what falls due after the Host has run once is not dropped by a later start",
              (fails() != 0, live.rows(due)), (True, [("active", 0, 1)]))
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        db.execute("UPDATE schedules SET next_due=?", (kept[0][1],))


def changed(ctx, live, original):
    """The previous image ran again after the upgrade. Its database is not merged; there are two ways out."""
    kept = live.rows("SELECT id,source_key FROM events WHERE id>11 ORDER BY id")
    ctx.check("the Host has written messages of its own", len(kept) >= 2)
    with live.lock.open("rb") as running:
        fcntl.flock(running, fcntl.LOCK_EX | fcntl.LOCK_NB)
        done = subprocess.run([live.binary, "--data", str(live.data), "migrate"], env=live.environment,
                              capture_output=True, text=True, timeout=30)
        ctx.equal("no Host starts beside a running Python Bot", (done.returncode, "still runs" in done.stderr), (1, True))
    live.source.write(message(12, DM[BOB], BOB, "Written in the old version"),
                      "UPDATE memory_facts SET content='changed-canary' WHERE id=1")
    whole, before = dump(live), live.files()
    code, output, errors = live.upgrade()
    ctx.equal("a database that changed since it was taken over is refused with both ways out",
              (code, output, [text for text in ("data/yuki.db has changed", "Put the data/yuki.db back", "data/core.sqlite",
                                                "data/handoff.sqlite", RECEIPT) if text not in errors]), (1, "", []))
    ctx.check("the refusal changes nothing and repeats no word",
              dump(live) == whole and live.files() == before and "canary" not in errors)
    done = subprocess.run([live.binary, "--data", str(live.data), "migrate"], env=live.environment,
                          capture_output=True, text=True, timeout=30)
    ctx.equal("no Host starts beside it either", (done.returncode, "yuki-core upgrade" in done.stderr), (1, True))

    newer = live.database.read_bytes()
    live.database.write_bytes(original)
    code, output, errors = live.upgrade()
    ctx.equal("the first way out: with the old database back the upgrade is complete again",
              (code, errors, json.loads(output)["status"], dump(live) == whole), (0, "", "complete", True))

    live.database.write_bytes(newer)
    aside = ctx.working / "moved-away"
    aside.mkdir()
    for path in [*live.data.glob("core.sqlite*"), live.data / "handoff.sqlite", live.data / RECEIPT]:
        path.rename(aside / path.name)
    (live.data / "core.sqlite-wal").write_bytes(b"left of the store that was moved away")
    code, output, errors = live.upgrade()
    ctx.equal("a WAL left of the store that was moved away is never read into the new one",
              (code, output, "data/core.sqlite-wal" in errors), (1, "", True))
    (live.data / "core.sqlite-wal").unlink()
    live.report("the second way out: without the stores the changed database is taken over")
    ctx.equal("that is a new start from the changed database", (
        live.rows("SELECT id FROM events ORDER BY id DESC LIMIT 1"),
        live.rows("SELECT v.body FROM memory_versions v JOIN memory_facts f ON f.id=v.fact WHERE f.number=1")),
        ([(12,)], [("changed-canary",)]))


SHARED = uid(27), uid(28)
GONE = "[已删除用户]"  # what upstream leaves of somebody who was forgotten


def recall(event, where, target, **columns):
    """What upstream keeps of a message Yuki took back: a digest with the message's number in it."""
    kind = "space" if where in ROOM.values() else "person"
    text = json.dumps({"action": "recall_own_message", "target": {"kind": kind, "id": target},
                       "payload": {"event_id": event}, "source_conversation_id": where}, sort_keys=True, separators=(",", ":"))
    return ("social_operation_receipts", {
        "id": uid(2000 + event), "source_turn_id": "turn", "tool_call_id": f"call-{event}", "source_conversation_id": where,
        "action": "recall_own_message", "payload_hash": hashlib.sha256(text.encode()).hexdigest(), "target_kind": kind,
        "target_id": target, "presence_id": BOT, "status": "succeeded", "created_at": moment(event + 1), **columns})


def task(number, trigger, due, authority=True, **columns):
    allowed = {"authority_snapshot_json": json.dumps(scene(ALICE)), "canonical_presence_id": BOT} if authority else {}
    return [("automations", {"id": number, "creator_kind": "person", "creator_user_id": "200", "bot_user_id": "100",
                             "status": "active", "canonical_creator_person_id": ALICE, "canonical_presence_id": BOT,
                             "canonical_conversation_id": DM[ALICE], "source_event_id": 1, "run_count": 0,
                             "next_run_at": due, "created_from_message_id": "9001", **columns}),
            ("automation_versions", {"id": number, "automation_id": number, "version": 1, **allowed,
                                     "script_json": json.dumps(
                {"version": 1, "goal": f"task {number}", "timezone": "Asia/Shanghai", "trigger": trigger})})]


def left_behind(ctx):
    """One row for every reason to stay behind, each with a word that must be nowhere afterwards."""
    daily, due = {"type": "daily", "hour": 9, "minute": 0}, "2099-05-02 01:00:00.000000"
    source = lived_in(ctx, ctx.working / "left-behind.db")
    at = [{"type": "at", "data": {"qq": "300"}}]
    snapshot = [{"type": "mention", "data": {"kind": "person", "display_name": "Bob", "person_id": BOB,
                                             "account_id": uid(78), "assignment_id": SHARED[0], "text_start": 0,
                                             "text_end": 4, "source": at[0]}}]
    recording = [{"type": "record", "data": {"file": "voice"}}]
    rests = {"canonical_subject_person_id": ALICE}
    tool = {"event_id": None, "relation": "confirmation", "excerpt": "tool", "authority": "self_report", "confidence": 0.9}

    def told(text, *numbers):
        return json.dumps([{"text": text, "fact_ids": numbers, "section": "facts"}])

    label = [{"type": "mention", "data": {"kind": "person", "display_name": "Label-canary", "person_id": GONE,
                                          "text_start": 0, "text_end": 13, "source": {"type": "at", "data": {"qq": GONE}}}},
             {"type": "text", "data": {"text": " moved out"}}]
    reply_only = [{"type": "reply", "data": {"id": "9022"}}, {"type": "text", "data": {"text": "To whatever that was"}}]
    source.write(
        # Taken back, and what was made from it.
        message(19, DM[ALICE], ALICE, "The first with this number", native_message_id="9020"),
        message(20, DM[ALICE], None, "recalled-canary", native_message_id="9020", caused_by_event_id=1),
        recall(20, DM[ALICE], ALICE),
        message(21, DM[ALICE], ALICE, "What did you just say", reply_to_event_id=20, reply_to_message_id="9020"),
        *memory(20, 20, "recalled-memory-canary", "person", **rests),
        # Yuki's answers to it that name no other cause, by its id and by nothing but its number.
        message(31, DM[ALICE], None, "answer-canary", reply_to_event_id=20),
        message(32, DM[ALICE], None, "numbered-canary", reply_to_message_id="9020"),
        # A forget took the number of the message this one answers, and left it in a segment.
        message(33, ROOM[RED], ALICE, "To whatever that was", segments_json=json.dumps(reply_only)),
        # A forget took who was mentioned, and left the name.
        message(34, ROOM[RED], ALICE, "@Label-canary moved out", segments_json=json.dumps(label)),
        *memory(25, 34, "label-canary has moved", "person", said="@Label-canary moved out", **rests),
        # Nothing proves that its words are not about whoever was taken out.
        *memory(28, 34, "loose-canary", "person", said="", **rests),
        # Expired, though nobody has marked it, and one that quotes what the message does not say.
        *memory(26, 1, "expired-canary", "person", said="I collect tangerine stamps",
                valid_until="2026-05-01 09:00:00.000000", **rests),
        *memory(27, 1, "I collect a lot", "person", said="quote-canary", **rests),
        # Withdrawn, and under review.
        *memory(21, 11, "withdrawn-canary", "person", title="withdrawn-title-canary", category="withdrawn-category-canary",
                status="invalidated", invalidated_reason="retracted", **rests),
        *memory(22, 1, "review-canary", "person", review_state="quarantined", **rests),
        # Made by a tool, from a message that came and from one that did not.
        ("memory_tool_receipts", {"id": 1, "trigger_event_id": 1, "success": 1, "canonical_person_id": ALICE, "source_event_ids_json": "[6]"}),
        ("memory_tool_receipts", {"id": 2, "trigger_event_id": 1, "success": 1, "canonical_person_id": ALICE, "source_event_ids_json": "[1,20]"}),
        *memory(23, 1, "Red picnic from a tool", "person", **rests)[:1],
        ("memory_evidence", {"id": 23, "fact_id": 23, "tool_receipt_id": 1, **tool}),
        *memory(24, 1, "tool-canary", "person", **rests)[:1],
        ("memory_evidence", {"id": 24, "fact_id": 24, "tool_receipt_id": 2, **tool}),
        # A line of a profile that cited the withdrawn one, and the reason that still repeats it.
        ("memory_profiles", {"id": 1, "person_id": ALICE, "audience": "private", "current_version": 2}),
        ("memory_profile_versions", {"id": 1, "profile_id": 1, "version": 1, "source": "dream", "reason": "first",
                                     "topics_json": "[]", "entries_json": told("Collects stamps", 1)}),
        ("memory_profile_versions", {"id": 2, "profile_id": 1, "version": 2, "source": "dream", "reason": "reason-canary",
                                     "topics_json": "[]", "entries_json": told("line-canary", 21)}),
        # A recording somebody answered.
        message(22, ROOM[RED], BOB, "", segments_json=json.dumps(recording)),
        message(23, ROOM[RED], ALICE, "I heard it", reply_to_event_id=22, reply_to_message_id="9022",
                audio_transcript=json.dumps([{"source": "reply", "segment_index": 0, "text": "Bob's own voice"},
                                             {"source": "current", "segment_index": 0, "text": "stray-voice-canary"}])),
        # One account, Bob's until minute 25 and Dora's from then on.
        ("accounts", {"id": uid(78), "platform": "qq", "external_account_id": "300"}),
        *[("account_assignments", {"id": SHARED[n], "account_id": uid(78), "kind": "person", "person_id": who,
                                   "started_at": moment(n * 25), "first_seen_at": moment(n * 25), **rest})
          for n, (who, rest) in enumerate(((BOB, {"status": "ended", "ended_at": moment(25)}), (DORA, {"status": "active"})))],
        message(24, ROOM[RED], BOB, "From the other phone", sender_user_id="300"),
        message(26, ROOM[RED], ALICE, "@300", segments_json=json.dumps(at)),
        message(27, ROOM[RED], ALICE, "@Bob", segments_json=json.dumps(snapshot)),
        # Erin wrote in the group once and is in it no longer.
        *person(ERIN, 75), message(28, ROOM[RED], ERIN, "Bye"),
        # The platform used a number again, and another Bot of Yuki's heard something in this Bot's chat.
        message(29, DM[ALICE], ALICE, "Another one with the third's number", native_message_id="9003"),
        ("accounts", {"id": uid(77), "platform": "qq", "external_account_id": "101"}),
        ("account_assignments", {"id": uid(29), "account_id": uid(77), "kind": "yuki", "status": "active"}),
        message(30, DM[ALICE], ALICE, "other-bot-canary", ingress_presence_id=uid(29)),
        # The same message, as another Bot heard it.
        message(35, ROOM[RED], BOB, "red-canary is our picnic place", native_message_id="7777", canonical_event_id=uid(1006),
                ingress_presence_id=uid(29), bot_user_id="101", suppression_status="duplicate",
                utterance_fingerprint="same"),
        *task(2, {"type": "once", "local_datetime": "2026-05-02T09:00:00+08:00"}, "2026-05-02 01:00:00.000000"),
        *task(3, {"type": "once", "local_datetime": "2099-05-02T09:00:00+08:00"}, due),
        ("automation_runs", {"id": 3, "automation_id": 3, "scheduled_for": due, "status": "running", "idempotency_key": "3"}),
        *task(4, daily, due, run_count=1, max_runs=2),
        *task(5, daily, due, authority=False),
        ("automation_runs", {"id": 4, "automation_id": 4, "scheduled_for": due, "status": "running", "idempotency_key": "4"}),
        ("skills", {"id": 5, "name": "weekly-report", "status": "active", "version": 2, "teacher_person_id": ALICE}),
        ("skill_versions", {"id": 1, "skill_id": 5, "version": 1, "purpose": "Report", "body": "skill-version-canary",
                            "author_person_id": ALICE, "source_event_id": 20}),
        ("skill_versions", {"id": 2, "skill_id": 5, "version": 2, "purpose": "Report", "body": "List what was done",
                            "author_person_id": ALICE, "source_event_id": 1}),
        ("skills", {"id": 2, "name": "gone", "status": "active", "version": 1, "teacher_person_id": ALICE}),
        ("skill_versions", {"id": 3, "skill_id": 2, "version": 1, "purpose": "Gone", "body": "skill-canary",
                            "author_person_id": ALICE, "source_event_id": 20}),
        # What the watchdog had told, was telling, and had still to tell; and a Work that stays behind.
        *[("proactive_turns", {"id": uid(3000 + number), "source_kind": "watchdog", "person_id": who, "state": state,
                               "attempts": tries, "created": 1777600000.5, "started": begun, "updated": 1777600001.0})
          for number, who, state, tries, begun in (
              (1, OTHER_ALICE, "finished", 1, 1777600000.75), (2, ALICE, "running", 1, 1777600002.0),
              (3, ALICE, "pending", 0, None), (4, ALICE, "pending", 0, None))],
        *[("watchdog_issues", {"person_id": who, "issue_key": key, "opened": 1777600000.25, "turn_id": uid(3000 + turn),
                               "facts_json": json.dumps(facts)})
          for who, key, turn, facts in (
              (OTHER_ALICE, "automation:5", 1, {"automation_id": 5, "run_id": 77}),
              (ALICE, "automation:5", 3, {"automation_id": 5}),
              (ALICE, "loop_stopped:media", 2, {"loop": "media"}),
              (ALICE, "component:memory_dream:failed", 3, {"component": "memory_dream"}),
              (ALICE, "automation:40", 3, {"automation_id": 40}),
              (ALICE, "work_failed:paid:3", 4, {"work_id": "paid"}))],
        f"DELETE FROM space_binding_ingest_routes WHERE space_binding_id='{BLUE_ADDRESS}'")
    # Numbers that were given out and are not there any more.
    source.write(message(40, DM[BOB], BOB, "deleted"), *memory(40, 5, "deleted", "person", canonical_subject_person_id=BOB),
                 *task(40, daily, due))
    source.write("DELETE FROM memory_facts WHERE id=40", "DELETE FROM automation_versions WHERE automation_id=40",
                 "DELETE FROM automations WHERE id=40", "DELETE FROM chat_events WHERE id=40",
                 "INSERT INTO memory_dream_runs(%s) SELECT %s FROM memory_dream_runs WHERE id=1" % dream_copy(source))
    arguments = as_history(ctx, source)
    live = Live(ctx, "upgrade-left-behind", source)
    live.interrupted()
    code, output, errors = live.upgrade()
    ctx.equal("an upgrade that was killed while it read starts again", (code, errors), (0, ""))
    report, receipt = json.loads(output)["live"]["tables"], (live.data / RECEIPT).read_text()

    gone = ("recalled-canary", "recalled-memory-canary", "withdrawn-canary", "withdrawn-title-canary",
            "withdrawn-category-canary", "review-canary", "tool-canary", "reason-canary", "line-canary",
            "stray-voice-canary", "skill-version-canary", "skill-canary", "other-bot-canary", "answer-canary",
            "numbered-canary", "Label-canary", "label-canary", "expired-canary", "loose-canary", "quote-canary")
    stores = [line for name in STORES for line in dump(live, name)]
    ctx.equal("nothing that stays behind is in a stored row or the output",
              [word for word in gone if any(word in text for text in (*stores, output, receipt))], [])
    before = live.files()
    done = subprocess.run([live.binary, "--data", str(live.data), *arguments], env=live.environment, capture_output=True,
                          text=True, timeout=30)
    ctx.equal("no older history is imported beside people and chats that were taken over",
              (done.returncode, "taken over from a Python Yuki" in done.stderr, live.files() == before), (1, True, True))
    ctx.equal("a message Yuki took back stays behind and is listed",
              (live.rows("SELECT count(*) FROM events WHERE id=20"), report["chat_events"]["first"]["left_out_taken_back"]),
              ([(0,)], ["20"]))
    ctx.equal("memories whose sources are not all here, or that were under review, are listed", (
        report["memory_facts"]["first"]["left_out_a_source_is_not_here"],
        report["memory_facts"]["first"]["left_out_under_review_there"]), (["20", "24"], ["22"]))
    ctx.equal("a withdrawn memory keeps no word in any version", live.rows(
        "SELECT f.status,f.title,v.revision,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id "
        "WHERE f.number=21 ORDER BY v.revision"), [("retracted", None, 1, None), ("retracted", None, 2, None)])
    ctx.equal("a tool's memory leaves with every message it was made from", live.rows(
        "SELECT d.event FROM main_dependencies d JOIN memory_facts f ON f.created_execution=d.execution "
        "WHERE f.number=23 ORDER BY d.event"), [(1,), (6,)])
    ctx.equal("a profile loses the line and every reason from there on", live.rows(
        "SELECT version,json_array_length(entries),reason FROM memory_profile_versions ORDER BY version"),
        [(1, 1, "first"), (2, 0, "python-upgrade")])
    ctx.equal("what was heard belongs to the recording, not to its answer",
              live.rows("SELECT source,segment,text FROM history_transcripts"), [(22, 0, "Bob's own voice")])
    ctx.equal("an answer never moves to another message with the same number",
              live.rows("SELECT target,state FROM event_reply_links WHERE event=21"), [(None, "external")])
    ctx.equal("two messages with one number stay two",
              live.rows("SELECT id,source_key FROM events WHERE id IN(3,29) ORDER BY id"), [(3, "9003"), (29, "python:29")])
    ctx.equal("a message another Bot heard is not put into this Bot's chat",
              report["chat_events"]["first"]["left_out_its_bot_is_not_proven"], ["30"])
    ctx.equal("a message belongs to whoever had the account then",
              live.rows("SELECT raw_actor,actor_stage FROM events WHERE id=24"), [(BOB, SHARED[0])])
    ctx.equal("a mention names who was meant then, by its own record first", live.rows(
        "SELECT json_extract(mentions,'$[0].original'),json_extract(mentions,'$[0].assignment') FROM events "
        "WHERE id IN(26,27) ORDER BY id"), [(DORA, SHARED[1]), (BOB, SHARED[0])])
    ctx.equal("an old message in a group makes nobody a member",
              live.rows("SELECT space FROM memory_group_relations WHERE person=?", ERIN), [])
    ctx.equal("single tasks that are past or began are over, and a run that began counts",
              live.rows("SELECT id,status,next_due,run_count FROM schedules WHERE id>1 ORDER BY id"),
              [(2, "failed", None, 0), (3, "failed", None, 1), (4, "completed", None, 2), (5, "blocked", None, 0)])
    ctx.equal("what the watchdog told, or was telling, is not told again, and what it had to tell still is", live.rows(
        "SELECT i.issue_key,i.person,i.opened,json_extract(i.facts,'$.run_id'),t.state,t.reason,t.attempts "
        "FROM watchdog_issues i JOIN proactive_turns t ON t.id=i.turn ORDER BY i.issue_key"), [
            ("automation:5", ALICE, 1777600000250, None, "finished", None, 1),
            ("component:memory_dream:failed", ALICE, 1777600000250, None, "pending", None, 0),
            ("loop_stopped:media", ALICE, 1777600000250, None, "unknown", "delivery_unknown", 1)])
    ctx.equal("an issue of a Work or a task that stays behind stays behind too, and so does its turn", (
        report["watchdog_issues"]["first"], report["proactive_turns"]["first"],
        live.rows("SELECT count(*) FROM proactive_turns")), ({
            "left_out_its_work_is_not_here": ["work_failed:paid:3"], "left_out_its_task_is_not_here": ["automation:40"],
            "left_out_the_same_person_has_it": ["automation:5"]}, {
            "also_was_under_way_and_is_not_repeated": [uid(3002)], "left_out_it_has_nothing_to_tell": [uid(3004)]}, [(3,)]))
    ctx.equal("a task whose authority nobody wrote down is stopped and named",
              report["automations"]["first"]["also_stopped_nothing_proves_its_authority"], ["5"])
    ctx.equal("Yuki's answers to a message that stays behind stay behind, however they name it",
              report["chat_events"]["first"]["left_out_answers_one_that_stays_behind"], ["31", "32"])
    ctx.equal("a number left in a segment links nothing",
              live.rows("SELECT target,state FROM event_reply_links WHERE event=33"), [(None, "external")])
    ctx.equal("somebody who was forgotten is out of the message they were mentioned in", live.rows(
        "SELECT json_extract(envelope,'$.text'),json_extract(mentions,'$[0].original') FROM events WHERE id=34"),
        [(f"@{GONE} moved out", None)])
    ctx.equal("a memory that expired, or may have words of somebody who was forgotten, keeps its number and no word", live.rows(
        "SELECT f.number,f.status,max(v.body),(SELECT count(*) FROM memory_evidence e WHERE e.fact=f.id) FROM memory_facts f "
        "JOIN memory_versions v ON v.fact=f.id WHERE f.number IN(25,26,28) GROUP BY f.number ORDER BY f.number"),
        [(number, "retracted", None, 0) for number in (25, 26, 28)])
    ctx.equal("a quotation that is not in the message costs the quotation and not the memory", live.rows(
        "SELECT f.status,v.body,e.event,e.quote FROM memory_facts f JOIN memory_versions v ON v.fact=f.id "
        "JOIN memory_evidence e ON e.fact=f.id WHERE f.number=27"), [("active", "I collect a lot", 1, None)])
    ctx.equal("the report tells lost quotations from words that were kept back", (
        report["memory_facts"]["first"]["also_lost_a_quotation_no_message_has"],
        report["memory_facts"]["taken_over"]["also_kept_no_word_its_quotation_left_with_somebody_forgotten"]), (["27"], 2))
    ctx.equal("what a tool told was learnt where it was asked, not where it read", live.rows(
        "SELECT e.entry,e.author FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE f.number=23"),
        [(DM[ALICE], ALICE)])
    ctx.equal("every number a Bot had for a message is known, whether the message came or not", live.rows(
        "SELECT receiver,native,event FROM upgrade_keys WHERE native IN('9020','7777') ORDER BY native,event"),
        [(uid(29), "7777", 6), (BOT, "9020", 19), (BOT, "9020", 20)])
    ctx.equal("a skill keeps its number", live.rows("SELECT id FROM skills"), [(5,)])
    ctx.equal("every version of a memory waits for an operator before a vector is bought", live.rows(
        "SELECT count(*) FROM memory_versions v WHERE NOT EXISTS(SELECT 1 FROM upgrade_vector_holds h "
        "WHERE h.fact=v.fact AND h.revision=v.revision)"), [(0,)])
    ctx.equal("a skill comes with the versions whose source is here, or not at all", live.rows(
        "SELECT s.name,v.version FROM skills s JOIN skill_versions v ON v.skill=s.id"), [("weekly-report", 2)])
    numbers = dict(live.rows("SELECT name,seq FROM sqlite_sequence WHERE name IN('events','memory_facts','schedules')"))
    ctx.equal("no number that was ever given out is given again", numbers,
              {"events": 40, "memory_facts": 40, "schedules": 40})
    ctx.equal("a report names a group by its internal id, and no account or group by its number", (
        report["space_bindings"]["first"]["switched_off_its_bot_is_unknown"],
        [number for number in (*NUMBER.values(), *GROUP.values(), "300") if f'"{number}"' in output + receipt]),
        ([BLUE_ADDRESS], []))


def as_history(ctx, source):
    """The same database, imported as history only by a Host of its own."""
    host = Service(ctx, ctx.working / "history-of-python")
    host.command("init", "--memory-mode", "lexical-only")
    snapshot = ctx.working / "history-source.db"
    snapshot.write_bytes(source.path.read_bytes())
    arguments = ("import-history", "--snapshot", str(snapshot), "--sha256",
                 hashlib.sha256(snapshot.read_bytes()).hexdigest(), "--watermark", "40")
    host.command(*arguments, name="a database is imported as history")
    with closing(sqlite3.connect((host.data / "handoff.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        lines = list(db.iterdump())
    ctx.check("the history has what may be kept", any("I collect tangerine stamps" in line for line in lines))
    ctx.equal("history leaves out what was taken back, withdrawn, under review, expired or forgotten",
              [word for word in ("recalled-canary", "recalled-memory-canary", "withdrawn-canary", "review-canary",
                                 "answer-canary", "numbered-canary", "Label-canary", "label-canary", "expired-canary")
               if any(word in line for line in lines)], [])
    return arguments


def dream_copy(source):
    """The columns of a second Dream that had seen memory 40, and their values."""
    with closing(source.open()) as db:
        names = [row[0] for row in db.execute("SELECT name FROM pragma_table_info('memory_dream_runs')")]
    values = {"id": "2", "public_id": "'second'", "snapshot_max_fact_id": "40", "scheduled_slot": "NULL"}
    return ",".join(names), ",".join(values.get(name, name) for name in names)


def quoted(ctx):
    """Quotations as upstream took them: by the character's name, from a transcript, and none at all."""
    source = lived_in(ctx, ctx.working / "quoted.db")
    rests = {"canonical_subject_person_id": ALICE}
    mention = [{"type": "mention", "data": {"kind": "yuki", "display_name": "Yuki", "presence_id": BOT, "account_id": uid(70),
                                            "assignment_id": BOT, "text_start": 0, "text_end": 9,
                                            "source": {"type": "at", "data": {"qq": "100"}}}},
               {"type": "text", "data": {"text": " 记住我\n喜欢橘子"}}]
    source.write(
        message(12, DM[ALICE], ALICE, "[提及Agent] 记住我\n喜欢橘子", segments_json=json.dumps(mention)),
        message(13, DM[ALICE], ALICE, "[语音]", segments_json=json.dumps([{"type": "record", "data": {"file": "voice"}}]),
                audio_transcript=json.dumps([{"source": "current", "segment_index": 0, "text": "我也喜欢柚子"}])),
        *memory(10, 12, "Alice likes tangerines", "person", said="@Mio 记住我 喜欢橘子", **rests),
        *memory(11, 1, "Alice has many stamps", "person", said="", **rests),
        *memory(12, 13, "Alice likes pomelos", "person",
                said="[语音] [当前消息的语音转写（自动识别，可能有误）] 我也喜欢柚子", **rests))
    with Recorder() as model:
        live = Live(ctx, "upgrade-quoted", source, model)
        report = live.report("memories are taken over however upstream quoted them")
        ctx.equal("a quotation is kept as the message has it here, and one that is not there is none", live.rows(
            "SELECT f.number,e.event,e.quote FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact "
            "WHERE f.number IN(10,11,12) ORDER BY f.number"),
            [(10, 12, "[提及Agent] 记住我\n喜欢橘子"), (11, 1, None), (12, 13, "[语音]\n我也喜欢柚子")])
        ctx.equal("only the memory without a quotation is reported", (
            report["memory_facts"]["first"]["also_lost_a_quotation_no_message_has"]), ["11"])
        code, _, errors = live.start()
        ctx.equal("the container starts the Host over them", (code, errors), (0, ""))
        with live.host() as host, closing(Peer(host.address, "100", KEY, path=PATH)) as peer:
            found = live.asks(peer, "what do I like", ALICE)[1]
            ctx.equal("a search finds a memory with any of these quotations", [text for text in (
                "Alice likes tangerines", "Alice has many stamps", "Alice likes pomelos") if text not in found], [])
            for number, excerpts in ((10, ["[提及Agent] 记住我\n喜欢橘子"]), (11, []), (12, ["[语音]\n我也喜欢柚子"])):
                shown = json.loads(live.asks(peer, f"why do you know {number}", ALICE, fact_id=number)[1])
                text = json.dumps(shown, ensure_ascii=False)
                ctx.equal(f"memory {number} is read with the quotation it has and hides none",
                          ([row["excerpt"] for row in proofs(shown)], "evidence_hidden" in text), (excerpts, False))


def proofs(value):
    """The evidence of a memory, wherever in a tool's answer the memory is."""
    if isinstance(value, dict):
        if isinstance(value.get("evidence"), list):
            return value["evidence"]
        value = list(value.values())
    return next((found for item in value if (found := proofs(item)) is not None), None) if isinstance(value, list) else None


def named(name, start, who=GONE, **data):
    """A mention as upstream keeps it: of somebody who was forgotten, but for the name, unless `data` says who."""
    return {"type": "mention", "data": {"kind": "person", "display_name": name.lstrip("@"), "person_id": who,
                                        "text_start": start, "text_end": start + len(name),
                                        "source": {"type": "at", "data": {"qq": who}}, **data}}


def said(text):
    return {"type": "text", "data": {"text": text}}


def planned(number, event, where, bot=BOT, **changes):
    """A task Alice asked for in a conversation, and what upstream wrote down of it with some of it changed."""
    space = next((space for space, room in ROOM.items() if room == where), None)
    written = {**scene(ALICE), "canonical_conversation_id": where, "canonical_space_id": space,
               "current_group_id": GROUP.get(space), "canonical_presence_id": bot, **changes}
    first, second = task(number, {"type": "daily", "hour": 9, "minute": 0}, "2099-05-02 01:00:00.000000",
                         source_event_id=event, canonical_conversation_id=where, canonical_presence_id=bot)
    second[1].update(authority_snapshot_json=json.dumps({k: v for k, v in written.items() if v != "absent"}),
                     canonical_presence_id=bot)
    return [first, second]


def derived(ctx):
    """What was written from a message carries whoever was taken out of it, and what it says otherwise stays."""
    source = lived_in(ctx, ctx.working / "derived.db")
    fred, other, chat = "@Fred-canary", uid(29), uid(55)
    room, rests = ROOM[RED], {"canonical_subject_person_id": ALICE}
    tool = {"event_id": None, "relation": "confirmation", "authority": "self_report", "confidence": 0.9}

    def cites(*lines):
        return json.dumps([{"text": text, "fact_ids": [number], "section": "facts"} for text, number in lines])

    segments = lambda *parts: json.dumps(parts)
    source.write(
        ("accounts", {"id": uid(77), "platform": "qq", "external_account_id": "101"}),
        ("account_assignments", {"id": other, "account_id": uid(77), "kind": "yuki", "status": "active"}),
        # Yuki and Alice on another platform, whose mentions have no such number as QQ's.
        ("accounts", {"id": uid(60), "platform": "telegram", "external_account_id": "tg-yuki"}),
        ("account_assignments", {"id": uid(59), "account_id": uid(60), "kind": "yuki", "status": "active"}),
        ("accounts", {"id": uid(58), "platform": "telegram", "external_account_id": "tg-alice"}),
        ("account_assignments", {"id": uid(57), "account_id": uid(58), "kind": "person", "person_id": ALICE,
                                 "status": "active"}),
        *conversation(chat, 86, kind="private", person_id=ALICE, identity_binding_id=uid(57), entry_presence_id=uid(59)),
        # One number, Bob's until minute 25 and Dora's from then on.
        ("accounts", {"id": uid(78), "platform": "qq", "external_account_id": "300"}),
        *[("account_assignments", {"id": SHARED[n], "account_id": uid(78), "kind": "person", "person_id": who,
                                   "started_at": moment(n * 25), "first_seen_at": moment(n * 25), **rest})
          for n, (who, rest) in enumerate(((BOB, {"status": "ended", "ended_at": moment(25)}), (DORA, {"status": "active"})))],
        message(12, room, ALICE, f"{fred} moved out", segments_json=segments(named(fred, 0), said(" moved out"))),
        message(13, room, None, "So Fred-canary has left", caused_by_event_id=12, reply_to_event_id=12),
        message(14, room, ALICE, f"{fred} [voice]", segments_json=segments(
            named(fred, 0), {"type": "record", "data": {"file": "voice"}}), audio_transcript=json.dumps(
                [{"source": "current", "segment_index": 1, "text": "Fred-canary kept the lamp"}])),
        message(15, room, ALICE, f"red{fred}lamp", segments_json=segments(said("red"), named(fred, 3), said("lamp"))),
        # The second copy of a message, and Yuki's answers to it: by that copy, and by nothing but a number.
        message(16, room, BOB, "red-canary is our picnic place", native_message_id="7777", canonical_event_id=uid(1006),
                ingress_presence_id=other, bot_user_id="101", suppression_status="duplicate", utterance_fingerprint="same"),
        message(17, room, None, "A fine place", reply_to_event_id=16),
        message(18, room, None, "Bring a rug", reply_to_message_id="9006"),
        message(19, chat, ALICE, f"[提及Agent] hello {fred}", ingress_presence_id=uid(59), bot_user_id="tg-yuki",
                sender_user_id="tg-alice", segments_json=segments(
                    named("[提及Agent]", 0, None, kind="yuki", presence_id=uid(59), account_id=uid(60),
                          assignment_id=uid(59), source={"type": "mention", "data": {}}), said(" hello "), named(fred, 16))),
        # Sent before the number changed hands, and seen after.
        message(20, room, ALICE, "@300", segments_json=segments({"type": "at", "data": {"qq": "300"}}),
                observed_at=moment(30)),
        *memory(10, 12, "The flat is empty now", "person", said="moved out", **{**rests, "memory_key": "fred-canary-home",
                                                                              "category": "Fred-canary"}),
        *memory(11, 14, "The lamp is still there", "person", said="kept the lamp", **rests),
        ("memory_tool_receipts", {"id": 1, "trigger_event_id": 1, "success": 1, "canonical_person_id": ALICE,
                                  "source_event_ids_json": "[12]"}),
        *memory(12, 1, "cut-tool-canary", "person", **rests)[:1],
        ("memory_evidence", {"id": 12, "fact_id": 12, "tool_receipt_id": 1, "excerpt": "was there once", **tool}),
        *memory(13, 1, "Somebody moved", "person", **rests)[:1],
        ("memory_evidence", {"id": 13, "fact_id": 13, "tool_receipt_id": 1, "excerpt": "moved out", **tool}),
        *memory(14, 15, "joined-canary", "person", said="redlamp", **rests),
        *memory(15, 19, "Alice says hello", "person", said="@Mio hello", **rests),
        ("memory_profiles", {"id": 1, "person_id": ALICE, "audience": "private", "current_version": 1}),
        ("memory_profile_versions", {"id": 1, "profile_id": 1, "version": 1, "source": "dream", "reason": "first",
                                     "topics_json": "[]", "entries_json": cites(("Fred-canary left", 10), ("An empty flat", 10))}),
        ("memory_profiles", {"id": 2, "person_id": BOB, "audience": "private", "current_version": 1}),
        ("memory_profile_versions", {"id": 2, "profile_id": 2, "version": 1, "source": "dream",
                                     "reason": "because of Fred-canary", "topics_json": "[]",
                                     "entries_json": cites(("Knows the flat", 10))}),
        "UPDATE memory_episode_indexes SET memorable_json='[{\"fact_id\": 62}]'",
        *planned(2, 1, DM[ALICE]), *planned(4, 10, room), *planned(5, 10, room, bot=other),
        *planned(6, 10, room, current_group_id="absent"), *planned(7, 1, DM[ALICE], canonical_conversation_id="absent"),
        *planned(8, 12, room),
        "UPDATE automation_versions SET authority_snapshot_json='{}' WHERE automation_id=2",
        "UPDATE automation_versions SET script_json=replace(script_json,'task 8','ask Fred-canary') WHERE automation_id=8")
    live = Live(ctx, "upgrade-derived", source)
    report = live.report("what was written from messages is taken over with them")
    lines = [line for name in STORES for line in dump(live, name)]
    ctx.equal("no text that was made from a message names whoever was taken out of it",
              [line[:120] for line in lines if any(word in line.lower() for word in ("fred-canary", "cut-tool-canary",
                                                                                   "joined-canary"))], [])
    ctx.equal("an answer keeps its words but for the name", live.rows(
        "SELECT json_extract(envelope,'$.text') FROM events WHERE id=13"), [(f"So {GONE} has left",)])
    ctx.equal("a mention is out of a message that has words right beside it", live.rows(
        "SELECT json_extract(envelope,'$.text') FROM events WHERE id=15"), [(f"red@{GONE}lamp",)])
    ctx.equal("a transcript keeps its words but for the name", live.rows("SELECT source,text FROM history_transcripts"),
              [(14, f"{GONE} kept the lamp")])
    ctx.equal("a memory whose key and category named somebody keeps its text under a neutral key", live.rows(
        "SELECT f.status,f.fact_key,d.category,v.body FROM memory_facts f JOIN extract_fact_details d ON d.fact=f.id "
        "JOIN memory_versions v ON v.fact=f.id WHERE f.number=10"), [("active", "memory-10", None, "The flat is empty now")])
    ctx.equal("a tool's words are looked for in what the tool read, and words around a mention are not one quotation",
              live.rows("SELECT number,status FROM memory_facts WHERE number BETWEEN 11 AND 15 ORDER BY number"),
              [(11, "active"), (12, "retracted"), (13, "active"), (14, "retracted"), (15, "active")])
    ctx.equal("a quotation with Yuki's own mention is found on every platform", live.rows(
        "SELECT e.quote FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE f.number=15"), [("[提及Agent] hello",)])
    ctx.equal("a profile keeps the line that names nobody, and no reason that does", live.rows(
        "SELECT person,json_extract(entries,'$[0].text'),json_array_length(entries),reason FROM memory_profile_versions "
        "ORDER BY person"), [(ALICE, "An empty flat", 1, "python-upgrade"),
                              (BOB, "Knows the flat", 1, "python-upgrade")])
    ctx.equal("an answer leaves with the message it answers, however it names it", live.rows(
        "SELECT o.echo_event,d.event FROM social_outbound o JOIN main_dependencies d ON d.execution=o.namespace "
        "WHERE o.echo_event IN(17,18) ORDER BY o.echo_event"), [(17, 6), (18, 6)])
    ctx.equal("a number names whoever had it when the message was sent", live.rows(
        "SELECT json_extract(mentions,'$[0].original') FROM events WHERE id=20"), [(BOB,)])
    ctx.equal("a task runs only where its last version proves the conversation, the group and the Bot that was asked",
              live.rows("SELECT id,status FROM schedules WHERE id>1 ORDER BY id"),
              [(2, "blocked"), (4, "active"), (5, "blocked"), (6, "blocked"), (7, "blocked"), (8, "blocked")])
    ctx.equal("a task that names somebody who was forgotten keeps no word, and is listed", (
        live.rows("SELECT goal,name FROM schedule_versions WHERE schedule=8"),
        report["automations"]["first"]["also_named_somebody_who_was_forgotten"]), ([(None, None)], ["8"]))
    ctx.equal("a memory's number inside a document is not given again",
              live.rows("SELECT seq FROM sqlite_sequence WHERE name='memory_facts'"), [(62,)])


def family(ctx):
    """History without somebody who was forgotten under one of two ids."""
    source = lived_in(ctx, ctx.working / "family.db")
    source.write(message(12, ROOM[RED], BOB, "@Alice family-canary", segments_json=json.dumps(
        [named("@Alice", 0, OTHER_ALICE, assignment_id=PERIOD[OTHER_ALICE], account_id=uid(72)), said(" family-canary")])),
        message(13, ROOM[RED], BOB, "@Alice number-canary", segments_json=json.dumps(
            [{"type": "at", "data": {"qq": NUMBER[OTHER_ALICE]}}, said(" number-canary")])))
    host = Service(ctx, ctx.working / "history-of-a-family")
    host.command("init", "--memory-mode", "lexical-only")
    snapshot = ctx.working / "family-snapshot.db"
    snapshot.write_bytes(source.path.read_bytes())
    host.command("import-history", "--snapshot", str(snapshot), "--sha256", hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                 "--watermark", "13", "--forgotten", ALICE, name="a database is imported without somebody")
    with closing(sqlite3.connect((host.data / "handoff.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        lines = list(db.iterdump())
    ctx.equal("history leaves out what names a forgotten person under any id or number they had",
              [word for word in ("family-canary", "number-canary") if any(word in line for line in lines)], [])
    ctx.check("it keeps what names nobody", any("red-canary" in line for line in lines))


def broken_sources(ctx):
    source = lived_in(ctx, ctx.working / "circle.db")
    source.write(f"UPDATE persons SET merged_into_person_id='{OTHER_ALICE}' WHERE id='{ALICE}'")
    live = Live(ctx, "upgrade-circle", source)
    code, _, errors = live.upgrade()
    ctx.equal("people merged into each other stop the upgrade by name, not by a crash",
              (code, "merged into each other" in errors, "panicked" in errors, (live.data / "core.sqlite").exists()),
              (1, True, False, False))

    source = lived_in(ctx, ctx.working / "dangling.db")
    with closing(sqlite3.connect(source.path)) as db, db:
        db.execute("UPDATE memory_evidence SET event_id=77 WHERE id=1")
    live = Live(ctx, "upgrade-dangling", source)
    code, _, errors = live.upgrade()
    ctx.equal("a row that names one which is not there stops the upgrade by its table",
              (code, "memory_evidence 1" in errors, (live.data / "core.sqlite").exists()), (1, True, False))


def unproven(ctx):
    """Two Bots, and a conversation that names neither."""
    source = lived_in(ctx, ctx.working / "two-bots.db")
    source.write(
        ("accounts", {"id": uid(77), "platform": "qq", "external_account_id": "101"}),
        ("account_assignments", {"id": uid(26), "account_id": uid(77), "kind": "yuki", "status": "active"}),
        *person(ERIN, 75),
        *conversation(uid(54), 86, last=0, kind="private", person_id=ERIN, identity_binding_id=PERIOD[ERIN]))
    live = Live(ctx, "upgrade-two-bots", source)
    code, _, errors = live.upgrade()
    ctx.equal("a conversation neither of two Bots is proven for stops the upgrade and is named",
              (code, uid(54) in errors), (1, True))
    ctx.equal("a stopped upgrade takes nobody over", [name for name in STORES if (live.data / name).exists()], [])
    live.source.write("DELETE FROM canonical_conversations WHERE id='%s'" % uid(54),
                      "DELETE FROM conversation_legacy_aliases WHERE conversation_id='%s'" % uid(54))
    live.report("the upgrade goes on once the conversation is settled")
    ctx.equal("no Bot is chosen between two", live.rows("SELECT count(DISTINCT bot_stage) FROM entries "
                                                        "WHERE bot_stage IS NOT NULL"), [(1,)])


def oldest(ctx):
    """The first revision a deployment can be upgraded from."""
    live = Live(ctx, "upgrade-0157", lived_in(ctx, ctx.working / "oldest.db", "0157"))
    live.report("a database of the oldest supported revision is taken over")
    ctx.equal("it brings the same people, messages and memories",
              [live.rows(COUNTS[name])[0][0] for name in ("persons", "events", "memory_facts")], [4, 11, 9])


def scenes(ctx):
    source = lived_in(ctx, ctx.working / "lived-in.db")
    with Recorder() as model:
        live = Live(ctx, "upgrade-live", source, model)
        original = live.database.read_bytes()
        taken_over(ctx, live)
        again(ctx, live)
        used(ctx, live)
        changed(ctx, live, original)
    left_behind(ctx)
    quoted(ctx)
    derived(ctx)
    family(ctx)
    broken_sources(ctx)
    unproven(ctx)
    oldest(ctx)
