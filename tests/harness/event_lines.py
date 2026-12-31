"""How a stored message reads in Main's history, and what Main's own history tools answer, on the loopback Main wire."""

import datetime
import json
import os
import re
import uuid

from tests.harness.compact import Owner, call, reply
from tests.harness.history_ledger import ids
from tests.harness.permanent_history import fixture, roomy
from tests.peers.chat.recorder import Recorder

IDENTITY = "tests/unit/test_event_prompt_canonical_identity.py::"
FRAGMENTS = "tests/unit/test_incremental_event_fragments.py::"
BODY = "tests/unit/test_message_body_preservation.py::"
SCOPE = "tests/integration/test_permanent_history_scope.py::"
LIMIT = "tests/integration/test_read_chat_around_limit.py::"
DISPATCH = "tests/unit/test_history_dispatch_ownership.py::"
DIRECTORY = "tests/integration/test_history_directory.py::"
INTERFACES = "tests/integration/test_history_interfaces.py::"
GROUP = "3200"
PEOPLE = {letter: "00000000-0000-4000-8000-%012d" % (67900 + n) for n, letter in enumerate("ABCDE")}


class Room:
    """One group with Yuki, where each accepted message is answered before the next."""

    def __init__(self, ctx, model, name="event-lines"):
        self.o = Owner(ctx, name, 66)
        self.o.config(model, "root_tool_calls=80\nresult_page_budget=32000\n", binding=False)
        roomy(self.o)
        self.model, self.at, self.serial = model, 1000, 0

    def account(self, native, person, platform="qq"):
        return self.o.op("account", "open", platform, "compact", native, 1, "--person", person, "--start", 1)

    def frame(self, who, segments, *, bot=None, space=GROUP, **fields):
        self.serial += 1
        self.at += 1000
        if isinstance(segments, str):
            segments = [{"type": "text", "text": segments}]
        frame = {"source": "line-%d" % self.serial, "account": who["account"], "reply_bot": "100",
                 "bot_stage": (bot or self.o.bot)["assignment"], "kind": "message", "occurred": self.at,
                 "observed": self.at, "segments": segments, **fields}
        if space:
            frame["space"] = space
        return json.dumps(frame, ensure_ascii=False)

    def store(self, *args, **fields):
        return self.o.op("ingress", "record", self.frame(*args, **fields))["event"]

    def open(self, *args, **fields):
        """An accepted message, and Main's request for it."""
        event = self.o.op("ingress", "record", self.frame(*args, **fields), "--accept")["event"]
        return event, *self.o.wire(self.model)

    def say(self, *args, **fields):
        event, _, q = self.open(*args, **fields)
        reply(q, "NO_REPLY")
        self.o.finished(event)
        return event


def exercise(ctx):
    with Recorder() as model:
        room = Room(ctx, model)
        with room.o.svc.running(environment={**os.environ, "RECENT_HISTORY_TOOL_LIMIT": "25"}):
            asker = lines(ctx, room)
            files(ctx, room, asker)
            frozen(ctx, room)
            tools(ctx, room, asker)
    return {"events": room.o.rows("SELECT count(*) FROM events")[0][0]}


def frozen(ctx, room):
    """A line paid for in an older form, whose account has gone to another person since."""
    o, space = room.o, "3299"
    who, asker = room.account("9955555", PEOPLE["A"]), room.account("9955556", PEOPLE["C"])
    card, paid = {"card": "同名成员"}, "[同名成员|QQ:9955555]\n#%d>原已付字节"
    old = room.say(who, "原已付字节", sender=card, space=space)
    room.say(asker, "一", space=space)
    fixture(o, ("UPDATE compact_view_items SET message=? WHERE source_key=?",
                (json.dumps({"role": "user", "content": paid % old}, ensure_ascii=False), "event:%d" % old)))
    room.at += 1000
    o.op("account", "transfer", who["assignment"], room.at, room.at, "--person", PEOPLE["B"])
    new = room.say(who, "新的", sender=card, space=space)
    last, wire, q = room.open(asker, "二", space=space)
    reply(q, "NO_REPLY")
    o.finished(last)
    history = [m["content"] for m in wire["messages"][1:-2]]
    name = "a line already paid for is sent again byte for byte after its account changed hands"
    ctx.equal(name, history[0], paid % old)
    after = "the next line from that account names the person it has now"
    ctx.check(after, bool(re.match(r"\[[\d:]{8}｜同名成员\|person:%s\]\n#%d>" % (PEOPLE["B"], new), history[-1])))
    ctx.witness(IDENTITY + "test_old_frozen_paid_fragment_is_not_rewritten_after_rebinding", name, after)


def lines(ctx, room):
    o = room.o
    for letter, person in PEOPLE.items():
        o.op("person", "create", person, *(["--name", "新绑定人"] if letter == "B" else []))
    shared = room.account("9912345", PEOPLE["A"])
    third = room.account("7733221", PEOPLE["C"])
    left, stays = room.account("9900001", PEOPLE["D"]), room.account("9900002", PEOPLE["E"])
    card = {"nickname": "昵称", "card": "同名成员"}

    def mention(account, native, label):
        return {"type": "mention", "account": account["account"], "native": native, "label": label}

    first = room.say(shared, "原文1", native_id="first", sender=card)
    mentioned = room.say(third, [mention(shared, "9912345", "原发言人"), {"type": "text", "text": "看这里"}],
                         text="@原发言人 看这里")
    room.at += 1000
    o.op("account", "transfer", shared["assignment"], room.at, room.at, "--person", PEOPLE["B"])
    o.op("account", "end", left["assignment"], room.at)
    second = room.say(shared, "原文2", sender=card)
    replied = room.say(third, [{"type": "reply", "native_id": "first"}, {"type": "text", "text": "回复正文"}])
    named = {recorded: room.say(third, [mention(account, native, "原账号名"), {"type": "text", "text": "原文"}])
             for recorded, account, native in (((), left, "9900001"), ((PEOPLE["E"],), stays, "9900002"))}
    plain = room.say(third, "[提及9912345] 看这里")
    # The person an older record says it mentions, with no part of the message that does.
    fixture(o, ("UPDATE events SET mentions=(SELECT mentions FROM events WHERE id=?) WHERE id=?", (mentioned, plain)))
    twice = room.say(third, [mention(left, "9900001", "原Yuki"), mention(stays, "9900002", "新Yuki")],
                     text="@原Yuki @新Yuki")
    bodies = ("#473 修复说明", "明天 [12:34] 见")
    kept = [room.say(third, body) for body in bodies]
    last, wire, q = room.open(third, "现在")
    history = [m["content"] for m in wire["messages"] if isinstance(m.get("content"), str)]
    ctx.write("event-lines.json", {"messages": wire["messages"]})

    def line(event):
        """The one history message that holds this event: its sender, its fields and its body."""
        found = [m for m in (re.fullmatch(r"\[(?:[\d:]{8}｜)?([^\n]*)\]\n#%d((?:\|[^>\n]*)?)>(.*)" % event, content, re.DOTALL)
                             for content in history) if m]
        ctx.equal("a stored message is one message of Main's history", len(found), 1)
        return found[0].groups()

    ctx.equal("an account that changed hands leaves each message to the person who sent it, in a message of its own",
              [line(first), line(second)],
              [("同名成员|person:" + PEOPLE["A"], "", "原文1"), ("同名成员|person:" + PEOPLE["B"], "", "原文2")])
    ctx.witness(IDENTITY + "test_rebound_native_account_does_not_relabel_or_group_old_person",
                "an account that changed hands leaves each message to the person who sent it, in a message of its own")
    sender, fields, body = line(replied)
    ctx.equal("a reply names the message it answers by its ID and nobody by theirs",
              (fields, body, [letter for letter in "AB" if PEOPLE[letter] in sender + fields + body]),
              ("|回复:#%d" % first, "回复正文", []))
    ctx.witness(IDENTITY + "test_internal_reply_names_only_the_referenced_event_id",
                "a reply names the message it answers by its ID and nobody by theirs")
    whole = "\n".join(line(mentioned))
    ctx.equal("a mention keeps the name and account it was sent with after the account changed hands",
              ("提及:原发言人/@{account:%s}" % shared["account"] in whole,
               [word for word in ("person:" + PEOPLE["B"], "新绑定人", "9912345") if word in whole]), (True, []))
    ctx.witness(IDENTITY + "test_recorded_mentioned_people_win_without_guessing_a_native_owner",
                "a mention keeps the name and account it was sent with after the account changed hands")
    for n, (recorded, event) in enumerate(named.items()):
        account = (left, stays)[n]
        mentions = json.loads(o.rows("SELECT mentions FROM events WHERE id=?", event)[0][0])
        name = "a mention of an account is shown by the account, with %s recorded" % ("its person" if recorded else "nobody")
        ctx.equal(name, ([m["original"] for m in mentions], line(event)[1]),
                  (list(recorded) or [None], "|提及:原账号名/@{account:%s}" % account["account"]))
        ctx.witness(IDENTITY + "test_canonical_mention_segments_remain_visible_without_rebinding[recorded%d]" % n, name)
    name = "a number typed as text mentions nobody, whoever is recorded as mentioned"
    recorded = json.loads(o.rows("SELECT mentions FROM events WHERE id=?", plain)[0][0])
    ctx.equal(name, ([m["original"] for m in recorded], line(plain)[1:], "新绑定人" in "".join(line(plain))),
              ([PEOPLE["A"]], ("", "[提及9912345] 看这里"), False))
    ctx.witness(IDENTITY + "test_plain_at_text_is_not_rebound_by_history_metadata", name)
    name = "two mentions keep the names and accounts they were sent with, in order"
    ctx.equal(name, line(twice)[1:], ("|提及:原Yuki/@{account:%s},新Yuki/@{account:%s}" % (left["account"], stays["account"]),
                                      "@原Yuki @新Yuki"))
    ctx.witness(FRAGMENTS + "test_duplicate_reference_ids_keep_last_metadata_and_original_mention_snapshots", name)
    for body, event in zip(bodies, kept):
        name = "the text %r reads whole after its message's ID" % body
        ctx.equal(name, line(event)[1:], ("", body))
        ctx.witness(BODY + "test_history_preserves_body_inside_its_structured_event_envelope[%s]"
                    % body.encode("unicode_escape").decode("ascii"), name)
    reply(q, "NO_REPLY")
    o.finished(last)
    return third


def files(ctx, room, asker):
    """What a turn is told of the files of its message, which the line that stays does not keep."""
    o, space = room.o, "3297"

    def turn(*parts, **fields):
        event, wire, q = room.open(asker, list(parts), space=space, **fields)
        said = [m["content"] for m in wire["messages"] if isinstance(m.get("content"), str)]
        reply(q, "NO_REPLY")
        o.finished(event)
        return event, said

    def rest(event, said):
        """The turn's own message after its line, as far as the words upstream uses for a turn only."""
        body = said[-1]
        cut = min([body.find(mark) for mark in ("\n[本轮附件索引]\n", "\n[部分语音未识别") if mark in body] or [len(body)])
        head = body[:cut]
        return head[head.rindex("\n", 0, head.index("#%d" % event) - 1) + 1:], body[cut:]

    words = {"type": "text", "text": "看看这个"}
    first, said = turn({"type": "media", "kind": "file", "reference": "fixture-file", "name": "dir\\report.csv"}, words,
                       native_id="filed")
    line, tail = rest(first, said)
    mark = "\n[本轮附件索引]\n"
    place = "/inputs/media-cache/v1/%s/%d/" % (o.rows("SELECT entry_id FROM events WHERE id=?", first)[0][0], first)
    listed = json.loads(tail[len(mark):].split("\n")[0]) if tail.startswith(mark) else tail
    ctx.equal("a turn is given the files of its own message by the number view_file takes", listed,
              [{"source": "current", "event_id": first, "attachment": 0, "kind": "file", "filename": "report.csv",
                "cache_status": "uncached", "cache_directory": place}])
    second, said = turn({"type": "reply", "native_id": "filed"}, words)
    ctx.equal("the next turn reads the message as its line alone, byte for byte",
              ([m for m in said[:-1] if "#%d" % first in m], "[本轮附件索引]" in "".join(said[:-1])), ([line], False))
    _, tail = rest(second, said)
    listed = json.loads(tail[len(mark):].split("\n")[0]) if tail.startswith(mark) else tail
    ctx.equal("a turn that answers a message is given that message's files by its ID", listed,
              [{"source": "reply", "event_id": first, "attachment": 0, "kind": "file", "filename": "report.csv",
                "cache_status": "uncached", "cache_directory": place}])
    third, said = turn({"type": "media", "kind": "record", "reference": "fixture-voice"}, words)
    line, tail = rest(third, said)
    ctx.check("a recording nobody transcribed is said to be unheard, and why, in upstream's words",
              "\n[部分语音未识别：语音识别未开启。 不得猜测未识别内容。]" in tail)
    _, said = turn(words)
    ctx.equal("that is said in its own turn only",
              ([m for m in said if "#%d" % third in m], "部分语音未识别" in "".join(said)), ([line], False))


def window(ctx, room, asker, ask):
    """RECENT_HISTORY_TOOL_LIMIT is above the twenty messages a read used to be held to."""
    kept = [room.store(asker, "source %d" % n, space="3298") for n in range(30)]
    entry, = room.o.rows("SELECT entry_id FROM events WHERE id=?", kept[0])[0]
    read, = ask("read_chat", {"target": {"conversation_id": entry}})
    name = "read_chat without a limit reads as many messages as the setting says, the newest ones"
    ctx.equal(name, ("ok" in read, len(read["events"]), {row["content"] for row in read["events"]}),
              (False, 25, {"source %d" % n for n in range(5, 30)}))
    ctx.witness(DISPATCH + "test_recent_history_uses_configured_window_above_old_twenty_cap", name)


def tools(ctx, room, asker):
    o = room.o
    who = PEOPLE["C"]
    telegram = (room.account("7733221", who, "telegram"),
                o.op("account", "open", "telegram", "compact", "9100", 1, "--start", 1))
    # The private chat's account has no name of its own; its person has one.
    o.op("person", "create", PEOPLE["A"][:-1] + "9", "--name", "Known archive")
    known = room.account("7733229", PEOPLE["A"][:-1] + "9", "telegram")
    space = "3201"
    group = [room.store(asker, [{"type": "text", "text": "group material %d" % i},
                                *([{"type": "media", "kind": "image", "reference": "fixture"}] if i == 5 else [])],
                        space=space) for i in range(11)]
    private = [room.store(telegram[0], "private material %d" % i, space=None, bot=telegram[1]) for i in range(5)]
    _, _, q = room.open(asker, "查一下", space=space, group_name="Known archive")

    def ask(name, *queries):
        nonlocal q
        calls = [call(str(uuid.uuid4()), name, query) for query in queries]
        reply(q, calls=calls)
        wire, q = o.wire(room.model)
        read = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
        return [read[c["id"]] for c in calls]

    window(ctx, room, asker, ask)
    middle, missing = group[5], max(group + private) + 1000
    wide = ask("read_chat", *({"around": middle, "context": 4, **more} for more in ({}, {"limit": 15}, {"limit": 3})))
    alone = ask("read_chat", *({"around": middle, "context": 0, **more} for more in ({}, {"limit": 1})))
    ctx.equal("around reads the neighbours it was asked for, whatever limit is added",
              (ids(wide[0]), wide[1:] == wide[:1] * 2, ids(alone[0]), alone[1] == alone[0]),
              (group[1:10], True, [middle], True))
    ctx.equal("the message in the middle shows its picture",
              [a["kind"] for row in wide[0]["events"] if row["event_id"] == middle for a in row["attachments"]], ["image"])
    near = ask("read_chat", *({"around": private[2], "context": 4, **more} for more in ({}, {"limit": 50})))
    ctx.equal("a private message is read around in the same way", (ids(near[0]), near[1] == near[0]), (private, True))
    lost = ask("read_chat", *({"around": missing, "context": 2, **more} for more in ({}, {"limit": 9})))
    ctx.equal("a message that is not there is said to be unavailable, and nothing else is read",
              (lost[0]["around_status"], lost[0]["events"], lost[1] == lost[0]), ("unavailable", [], True))
    refused = ask("read_chat", *({"around": middle, "context": 4, **more} for more in
                                 ({"limit": 15, "query": "material"}, {"cursor": "5"}, {"order": "oldest"})))
    ctx.equal("around with a filter, a page or an order is refused before anything is read",
              [(r["ok"], r["error"], "events" in r) for r in refused], [(False, "around_with_filters", False)] * 3)
    ctx.witness(LIMIT + "test_around_accepts_redundant_limit_without_widening",
                "around reads the neighbours it was asked for, whatever limit is added",
                "the message in the middle shows its picture", "a private message is read around in the same way",
                "a message that is not there is said to be unavailable, and nothing else is read",
                "around with a filter, a page or an order is refused before anything is read")

    zero = "00000000-0000-0000-0000-000000000001"
    wrong = ({"target": {"person_id": str(uuid.uuid4()), "space_id": str(uuid.uuid4())}}, {"since": "2026-10-22T00:00:00"},
             {"cursor": "abc"}, {"author": "someone"}, {"view": "search"}, {"keyword": "x"}, {"event_kind": "all"})
    ctx.equal("read_chat refuses two targets, a time without its zone, a made up page or author, and its old parameters",
              [(r.get("ok"), "events" in r) for r in ask("read_chat", *wrong)], [(False, False)] * len(wrong))
    dated, plain = ask("read_chat", {"since": "2026-10-22T00:00:00+08:00", "until": "2026-10-22T00:00:00Z",
                                     "limit": 1001, "author": "yuki"}, {"around": 5, "context": 2})
    utc = datetime.timezone.utc
    ctx.equal("read_chat takes each time in its own zone, any page size, and an ID with its neighbours",
              ([datetime.datetime.fromisoformat(dated[key]) for key in ("start_at", "end_at")], "error" in plain),
              ([datetime.datetime(2026, 10, 21, 16, tzinfo=utc), datetime.datetime(2026, 10, 22, tzinfo=utc)], False))
    ctx.witness(INTERFACES + "test_read_chat_query_rejects_ambiguous_targets_naive_times_and_filtered_around",
                "read_chat refuses two targets, a time without its zone, a made up page or author, and its old parameters",
                "read_chat takes each time in its own zone, any page size, and an ID with its neighbours",
                "around with a filter, a page or an order is refused before anything is read")
    wrong = ({"kind": "space"}, {"display_name": "x"}, {"subject_ref": "current_speaker"},
             {"source": {"platform": "telegram"}}, {"target": {}}, {"target": {"person_id": "a", "space_id": "b"}},
             {"target": {"operation_id": zero}}, {"limit": 0}, {"cursor": "not-a-cursor"})
    ctx.equal("find_contacts refuses its old selectors, an empty or double target, a send, and a made up page",
              [(r.get("ok"), "items" in r) for r in ask("find_contacts", *wrong)], [(False, False)] * len(wrong))
    long, = ask("find_contacts", {"name": "群" * 128, "type": "group", "platform": "telegram"})
    ctx.equal("find_contacts takes a name of 128 characters with a type and a platform", long["items"], [])
    ctx.witness(DIRECTORY + "test_find_contacts_schema_and_query_reject_old_selectors_and_two_key_targets",
                "find_contacts refuses its old selectors, an empty or double target, a send, and a made up page",
                "find_contacts takes a name of 128 characters with a type and a platform")

    def names(ask, entry):
        target = {"target": {"conversation_id": entry}}
        (found,), (history,) = ask("find_contacts", target), ask("read_chat", target)
        return ([(row["conversation_id"], row["name"]) for item in found["items"] for row in item["conversations"]],
                [source["name"] for source in history["sources"]])

    entry, = o.rows("SELECT entry_id FROM events WHERE id=?", group[0])[0]
    name = "a group's conversation carries the group's name in the directory and in its history"
    ctx.equal(name, names(ask, entry), ([(entry, "Known archive")], ["Known archive"]))
    ctx.witness(SCOPE + "test_empty_entry_name_keeps_real_subject_name_discoverable[False]", name)
    reply(q, "NO_REPLY")
    event, _, q = room.open(known, "hello", space=None, bot=telegram[1], reply_bot="9100")
    entry, = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0]
    name = "a private chat carries its person's name in the directory and in its history"
    ctx.equal(name, names(ask, entry), ([(entry, "Known archive")], ["Known archive"]))
    ctx.witness(SCOPE + "test_empty_entry_name_keeps_real_subject_name_discoverable[True]", name)
    reply(q, "NO_REPLY")
    o.finished(event)
