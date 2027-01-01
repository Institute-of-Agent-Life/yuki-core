"""Main reads every conversation Yuki has had: five of them on three platforms, asked for on the loopback Main wire.

A second Bot of hers hears one of the group messages too, one message is erased, and every conversation has moved to a
new context window since."""

import json
import sqlite3
import uuid
from contextlib import closing

from tests.harness.compact import call, reply
from tests.harness.group_names import KEY, OTHER, OTHER_KEY, Groups, space
from tests.harness.history_ledger import ids
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

DIRECTORY = "tests/integration/test_history_directory.py::"
INGRESS = "tests/integration/test_canonical_ingress.py::"
SCOPE = "tests/integration/test_permanent_history_scope.py::"
GROUP, NAME, WORD = "801", "雷达讨论", "雷达站"
ONCE = "a group message another of her Bots hears too is kept once"
SILENT = "reading history sends nothing on any platform"


def exercise(ctx):
    g = Groups(ctx, "permanent-history", {GROUP: "mention"}, 3600)
    with Recorder() as model:
        g.o.config(model, "root_tool_calls=80\nresult_page_budget=32000\n", binding=False)
        roomy(g.o)
        with g.running():
            kept = entries(ctx, g)
            ask = Asked(ctx, g, model)
            everywhere(ctx, ask, kept)
            filters(ctx, ask, kept)
            owners(ctx, ask, kept)
            directory(ctx, g, ask)
            ask.end()
    presences(ctx)
    return {"entries": len(kept)}


def roomy(o):
    """A turn here asks the model more often than the eight times the shared profile allows."""
    path = o.svc.data / "yuki.toml"
    path.write_text(path.read_text(encoding="utf-8").replace("root_slots=8\n", "root_slots=40\n"), encoding="utf-8")


class Asked:
    """One turn of Main in the group, and what each of its reads answers."""

    def __init__(self, ctx, g, model):
        self.ctx, self.o, self.model = ctx, g.o, model
        self.event = self.o.human("hello", space("qq", GROUP))
        _, self.q = self.o.wire(model)

    def __call__(self, *queries, tool="read_chat"):
        calls = [call(str(uuid.uuid4()), tool, query) for query in queries]
        reply(self.q, calls=calls)
        wire, self.q = self.o.wire(self.model)
        read = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
        return [read[c["id"]] for c in calls]

    def end(self):
        reply(self.q, "NO_REPLY")
        self.o.finished(self.event)


def fixture(o, *statements):
    with closing(sqlite3.connect(o.svc.data / "core.sqlite", timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        for sql, args in statements:
            db.execute(sql, args)
        db.commit()


def entries(ctx, g):
    o, other = g.o, str(uuid.uuid4())
    o.op("person", "create", other)
    accounts = {"qq": o.user}
    for platform, native, person in (("telegram", "9301", o.actor), ("feishu", "9302", other)):
        accounts[platform] = o.op("account", "open", platform, "compact", native, 1, "--person", person, "--start", 1)
    bots = {"qq": o.bot, **{platform: o.op("account", "open", platform, "compact", "9300", 1, "--start", 1)
                            for platform in ("telegram", "feishu")}}
    g.bots, kept = bots, []
    for n, platform in enumerate(("qq", "telegram", "feishu")):
        event = o.op("ingress", "record", json.dumps({
            "source": "permanent-%d" % n, "account": accounts[platform]["account"], "bot_stage": bots[platform]["assignment"],
            "kind": "message", "occurred": 1000 + n, "observed": 1000 + n,
            "segments": [{"type": "text", "text": "%s %s" % (WORD, platform)}]}, ensure_ascii=False))["event"]
        kept.append({"event": event, "platform": platform, "scope": "private", "thread_id": None,
                     "name": platform + " friend", "person": other if platform == "feishu" else o.actor})
        # The name upstream keeps on the account, as an operator gives it.
        fixture(o, ("UPDATE assignments SET display_name=? WHERE id=?",
                    (platform + " friend", accounts[platform]["assignment"])))
    with closing(g.connect()) as peer:
        for topic in ("radar-north", "radar-south"):
            packet = g.packet(GROUP, "%s %s" % (WORD, topic), topic_id=topic, group_name=NAME)
            kept.append({"event": g.deliver(peer, packet)[0], "platform": "qq", "scope": "group", "thread_id": topic,
                         "name": NAME, "person": o.actor})
        before = o.rows("SELECT count(*),max(id) FROM events")
        with closing(Peer(o.svc.address, OTHER, OTHER_KEY)) as second:
            o.until(lambda: o.op("qq", "status", OTHER)["online"])
            copy = g.packet(GROUP, "%s radar-south" % WORD, topic_id="radar-south", group_name=NAME, self_id=int(OTHER))
            second.send(copy)
        o.until(lambda: not o.op("qq", "status", OTHER)["online"])
        ctx.equal(ONCE,
                  (o.rows("SELECT count(*),max(id) FROM events"), g.stored(copy)), (before, []))
        gone = g.deliver(peer, g.packet(GROUP, WORD + " forgotten", topic_id="radar-south", group_name=NAME))[0]
    o.op("privacy", "erase", "permanent-forgotten", o.actor, json.dumps([gone]))
    for entry in kept:
        entry["conversation"] = o.rows("SELECT entry_id FROM events WHERE id=?", entry["event"])[0][0]
    fixture(o, *(("INSERT INTO main_windows(conversation,generation) VALUES(?,2)"
                  " ON CONFLICT(conversation) DO UPDATE SET generation=generation+1", (entry["conversation"],))
                 for entry in kept))
    return kept


def silent(ctx, ask):
    ctx.equal(SILENT, ask.o.rows("SELECT count(*) FROM social_outbound"), [(0,)])


def everywhere(ctx, ask, kept):
    expected = {entry["event"]: entry for entry in kept}
    for order in ("recent", "oldest"):
        request, pages = {"query": WORD, "limit": 2, "order": order}, []
        while True:
            page, = ask(request)
            pages.append(page)
            if "next_cursor" not in page or len(pages) > len(kept):
                break
            request = {**request, "cursor": page["next_cursor"]}
        seen, wanted = [], []
        for page in pages:
            sources = {source["conversation_id"]: source for source in page["sources"]}
            for row in page["events"]:
                entry = expected.get(row["event_id"], {})
                source = sources.get(entry.get("conversation"), {})
                seen.append((row["event_id"], row.get("conversation_id"), row["person_id"],
                             *(source.get(key) for key in ("platform", "scope", "thread_id", "name"))))
                wanted.append((row["event_id"], entry.get("conversation") if len(sources) > 1 else None, entry.get("person"),
                               *(entry.get(key) for key in ("platform", "scope", "thread_id", "name"))))
        name = "one search pages through all five conversations, the %s first" % ("newest" if order == "recent" else "oldest")
        ctx.equal(name, [row[0] for row in seen], sorted(expected, reverse=order == "recent"))
        ctx.equal(name + ", and says of each message whose it is and where it was said", seen, wanted)
        silent(ctx, ask)
        ctx.witness(SCOPE + "test_main_searches_all_permanent_platforms_and_threads_with_one_cursor[%s]" % order,
                    name, name + ", and says of each message whose it is and where it was said", ONCE, SILENT)


def filters(ctx, ask, kept):
    chosen = (({"platform": "telegram"}, [1]), ({"scope": "private"}, [0, 1, 2]),
              ({"platform": "qq", "scope": "group"}, [3, 4]), ({"platform": "missing-platform"}, []), ({"platform": ""}, []))
    for word in ("", WORD):
        pages = ask(*({**source, "query": word, "limit": 100} for source, _ in chosen))
        for n, ((source, selected), page) in enumerate(zip(chosen, pages, strict=True)):
            name = "the conversations chosen by %s are read%s" % (json.dumps(source), " for a word" if word else "")
            there = {row["conversation_id"] for row in page["sources"]}
            ctx.equal(name, ([row["event_id"] for row in page["events"] if WORD in row["content"]],
                             [i for i in selected if kept[i]["conversation"] not in there]),
                      (sorted((kept[i]["event"] for i in selected), reverse=True), []))
            silent(ctx, ask)
            node = "source%d-selected%d-%s" % (n, n, word.encode("unicode_escape").decode("ascii"))
            ctx.witness(SCOPE + "test_source_filters_select_their_collection_once[%s]" % node, name, ONCE, SILENT)


def owners(ctx, ask, kept):
    o = ask.o
    group, = o.rows("SELECT s.id FROM contact_spaces s JOIN entries d ON d.space=s.space_key WHERE d.id=?",
                    kept[3]["conversation"])[0]
    target = {"conversation_id": kept[0]["conversation"]}
    person, place, near, here, *apart = ask(
        {"query": WORD, "target": {"person_id": o.actor}}, {"query": WORD, "target": {"space_id": group}},
        {"around": kept[1]["event"], "context": 2}, {},
        {"target": target, "platform": "telegram"}, {"target": target, "platform": "telegram", "query": WORD},
        {"target": target, "around": kept[1]["event"]})
    ctx.equal("a person's chats on two platforms, and a group's topics, are searched together", [ids(person), ids(place)],
              [[kept[i]["event"] for i in reversed(chosen)] for chosen in ((0, 1), (3, 4))])
    ctx.equal("a message of another chat is found around by its ID alone",
              (ids(near), near["sources"][0]["platform"]), ([kept[1]["event"]], "telegram"))
    ctx.equal("an empty request reads this chat", [row["content"] for row in here["events"]], ["hello"])
    silent(ctx, ask)
    ctx.witness(SCOPE + "test_owner_selectors_combine_entries_and_around_finds_original_conversation",
                "a person's chats on two platforms, and a group's topics, are searched together",
                "a message of another chat is found around by its ID alone", "an empty request reads this chat", ONCE, SILENT)
    ctx.equal("a chat and a platform or message it does not have give nothing, never a wider reading",
              ([(page["events"], page["sources"]) for page in apart], apart[2]["around_status"]),
              ([([], [])] * 3, "unavailable"))
    ctx.witness(SCOPE + "test_source_and_target_intersect_without_scope_fallback",
                "a chat and a platform or message it does not have give nothing, never a wider reading",
                "an empty request reads this chat", ONCE)


def directory(ctx, g, ask):
    o, name, serial = g.o, "分页对象", 0

    def said(platform, native, person, **fields):
        """One message from a person's new account on this platform. Returns its conversation."""
        nonlocal serial
        serial += 1
        account = o.op("account", "open", platform, "compact", native, 1, "--person", person, "--start", 1)
        event = o.op("ingress", "record", json.dumps({
            "source": "directory-%d" % serial, "account": account["account"], "bot_stage": g.bots[platform]["assignment"],
            "kind": "message", "occurred": 5000 + serial, "observed": 5000 + serial,
            "segments": [{"type": "text", "text": "observed person"}], **fields}, ensure_ascii=False))["event"]
        return o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]

    people = sorted(str(uuid.uuid4()) for _ in range(5))
    paging = space("qq", "802")
    for n, person in enumerate(people):
        o.op("person", "create", person, "--name", name)
        said("qq", str(912300000 + n), person, space=paging, group_name=name)
    group, = o.rows("SELECT id FROM contact_spaces WHERE space_key=?", paging)[0]
    request, seen, sizes = {"name": name, "limit": 2}, [], []
    while len(sizes) < 9:
        page, = ask(request, tool="find_contacts")
        seen += [(item["type"], item["id"]) for item in page["items"]]
        sizes.append(len(page["items"]))
        if not page.get("next_cursor"):
            break
        request["cursor"] = page["next_cursor"]
    title = "people and then groups of one name are listed two at a time with one cursor"
    ctx.equal(title, (seen, sizes), ([("person", person) for person in people] + [("group", group)], [2, 2, 2]))
    ctx.witness(DIRECTORY + "test_people_then_groups_share_one_cursor", title)

    former, root = str(uuid.uuid4()), str(uuid.uuid4())
    for person in (former, root):
        o.op("person", "create", person)
    first, second = said("telegram", "9401", former), said("feishu", "9402", root)
    o.op("person", "merge", former, root)
    pages = ask({"target": {"person_id": former}}, {"target": {"person_id": root}},
                {"target": {"person_id": root}, "platform": "telegram"}, tool="find_contacts")
    title = "either ID of two merged people finds the one they are now, with both chats, and a platform keeps its own"
    ctx.equal(title, [(item["id"], {row["conversation_id"] for row in item["conversations"]}) for page in pages for item in page["items"]],
              [(root, {first, second}), (root, {first, second}), (root, {first})])
    ctx.witness(DIRECTORY + "test_person_family_keeps_both_entries_and_filters_original_platform", title)


def presences(ctx):
    """One person and one group met by two of Yuki's Bots, of which one takes the group's messages in."""
    g = Groups(ctx, "two-presences", {GROUP: "mention"}, 0)
    o = g.o

    def facts(packet):
        return o.rows("SELECT id,raw_actor,entry_id FROM events WHERE source_key=?", str(packet["message_id"]))

    with g.running(), closing(g.connect()) as peer:
        private, group = g.packet(None, "hello"), g.packet(GROUP, "hello")
        for packet in (private, group):
            g.deliver(peer, packet)
        with closing(Peer(o.svc.address, OTHER, OTHER_KEY)) as second:
            o.until(lambda: o.op("qq", "status", OTHER)["online"])
            copy, other = g.packet(GROUP, "hello", self_id=int(OTHER)), g.packet(None, "hello", self_id=int(OTHER))
            second.send(copy)
            g.deliver(second, other)  # packets of one connection are read in order
        (mine, person, chat), = facts(private)
        (_, theirs, apart), = facts(other)
        name = "one person met by two Bots is one person with a conversation for each"
        ctx.equal(name, (person, theirs, chat != apart, None in (chat, apart)), (o.actor, o.actor, True, False))
        kept = "a group's message is taken from the Bot that takes that group in, and not from another"
        ctx.equal(kept, (len(facts(group)), facts(copy), len(o.rows("SELECT id FROM contact_spaces"))), (1, [], 1))
        peer.send(private)
        g.passed(peer)
        once = "a message that comes again is the event it was"
        ctx.equal(once, [row[0] for row in facts(private)], [mine])
        ctx.witness(INGRESS + "test_v2_private_and_group_dual_presence_same_person_space", name, kept, once)

        before = {table: o.rows("SELECT * FROM %s ORDER BY rowid" % table) for table in ("persons", "assignments", "entries")}
        robot = g.packet(None, "beep", user="6666", sender={"nickname": "robot", "is_bot": True})
        unknown = g.packet("404", "hello")
        for packet in (robot, unknown):
            peer.send(packet)
        g.passed(peer)
        after = {table: o.rows("SELECT * FROM %s ORDER BY rowid" % table) for table in before}
        name = "a stranger's bot becomes no person and has no conversation"
        ctx.equal(name, ([row[1:] for row in facts(robot) if row[1] or row[2]], after == before), ([], True))
        ctx.witness(INGRESS + "test_external_bot_does_not_create_person", name)
        name = "a message of a group nobody set up is dropped, and the group stays unknown"
        ctx.equal(name, (facts(unknown), g.name("404"), after == before), ([], None, True))
        try:
            Peer(o.svc.address, "8888", KEY).close()
            refused = False
        except (ValueError, OSError):
            refused = True
        closed = "an account that is none of Yuki's cannot connect as one of her Bots"
        ctx.equal(closed, (refused, o.rows("SELECT id FROM accounts WHERE native='8888'")), (True, []))
        ctx.witness(INGRESS + "test_unknown_group_and_unknown_presence_fail_closed", name, closed)
