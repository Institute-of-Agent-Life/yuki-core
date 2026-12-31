"""Main reads every conversation Yuki has had: five of them on three platforms, asked for on the loopback Main wire.

A second Bot of hers hears one of the group messages too, one message is erased, and every conversation has moved to a
new context window since."""

import json
import sqlite3
import uuid
from contextlib import closing

from tests.harness.compact import call, reply
from tests.harness.group_names import OTHER, OTHER_KEY, Groups, space
from tests.harness.history_ledger import ids
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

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
            ask.end()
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
    kept = []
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
