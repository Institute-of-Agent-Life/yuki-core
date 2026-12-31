"""What a new context window leaves behind stays readable, in private on each platform and from another conversation; a
group on another platform is found by its name and read there; and the three short notes, as a later turn reads them."""

import json
import re
import uuid

from tests.harness.compact import call, reply
from tests.harness.event_lines import PEOPLE, Room
from tests.harness.history_ledger import ids
from tests.harness.permanent_history import fixture
from tests.peers.chat.recorder import Recorder

CANONICAL = "tests/integration/test_canonical_social_history.py::"
NOTES = "tests/unit/test_runtime_material_producers.py::"
WORD = "雷达站"


class Turn:
    """An accepted message's turn: Main's request for it, and what each call she makes answers."""

    def __init__(self, room, *args, **fields):
        self.room = room
        self.event, self.first, self.q = room.open(*args, **fields)

    def __call__(self, tool, *queries):
        calls = [call(str(uuid.uuid4()), tool, query) for query in queries]
        reply(self.q, calls=calls)
        wire, self.q = self.room.o.wire(self.room.model)
        read = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
        return [read[c["id"]] for c in calls]

    def end(self):
        reply(self.q, "NO_REPLY")
        self.room.o.finished(self.event)


def shown(wire):
    """The stored messages of a request, by their event, without the message it answers."""
    text = "\n".join(m["content"] for m in wire["messages"][1:-2] if isinstance(m.get("content"), str))
    return [int(event) for event in re.findall(r"^#(\d+)[^>\n]*>", text, re.MULTILINE)]


def exercise(ctx):
    with Recorder() as model:
        room = Room(ctx, model, "window-history")
        with room.o.svc.running():
            for letter in "AB":
                room.o.op("person", "create", PEOPLE[letter])
            asker = room.account("9977001", PEOPLE["A"])
            for platform in ("qq", "telegram", "feishu"):
                windows(ctx, room, asker, platform)
            radar(ctx, room, asker)
            notes(ctx, room, asker)
    return {"events": room.o.rows("SELECT count(*) FROM events")[0][0]}


def windows(ctx, room, asker, platform):
    o, word = room.o, WORD + platform
    if platform == "qq":
        mine, bot, native = asker, o.bot, "100"
    else:
        native = "9977100"
        mine = room.account("9977002", PEOPLE["A"], platform)
        bot = o.op("account", "open", platform, "compact", native, 1, "--start", 1)
    private = {"bot": bot, "space": None, "reply_bot": native}
    original = room.store(mine, "之前讨论过" + word, **private)
    entry, = o.rows("SELECT entry_id FROM events WHERE id=?", original)[0]
    reset = o.op("ingress", "record", room.frame(mine, "/ai new", **private), "--accept")["event"]
    o.until(lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", reset))
    turn = Turn(room, mine, "现在重新聊", **private)
    automatic = shown(turn.first)
    recent, found, around = turn("read_chat", {}, {"query": word}, {"around": original, "context": 1})
    turn.end()
    elsewhere = Turn(room, asker, "他之前说过什么")
    cross, = elsewhere("read_chat", {"query": word, "target": {"binding_id": mine["assignment"]}})
    elsewhere.end()
    window = o.rows("SELECT generation FROM main_windows WHERE conversation=?", entry)
    fresh = "a new window on %s begins without what was said before it" % platform
    ctx.equal(fresh, (automatic, window), ([], [(2,)]))
    kept = "read_chat on %s still reads it: the newest messages, a search, and the messages around it" % platform
    ctx.equal(kept, (ids(recent), ids(found), ids(around)),
              ([turn.event, original], [original], [original, turn.event]))
    same = "a group turn that names the %s account reads the same message, whose it is and where it was said" % platform
    ctx.equal(same, (cross["events"], [s["platform"] for s in cross["sources"]], cross["events"][0]["person_id"]),
              (found["events"], [platform], PEOPLE["A"]))
    ctx.witness(CANONICAL + "test_platform_personal_history_and_cross_entry_binding_survive_new_window[%s]" % platform,
                fresh, kept, same)


def radar(ctx, room, asker):
    """The reading half of upstream's round trip; no bot is connected here, so nothing is sent."""
    o, name, group = room.o, "雷达讨论", json.dumps(["telegram", "compact", "-10088001"], separators=(",", ":"))
    bot = o.op("account", "open", "telegram", "compact", "88001", 1, "--start", 1)
    said = []
    for n, letter in enumerate("AB"):
        author = room.account("9100%d" % n, PEOPLE[letter], "telegram")
        said.append(room.store(author, "雷达方案%d" % n, bot=bot, space=group, topic="17", group_name=name))
    entry, = o.rows("SELECT entry_id FROM events WHERE id=?", said[0])[0]
    decoy = room.store(asker, "雷达方案在QQ说过的另一件事", group_name=name)
    turn = Turn(room, asker, "查看TG同名群的记录", group_name=name)
    directory, = turn("find_contacts", {"type": "group", "platform": "telegram", "name": name})
    found = [c["conversation_id"] for item in directory["items"] for c in item["conversations"]]
    ctx.equal("a group turn finds the Telegram group that has its own group's name", (len(directory["items"]), found), (1, [entry]))
    history, = turn("read_chat", {"target": {"conversation_id": entry}, "platform": "telegram", "scope": "group", "query": "雷达方案"})
    turn.end()
    ctx.equal("it reads every author there, in the topic it was said in, and not its own group's message",
              (sorted((row["event_id"], row["person_id"]) for row in history["events"]), decoy in ids(history),
               [(s["platform"], s["scope"], s["thread_id"], s["name"]) for s in history["sources"]]),
              (sorted(zip(said, (PEOPLE["A"], PEOPLE["B"]))), False, [("telegram", "group", "17", name)]))


def notes(ctx, room, asker):
    o = room.o

    def later():
        """The short notes the next turn's request carries; None where it has none."""
        turn = Turn(room, asker, "继续")
        turn.end()
        for message in turn.first["messages"]:
            text = message.get("content")
            if message["role"] == "user" and "<runtime_context>" in text:
                state = json.loads(text.split("<runtime_context>")[1].split("</runtime_context>")[0])
                return next((m["short_state"] for m in state.get("materials", [state]) if "short_state" in m), None)
        return None

    turn = Turn(room, asker, "记一下")
    written = [turn("set_short_note", note)[0] for note in (
        {"slot": 1, "text": "remember this"}, {"slot": 2, "text": "another conversation"},
        {"slot": 1, "text": "next step"}, {"slot": 1, "text": ""})]
    turn.end()
    confirmed = o.rows("SELECT count(*) FROM operations p JOIN executions x ON x.id=p.namespace"
                       " WHERE x.source=? AND p.state='confirmed'", turn.event)
    answers = "writing or clearing a short note answers with that note alone"
    ctx.equal(answers, (written, confirmed), ([{"slot": 1, "text": "remember this"}, {"slot": 2, "text": "another conversation"},
                                               {"slot": 1, "text": "next step"}, {"slot": 1, "text": ""}], [(4,)]))
    reads = "a later turn reads the notes that are not empty, by their slot and text"
    ctx.equal(reads, later(), [{"slot": 2, "text": "another conversation"}])
    ctx.witness(NOTES + "test_short_state_first_write_and_clear_only_return_the_changed_slot", answers, reads)

    fixture(o, ("UPDATE short_state SET expires=? WHERE slot=2", (1,)))
    stored = o.rows("SELECT text,revision,expires FROM short_state WHERE slot=2")
    gone = "a note past its day is not read, and reading it neither renews nor erases what is stored"
    ctx.equal(gone, (later(), o.rows("SELECT text,revision,expires FROM short_state WHERE slot=2")), (None, stored))
    ctx.equal("the stored text of a note past its day is still there", stored[0][0], "another conversation")
    ctx.witness(NOTES + "test_short_state_expiry_changes_the_read_value_without_renewal", gone,
                "the stored text of a note past its day is still there")
