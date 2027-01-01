"""A group's display name through the real gateway: messages and rename notices set it, and the directory finds
the group by it."""
import http.client
import json
import os
import select
import sqlite3
import time
import uuid
from contextlib import closing

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

BOT, OTHER = "100", "101"
KEY, OTHER_KEY = "group-names-synthetic-key", "group-names-other-synthetic-key"
NORMALIZER = "tests/unit/test_normalizer.py::"
METADATA = "tests/integration/test_space_metadata.py::"
# What a name observation may never touch: people, conversations, messages, turns, sends and routes.
PROTECTED = ("persons", "accounts", "assignments", "entries", "events", "accepted_sources", "executions",
             "model_attempts", "social_outbound", "recovered_groups", "contact_space_bindings")


def space(platform, group):
    return json.dumps([platform, "compact", str(group)], separators=(",", ":"))


class Groups:
    """An owner whose Bot 100 connects as SnowLuma does, and a second configured Bot 101."""

    def __init__(self, ctx, path, policies, catchup):
        self.ctx, self.o = ctx, Owner(ctx, path, 66)
        self.database = self.o.svc.data / "core.sqlite"
        self.mid = 30000
        with self.o.svc.running():
            other = self.o.op("account", "open", "qq", "compact", OTHER, 1, "--start", 1)
        with (self.o.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n'
                         + "".join('"%s"="%s"\n' % item for item in policies.items())
                         + "".join('[[qq.bots]]\nself_id="%s"\nstage=%s\ntoken_env="%s"\n' % (bot, json.dumps(stage), env)
                                   for bot, stage, env in ((BOT, self.o.bot["assignment"], "GROUP_NAMES_KEY"),
                                                           (OTHER, other["assignment"], "GROUP_NAMES_OTHER_KEY"))))
        self.environment = {**os.environ, "GROUP_NAMES_KEY": KEY, "GROUP_NAMES_OTHER_KEY": OTHER_KEY,
                            "ONEBOT_ACCESS_TOKEN": KEY, "ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS": str(catchup)}

    def running(self):
        return self.o.svc.running(environment=self.environment)

    def state(self):
        with closing(http.client.HTTPConnection(self.o.svc.address, timeout=5)) as client:
            client.request("GET", "/onebot/v11/snowluma/lifecycle-state", headers={"Authorization": "Bearer " + KEY})
            return json.loads(client.getresponse().read())

    def connect(self):
        self.o.until(lambda: not self.state()["connected"])
        peer = Peer(self.o.svc.address, BOT, KEY, path="/onebot/v11/snowluma/ws")
        self.o.until(lambda: self.state()["online"])
        return peer

    def passed(self, peer):
        """The core has handled every packet sent before this: it reads them in order, and a heartbeat writes nothing."""
        for online in (False, True):
            peer.send({"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": int(BOT),
                       "status": {"online": online, "good": online}, "interval": 30000})
            self.o.until(lambda: self.state()["online"] == online)

    def packet(self, group, text, user="200", **fields):
        self.mid += 1
        packet = {"post_type": "message", "self_id": int(BOT), "message_type": "group" if group else "private",
                  "sub_type": "normal" if group else "friend", "user_id": int(user), "message_id": self.mid,
                  "time": int(time.time()), "sender": {"nickname": "Alice"},
                  "message": [{"type": "text", "data": {"text": text}}], **fields}
        if group:
            packet["group_id"] = int(group)
        return packet

    def stored(self, packet):
        return self.o.rows("SELECT id,json_extract(envelope,'$.text'),json_type(envelope,'$.group_name') FROM events"
                           " WHERE source_key=?", str(packet["message_id"]))

    def deliver(self, peer, packet):
        peer.send(packet)
        return self.o.until(lambda: self.stored(packet))[0]

    def name(self, group, platform="qq"):
        """The group's stored name, or None while the core knows no such group."""
        rows = self.o.rows("SELECT name FROM contact_spaces WHERE space_key=?", space(platform, group))
        return rows[0][0] if rows else None

    def protected(self):
        return {table: self.o.rows("SELECT * FROM %s ORDER BY rowid" % table) for table in PROTECTED}


def messages(ctx):
    """What a message's native name does to its group, live and from the history a reconnection reads."""
    g = Groups(ctx, "group-names", dict.fromkeys(("801", "802", "803"), "open"), 3600)
    o = g.o
    leaver = str(uuid.uuid4())
    title, renamed, missed_name = "Native group title", "改过的群名", "断线期间的群名"
    with g.running():
        o.op("person", "create", leaver)
        o.op("account", "open", "qq", "compact", "202", 1, "--person", leaver, "--start", 1)
        with closing(g.connect()) as peer:
            named = g.packet("801", "hello", group_name=title)
            event, text, field = g.deliver(peer, named)
            ctx.equal("a group message's native name becomes its group's name, and its text stays the message",
                      (g.name("801"), text), (title, "hello"))
            ctx.equal("the name is the group's, never a field of the stored message", field, None)
            texts = [g.deliver(peer, g.packet("802", "hello"))[1], g.deliver(peer, g.packet(None, "hello"))[1]]
            ctx.equal("a message without a name, in a group or in private, names no group",
                      (texts, g.name("802"), o.rows("SELECT name FROM contact_spaces WHERE name<>''")),
                      (["hello"] * 2, "", [(title,)]))
            bad = g.deliver(peer, g.packet("803", "hello", group_name={"unexpected": "value"}))
            ctx.equal("a native name that is not text names no group, and its message is still stored",
                      (bad[1], g.name("803")), ("hello", ""))
            for fields in ({}, {"group_name": {"unexpected": "value"}}, {"group_name": " \n\x00 "}):
                g.deliver(peer, g.packet("801", "still here", **fields))
            ctx.equal("a later message with no usable name leaves the group's name", g.name("801"), title)
            peer.send({**named, "group_name": "不该生效"})
            g.passed(peer)
            ctx.equal("a redelivered message is the same event under another name, and renames nothing",
                      ([row[0] for row in g.stored(named)], g.name("801")), ([event], title))
            last = g.deliver(peer, g.packet("801", "me too", user="202", group_name=renamed))[0]
            ctx.equal("a later message's name replaces the group's name", g.name("801"), renamed)
            o.op("privacy", "forget", "group-name-erasure", leaver)
            o.until(lambda: o.rows("SELECT source FROM invalidated_sources WHERE source=?", last))
            ctx.equal("erasing the message that carried the name leaves the group its name", g.name("801"), renamed)
            current = g.packet("801", "before the drop", group_name=renamed)
            g.deliver(peer, current)
        with closing(g.connect()) as peer:
            missed = g.packet("801", "missed", group_name=missed_name, time=current["time"])
            for _ in range(40):
                action = peer.receive()
                mine = action["action"] == "get_group_msg_history" and action["params"]["group_id"] == 801
                peer.send({"echo": action["echo"], "status": "ok", "retcode": 0,
                           "data": {"messages": [missed] if mine else []}})
                if mine:
                    break
            o.until(lambda: g.stored(missed))
            ctx.equal("a message read back after a reconnection carries its group's name too",
                      (g.stored(missed)[0][1], g.name("801")), ("missed", missed_name))
    ctx.witness(NORMALIZER + "test_native_group_name_is_metadata_from_the_original_event",
                "a group message's native name becomes its group's name, and its text stays the message",
                "a message without a name, in a group or in private, names no group")
    ctx.witness(NORMALIZER + "test_non_text_native_group_name_does_not_become_a_display_name",
                "a native name that is not text names no group, and its message is still stored")
    return {"names": o.rows("SELECT space_key,name FROM contact_spaces ORDER BY space_key")}


def notices(ctx):
    """Rename notices, then the directory finding groups by the names they were given."""
    # The group is switched off throughout: a name is not admission.
    g = Groups(ctx, "space-names", {"40001": "paused"}, 0)
    o = g.o
    serial = 0

    def record(platform, group, name):
        nonlocal serial
        serial += 1
        account, bot = (o.user, o.bot) if platform == "qq" else telegram
        return o.op("ingress", "record", json.dumps({
            "source": "directory-%d" % serial, "native_id": "directory-%d" % serial, "account": account["account"],
            "bot_stage": bot["assignment"], "kind": "message", "space": space(platform, group), "occurred": 10,
            "observed": 10, "segments": [{"type": "text", "text": "hello"}], "group_name": name},
            ensure_ascii=False))["event"]

    with g.running():
        telegram = (o.op("account", "open", "telegram", "compact", "200", 1, "--person", o.actor, "--start", 1),
                    o.op("account", "open", "telegram", "compact", "9100", 1, "--start", 1))
        for platform in ("qq", "telegram"):
            record(platform, "40001", "original")

    def notice(peer, **changes):
        peer.send({"time": int(time.time()), "self_id": int(BOT), "post_type": "notice", "notice_type": "notify",
                   "sub_type": "group_name", "group_id": 40001, "user_id": 99112233, "name_new": "renamed", **changes})

    def names():
        return [g.name("40001"), g.name("40001", "telegram")]

    with g.running():
        with closing(g.connect()) as peer:
            before = g.protected()
            # Another connection holds the one writer: a notice that asked for it would stop this Bot's packets.
            with closing(sqlite3.connect(g.database, isolation_level=None)) as holder:
                for param, name, what in (("None", None, "no name"), ("", "", "an empty name"),
                                          (" \\n\\x00 ", " \n\x00 ", "a name of blanks and controls"),
                                          ("original", "original", "the name the group already has")):
                    holder.execute("BEGIN IMMEDIATE")
                    notice(peer, name_new=name)
                    g.passed(peer)
                    holder.execute("ROLLBACK")
                    ctx.equal("a rename notice with %s finishes while another writer holds the store" % what,
                              (names(), g.protected() == before), (["original"] * 2, True))
                    ctx.witness(METADATA + "test_missing_or_unchanged_space_name_never_acquires_a_writer[%s]" % param,
                                "a rename notice with %s finishes while another writer holds the store" % what)
            notice(peer, name_new=" new\n native\x00name ")
            g.passed(peer)
            ctx.equal("a rename notice names the known group in one clean line and changes nothing else, its switch included",
                      (names(), g.protected() == before), (["new native name", "original"], True))
            ctx.witness(METADATA + "test_native_space_name_preserves_original_subject_and_admission[qq]",
                        "a rename notice names the known group in one clean line and changes nothing else, its switch included")
            notice(peer)
            g.passed(peer)
            ctx.equal("a QQ rename leaves another platform's group of the same number its name", names(), ["renamed", "original"])
            ctx.check("a rename makes no person of its operator, and no message, turn or send", g.protected() == before)
            ctx.check("a rename asks the platform for nothing", select.select([peer.socket], [], [], 0.4)[0] == [])
            ctx.witness(METADATA + "test_qq_notice_uses_original_presence_without_model_member_probe_or_operator_person",
                        "a QQ rename leaves another platform's group of the same number its name",
                        "a rename makes no person of its operator, and no message, turn or send",
                        "a rename asks the platform for nothing")
            spaces = o.rows("SELECT * FROM contact_spaces ORDER BY id")
            for n, (what, changes) in enumerate((
                    ("another notify notice", {"sub_type": "poke"}), ("another notice type", {"notice_type": "group_card"}),
                    ("a notice for an unknown group", {"group_id": 989898}), ("a notice without a name", {"name_new": None}),
                    ("a notice of another Bot", {"self_id": int(OTHER)}))):
                notice(peer, **{"name_new": "not this", **changes})
                if "self_id" in changes:
                    ctx.equal("a connection that speaks for another Bot is closed", peer.receive(), None)
                else:
                    g.passed(peer)
                ctx.equal(what + " names no group and adds none",
                          (o.rows("SELECT * FROM contact_spaces ORDER BY id") == spaces, g.protected() == before), (True, True))
                ctx.witness(METADATA + "test_other_notices_or_missing_original_group_do_not_update_names[changes%d]" % n,
                            what + " names no group and adds none")
        # A notice needs a connection, and neither an unregistered peer nor another Bot gets this Bot's.
        ctx.rejects("a peer without this Bot's key gets no connection to send a notice on", ValueError,
                    lambda: Peer(o.svc.address, BOT, OTHER_KEY))
        ctx.rejects("another Bot cannot take this Bot's connection", ValueError,
                    lambda: Peer(o.svc.address, BOT, KEY, claimed=OTHER))
        ctx.equal("the group keeps its name after the refused connections", names(), ["renamed", "original"])
        ctx.witness(METADATA + "test_notice_cannot_borrow_another_registered_bot_presence",
                    "a peer without this Bot's key gets no connection to send a notice on",
                    "another Bot cannot take this Bot's connection",
                    "the group keeps its name after the refused connections")
        with closing(g.connect()) as peer:
            legacy(ctx, g, peer, notice, record)
        events = [record("telegram" if n % 2 else "qq", "directory-%d" % n if n % 2 else 50000 + n, "同名群")
                  for n in range(48)]
    expected = sorted(outcome.space(o, event) for event in events[1::2])
    return directory(ctx, g, expected)


def legacy(ctx, g, peer, notice, record):
    """Groups stored by an earlier reader under the bare number say nothing of the account space they were in."""
    o = g.o
    home, = o.rows("SELECT a.namespace FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.id=?",
                   o.bot["assignment"])[0]
    with closing(sqlite3.connect(g.database, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        for native, spaces in (("40077", ["another"]), ("40078", [home]), ("40079", [home, "another"]), ("40080", [])):
            db.execute("INSERT INTO entries(id,scope,space) VALUES(?,'group',?)", ("legacy-" + native, native))
            db.execute("UPDATE contact_spaces SET name='original' WHERE space_key=?", (native,))
            for namespace in spaces:
                account = "legacy-%s-%s" % (native, namespace)
                db.execute("INSERT INTO accounts(id,platform,namespace,native) VALUES(?,'qq',?,?)", (account, namespace, native + "1"))
                db.execute("INSERT INTO events(source_scope,source_key,entry_id,account_id,bot_stage,observed_at,envelope,mentions)"
                           " VALUES('legacy',?,?,?,?,10,'{\"kind\":\"data\"}','[]')",
                           (account, "legacy-" + native, account, o.bot["assignment"]))
    for native in ("40077", "40078", "40079", "40080"):
        notice(peer, group_id=int(native), name_new="旧群新名")
        g.passed(peer)
    ctx.equal("a rename reaches a group stored by its bare number only when all it received came through this Bot's account space",
              o.rows("SELECT space_key,name FROM contact_spaces WHERE space_key IN('40077','40078','40079','40080') ORDER BY space_key"),
              [("40077", "original"), ("40078", "旧群新名"), ("40079", "original"), ("40080", "original")])
    events = [record("qq", native, "消息里的群名") for native in ("40078", "40079")]
    ctx.equal("a message is stored in the old group and renames it only on the same proof",
              (o.rows("SELECT entry_id FROM events WHERE id IN(?,?) ORDER BY entry_id", *events),
               o.rows("SELECT space_key,name FROM contact_spaces WHERE space_key IN('40078','40079') ORDER BY space_key")),
              ([("legacy-40078",), ("legacy-40079",)], [("40078", "消息里的群名"), ("40079", "original")]))


def directory(ctx, g, expected):
    """find_contacts by group name: 24 groups on each of two platforms share one, and one was renamed by its notice."""
    o = g.o
    with Recorder() as model:
        o.config(model, "root_tool_calls=16\nresult_page_budget=32000\n", binding=False)
        with g.running():
            event = o.human("哪些群叫同名群")
            _, q = o.wire(model)

            def ask(*queries):
                nonlocal q
                calls = [call(str(uuid.uuid4()), "find_contacts", query) for query in queries]
                reply(q, calls=calls)
                wire, q = o.wire(model)
                read = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
                return [read[c["id"]] for c in calls]

            shared = {"type": "group", "name": "同名群", "platform": "telegram"}
            pages, cursor = [], {}
            while len(pages) < 5:
                (page,) = ask({**shared, "limit": 7, **cursor})
                pages.append(page)
                if "next_cursor" not in page:
                    break
                cursor = {"cursor": page["next_cursor"]}
            whole, long_name, notice_name, old_name = ask(
                {**shared, "limit": 30}, {"type": "group", "name": "群" * 128},
                {"type": "group", "name": "renamed"}, {"type": "group", "name": "new native name"})
            reply(q, "")
            o.finished(event)
    ctx.write("group-name-directory.json", {"pages": pages, "whole": whole, "renamed": notice_name})
    ids = [[item["id"] for item in page["items"]] for page in pages]
    ctx.equal("groups found by name on one platform page in order, seven at a time, until every one is listed",
              (ids, [len(page) for page in ids]), ([expected[n:n + 7] for n in range(0, 24, 7)], [7, 7, 7, 3]))
    ctx.check("every group of a page is a group on the platform asked for",
              all(item["type"] == "group" and item["entries"] and {e["platform"] for e in item["entries"]} == {"telegram"}
                  for page in pages for item in page["items"]))
    ctx.equal("a page that holds every match has no next one",
              ([item["id"] for item in whole["items"]], "next_cursor" in whole), (expected, False))
    ctx.equal("a name of 128 characters that no group has finds none", long_name["items"], [])
    ctx.equal("the directory sends nothing", o.rows("SELECT count(*) FROM social_outbound"), [(0,)])
    ctx.equal("a renamed group is listed under its new name and no longer under the old",
              ([(item["name"], item["entries"][0]["platform"]) for item in notice_name["items"]], old_name["items"]),
              ([("renamed", "qq")], []))
    ctx.witness("tests/integration/test_history_directory.py::"
                "test_group_name_and_platform_filter_precede_paging_and_all_pages_are_reachable",
                "groups found by name on one platform page in order, seven at a time, until every one is listed",
                "every group of a page is a group on the platform asked for",
                "a page that holds every match has no next one",
                "a name of 128 characters that no group has finds none",
                "the directory sends nothing")
    return {"groups": len(expected), "pages": len(pages)}
