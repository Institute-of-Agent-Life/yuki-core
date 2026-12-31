"""A Python Yuki 4.2.1 deployment with people, groups, chats and memories in it, upgraded in place and then used by
the Host. The database has the schema upstream's own migrations leave (tests/fixtures/import/python-0187.sql)."""
import json
import queue
import shutil
import sqlite3
import time
from contextlib import closing

from tests.harness.adopted_bot import PATH, ack, expect, plain_text, prove
from tests.harness.compact import call, reply
from tests.harness.python_upgrade import Deployment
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
                                 "excerpt": said or text, "authority": "self_report", "confidence": 0.9})]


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
        ("automation_versions", {"id": 1, "automation_id": 1, "version": 1, "script_json": json.dumps(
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

    def asks(self, peer, text, who, group=None):
        """One turn that looks through every memory it may read: its first request, and what the search showed."""
        peer.send(self.packet(text, who, group))
        raw, answer = self.model.receive(timeout=20)
        reply(answer, calls=[call("look", "search_memory", {"limit": 100})])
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
            "a message to reflect on": "SELECT count(*) FROM events e LEFT JOIN memory_upkeep_cursors c ON c.entry=e.entry_id "
                                       "WHERE e.entry_id IS NOT NULL AND e.id>coalesce(c.through,0)",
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
    ctx.write("live-import-tables.json", tables)


def dump(live):
    with closing(sqlite3.connect((live.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return list(db.iterdump())


def traces(live):
    """The start of every stored row that still has Dora's name or words."""
    return [line[:120] for line in dump(live) if "canary" in line and "dora" in line.lower()]


def again(ctx, live):
    counted = {name: live.rows(sql)[0][0] for name, sql in COUNTS.items()}
    (live.data / ".python-upgrade.json").unlink()
    # The receipt is gone and the store is not: only the note of an unfinished upgrade allows this.
    (live.data / ".python-upgrade.begun").write_text('{"operation": "once-more", "store": true}')
    live.report("an upgrade that lost its receipt runs again")
    ctx.equal("taking the same database over twice adds nothing",
              {name: live.rows(sql)[0][0] for name, sql in COUNTS.items()}, counted)


def used(ctx, live):
    """The Host's first turns after the upgrade."""
    code, _, errors = live.start()
    ctx.equal("the container starts the upgraded Host", (code, errors), (0, ""))
    with live.host() as host, closing(Peer(host.address, "100", KEY, path=PATH)) as peer:
        live.silent("nothing is asked of a model because of an upgrade")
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
        live.svc.command("operator", "privacy", "forget", "forget-dora", DORA, name="somebody taken over is forgotten")
        until = time.monotonic() + 12
        while traces(live) and time.monotonic() < until:
            time.sleep(0.2)
    ctx.equal("nothing a forgotten person said or was called is left", traces(live), [])


def returned(ctx, live):
    """Back to the previous image, which goes on for a while, and then an upgrade again."""
    kept = live.rows("SELECT id,source_key FROM events WHERE id>11 ORDER BY id")
    ctx.check("the Host has written messages of its own", len(kept) >= 2)
    live.source.write(
        *person(ERIN, 75),
        message(12, DM[BOB], BOB, "Written in the old version"),
        message(13, DM[DORA], DORA, "dora-later-canary is new"),
        message(14, ROOM[RED], ERIN, "Erin joined later"),
        *memory(10, 12, "Written in the old version", "person", canonical_subject_person_id=BOB),
        "UPDATE memory_facts SET content='I collect lemon stamps',title='Lemons' WHERE id=1")
    tables = live.report("an upgrade after a return to the previous image succeeds")
    ctx.equal("only what is new is added", [tables[name]["taken_over"].get("added") for name in
                                            ("persons", "chat_events", "memory_facts")], [1, 2, 1])
    ctx.equal("what the Host wrote in between is still there",
              [row for row in live.rows("SELECT id,source_key FROM events WHERE id>11 ORDER BY id") if row in kept], kept)
    ctx.equal("what only the previous image changed is changed here", live.rows(
        "SELECT f.revision,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision "
        "WHERE f.number=1"), [(2, "I collect lemon stamps")])
    ctx.check("somebody forgotten here does not come back with the old database",
              not traces(live) and live.rows("SELECT count(*) FROM persons WHERE id=? AND name='Dora-canary'", DORA) == [(0,)])

    live.source.write(f"UPDATE persons SET display_name='Bob by Python' WHERE id='{BOB}'")
    with closing(sqlite3.connect(live.data / "core.sqlite")) as db, db:
        db.execute("UPDATE persons SET name='Bob by the Host' WHERE id=?", (BOB,))
    whole = dump(live)
    code, _, errors = live.upgrade()
    ctx.equal("a name both sides changed stops the upgrade and says whose", (code, f"person {BOB}" in errors), (1, True))
    ctx.check("the stopped upgrade changed nothing and repeats no name",
              dump(live) == whole and "Bob by" not in errors)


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
    ctx.equal("a stopped upgrade takes nobody over", live.rows("SELECT count(*) FROM persons"), [(0,)])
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
        taken_over(ctx, live)
        again(ctx, live)
        used(ctx, live)
        returned(ctx, live)
    unproven(ctx)
    oldest(ctx)
