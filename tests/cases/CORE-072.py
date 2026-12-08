"""QQ official and OneBot routing on the real Rust owner: a Bot's key switches only after the new
connection proves it is that Bot, and the old connection's late events are refused while its
in-flight receipts still settle; official and OneBot IDs stay in their own namespaces; every image
leaves as its own message with its own receipt; and a group switched off refuses plugin commands
and new sends."""

import json
import os
import select
import sqlite3
import struct
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing

from tests.harness import CaseFailure
from tests.harness.compact import Owner
from tests.peers.onebot.peer import Peer

BOT = "100"
OTHER = "101"
NAMESPACE = "compact"
APP = "102000001"  # a synthetic official AppID
# Synthetic keys. None of them may appear in an artifact or in the database.
KEYS = {
    "env": "core072-environment-synthetic-key",
    "first": "core072-first-synthetic-key",
    "second": "core072-second-synthetic-key",
    "foreign": "core072-foreign-synthetic-key",
    "other": "core072-other-synthetic-key",
}
# The admin forms of the group switch; the short aliases stay outside the core (CORE-056).
OFF, ON = "/ai admin group current disable", "/ai admin group current enable"
MEMBER = "00000000-0000-4000-8000-000000000721"
OFFICIAL_PERSON = "00000000-0000-4000-8000-000000000722"


def space(platform, namespace, group):
    return json.dumps([platform, namespace, group], separators=(",", ":"))


def png(rgb):
    """A bounded synthetic 1x1 picture."""
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" + bytes(rgb))) + chunk(b"IEND", b""))


def ack(peer, frame, data=None, status="ok", retcode=0):
    peer.send({"echo": frame.get("echo"), "status": status, "retcode": retcode,
               "data": {} if data is None else data})


def expect(peer, action):
    """The next frame with this action; any other frame the core sends meanwhile is answered."""
    while True:
        frame = peer.receive()
        if frame is None:
            raise AssertionError("connection closed before " + action)
        if frame.get("action") == action:
            return frame
        ack(peer, frame)


def quiet(peer, seconds=0.4):
    return select.select([peer.socket], [], [], seconds)[0] == []


def layout(frames):
    return [[segment["type"] for segment in frame["params"]["message"]] for frame in frames]


class Scene:
    def __init__(self, ctx):
        self.ctx = ctx
        self.o = Owner(ctx, "core072", 66)
        self.data = self.o.svc.data
        self.mid = 7000
        o = self.o
        with o.svc.running():
            self.other = o.op("account", "open", "qq", NAMESPACE, OTHER, 1, "--start", 1)
            o.op("person", "create", MEMBER)
            self.member = o.op("account", "open", "qq", NAMESPACE, "201", 1, "--person", MEMBER, "--start", 1)
            o.op("person", "set-admin", o.actor, "true")
            o.op("person", "create", OFFICIAL_PERSON)
            self.official_bot = o.op("account", "open", "qq_official", APP, BOT, 1, "--start", 1)
            self.official_user = o.op("account", "open", "qq_official", APP, "200", 1,
                                      "--person", OFFICIAL_PERSON, "--start", 1)
        (self.data / "qq-keys").mkdir()
        (self.data / "qq-keys/100.key").write_text(KEYS["first"] + "\n", encoding="utf-8")
        fixtures = self.data / "media-inputs/fixtures"
        fixtures.mkdir(parents=True)
        for name, rgb in (("a.png", (255, 0, 0)), ("b.png", (0, 0, 255)), ("c.png", (0, 255, 0)),
                          ("d.png", (9, 9, 9))):
            (fixtures / name).write_bytes(png(rgb))
        (fixtures / "report.txt").write_bytes(b"synthetic report")
        self.plugin = ctx.working / "game-plugin"
        self.plugin.mkdir()
        argv = [str(ctx.root / "tests/peers/host/peer.py"), str(self.plugin), str(ctx.root / "sdk/python")]
        self.base = (self.data / "yuki.toml").read_text(encoding="utf-8") + (
            "\n[media]\ngateway_transfer_directory=" + json.dumps(str(self.data / "media-transfer")) + "\n"
            + '\n[[plugins]]\nid="game"\nnamespace="game.fixture"\nprogram=' + json.dumps(sys.executable)
            + "\nargs=" + json.dumps(argv) + '\ngrants=["command.invoke"]\ncommands=["/game"]\n')
        self.env = {**os.environ, "CORE072_KEY": KEYS["env"], "CORE072_OTHER_KEY": KEYS["other"]}
        self.key = KEYS["env"]

    def configure(self, source):
        """The QQ section, with Bot 100's key from the environment or from the key file."""
        first = 'token_env="CORE072_KEY"' if source == "env" else 'token_file="qq-keys/100.key"'
        self.key = KEYS["env"] if source == "env" else (self.data / "qq-keys/100.key").read_text().strip()
        (self.data / "yuki.toml").write_text(
            self.base + f'\n[qq]\nnamespace="{NAMESPACE}"\ndesignated_ingress="{BOT}"\n'
            '[qq.groups]\n"700"="open"\n"701"="open"\n"702"="open"\n'
            f'[[qq.bots]]\nself_id="{BOT}"\nstage={json.dumps(self.o.bot["assignment"])}\n{first}\n'
            f'[[qq.bots]]\nself_id="{OTHER}"\nstage={json.dumps(self.other["assignment"])}\n'
            'token_env="CORE072_OTHER_KEY"\n', encoding="utf-8")

    def op(self, *args, name=None):
        return self.o.svc.command("operator", *map(str, args), name=name)

    def refuse(self, name, *args):
        return self.o.svc.command("operator", *map(str, args), accepted=False, name=name)

    def rows(self, sql, *args):
        return self.o.rows(sql, *args)

    def until(self, fn):
        return self.o.until(fn)

    def status(self, bot=BOT):
        return self.op("qq", "status", bot)

    def connect(self, key):
        peer = Peer(self.o.svc.address, BOT, key)
        self.until(lambda: self.status()["online"])
        return peer

    def packet(self, text, *, group="700", user="200", private=False, nickname="Alice"):
        self.mid += 1
        frame = {"post_type": "message", "self_id": int(BOT), "message_type": "private" if private else "group",
                 "user_id": int(user), "message_id": self.mid, "time": 1_700_000_000 + self.mid,
                 "sender": {"nickname": nickname, "card": nickname},
                 "message": [{"type": "text", "data": {"text": text}}]}
        if not private:
            frame["group_id"] = int(group)
        return frame

    def event(self, mid):
        return self.rows("SELECT id FROM events WHERE source_key=? AND bot_stage=?", str(mid),
                         self.o.bot["assignment"])

    def trigger(self, peer, text, **where):
        """An accepted message through the gateway, and the execution that claims it."""
        frame = self.packet(text, **where)
        peer.send(frame)
        event = self.until(lambda: self.event(frame["message_id"]))[0][0]
        return frame, event, self.op("ingress", "claim", event, name="claim the gateway message")["execution"]

    def intent(self, execution, operation, payload):
        self.op("effect", "intent", execution, operation, self.o.actor, "external", "send",
                json.dumps(payload, ensure_ascii=False), name="record the send intent " + operation)

    def deliver(self, execution, operation):
        return self.op("social", "deliver", execution, operation, self.o.actor,
                       name="deliver the send " + operation)


def namespace(s):
    """Fail 2: an official Bot and OneBot with the same numbers never share an account, an entry, a
    locator or a native message position."""
    ctx, o = s.ctx, s.o
    onebot_space, official_space = space("qq", NAMESPACE, "700"), space("qq_official", APP, "700")

    def frame(source, account, stage, where, text):
        return json.dumps({"source": source, "native_id": source, "account": account, "bot_stage": stage,
                           "space": where, "occurred": 1000, "observed": 1000, "kind": "message",
                           "sender": {"nickname": "Alice"}, "segments": [{"type": "text", "text": text}]},
                          ensure_ascii=False)

    onebot_stage, official_stage = o.bot["assignment"], s.official_bot["assignment"]
    with o.svc.running():
        onebot = s.op("ingress", "record", frame("5001", o.user["account"], onebot_stage, onebot_space, "OneBot 5001"),
                      name="record OneBot message 5001")["event"]
        official = s.op("ingress", "record", frame("5001", s.official_user["account"], official_stage, official_space,
                                                   "official 5001"), name="record official message 5001")["event"]
        s.refuse("an official Bot's frame cannot claim the OneBot group with the same number",
                 "ingress", "record", frame("5002", s.official_user["account"], official_stage, onebot_space, "x"))
        s.refuse("a OneBot frame cannot claim the official group with the same number",
                 "ingress", "record", frame("5003", o.user["account"], onebot_stage, official_space, "x"))
    ctx.check("the same message number from both Bots is two events", onebot != official)
    entries = s.rows("SELECT e.id,d.space FROM events e JOIN entries d ON d.id=e.entry_id WHERE e.id IN(?,?) ORDER BY e.id",
                     onebot, official)
    ctx.equal("each event stays in its own platform's group", [json.loads(r[1]) for r in entries],
              [["qq", NAMESPACE, "700"], ["qq_official", APP, "700"]])
    ctx.equal("refused frames left no event", s.rows("SELECT count(*) FROM events WHERE source_key IN('5002','5003')"),
              [(0,)])
    locators = s.rows("SELECT event_id,receiver,native_id FROM event_locators WHERE native_id='5001' ORDER BY event_id")
    ctx.equal("each native ID is keyed by its own receiving Bot",
              [(r[0] == onebot, r[1], r[2]) for r in locators],
              [(True, onebot_stage, "5001"), (False, official_stage, "5001")])
    actors = s.rows("SELECT a.platform,a.namespace,e.raw_actor FROM events e JOIN accounts a ON a.id=e.account_id "
                    "WHERE e.id IN(?,?) ORDER BY e.id", onebot, official)
    ctx.equal("an openid is never the OneBot account or person with the same number", actors,
              [("qq", NAMESPACE, o.actor), ("qq_official", APP, OFFICIAL_PERSON)])
    ctx.equal("no OneBot event gains an official message position",
              s.rows("SELECT count(*) FROM qq_official_messages"), [(0,)])
    # The store itself keeps official positions to official Bots: try it on a copy of the database.
    copy = s.ctx.working / "namespace-copy.sqlite"
    with closing(sqlite3.connect((s.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    columns = "stage,message_id,chat_kind,chat_id,direction,ref_idx,created_at"
    with closing(sqlite3.connect(copy)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"INSERT INTO qq_official_messages({columns}) VALUES(?,?,?,?,?,?,?)",
                   (official_stage, "5001", "group", "700", "inbound", "REFIDX_1", 1000))
        ctx.rejects("an official message position cannot name a OneBot receiver", sqlite3.DatabaseError,
                    lambda: db.execute(f"INSERT INTO qq_official_messages({columns}) VALUES(?,?,?,?,?,?,?)",
                                       (onebot_stage, "5001", "group", "700", "inbound", "REFIDX_1", 1000)))
        ctx.rejects("one official Bot keeps one position per platform message", sqlite3.DatabaseError,
                    lambda: db.execute(f"INSERT INTO qq_official_messages({columns}) VALUES(?,?,?,?,?,?,?)",
                                       (official_stage, "5001", "c2c", "200", "inbound", None, 1001)))
        indexes = sorted(r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='qq_official_messages' AND sql IS NOT NULL"))
    ctx.equal("the three 0157 lookups keep their partial indexes", indexes,
              ["qq_official_messages_inbound", "qq_official_messages_ref", "qq_official_messages_reply"])
    return {"onebot": {"space": json.loads(entries[0][1]), "receiver_is_onebot_stage": True, "native_id": "5001"},
            "official": {"space": json.loads(entries[1][1]), "receiver_is_official_stage": True, "native_id": "5001"},
            "cross_namespace_frames": "refused", "official_positions_backfilled": 0,
            "official_live_behaviour": {"status": "pending", "reason": "live witness: no real open-platform sample"}}


def images(s):
    """Fail 3: text, image, text are three effects; an unknown middle image is never sent again."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    with o.svc.running(environment=s.env), ExitStack() as stack, ThreadPoolExecutor(1) as pool:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        trigger, event, execution = s.trigger(peer, "send me pictures", group="702")
        for name, picture in (("pic-a", "a.png"), ("pic-b", "b.png"), ("pic-c", "c.png"), ("pic-d", "d.png")):
            s.op("social", "bind-media", execution, o.actor, name, "image", picture, "fixtures/" + picture,
                 name="bind the synthetic picture " + name)

        def send(operation, payload, answers):
            s.intent(execution, operation, payload)
            pending = pool.submit(s.deliver, execution, operation)
            frames = []
            for answer in answers:
                frames.append(expect(peer, "send_group_msg"))
                ack(peer, frames[-1], answer)
            return frames, pending.result(timeout=15)

        first, receipt = send("text-image", {"text": "前面", "file": {"artifact_id": "pic-a"}},
                              [{"message_id": 8101}, {}])
        third, after = send("text-after", {"text": "后面"}, [{"message_id": 8103}])
        wire = first + third
        ctx.equal("text, image, text leave as three messages", layout(wire), [["text"], ["image"], ["text"]])
        ctx.equal("the image message carries no caption",
                  [f["params"]["message"][0]["data"].get("text") for f in wire], ["前面", None, "后面"])
        ctx.equal("the text before the image is confirmed and the image's own outcome is unknown",
                  [p["state"] for p in receipt["parts"]], ["confirmed", "unknown"])
        ctx.equal("the text after the image is its own confirmed send", [p["state"] for p in after["parts"]],
                  ["confirmed"])
        children = [p["child"] for p in receipt["parts"]] + [p["child"] for p in after["parts"]]
        ctx.equal("each message is its own effect with its own receipt",
                  s.rows("SELECT count(DISTINCT child) FROM social_part_receipts WHERE namespace=? AND child IN(?,?,?)",
                         execution, *children), [(3,)])
        ctx.equal("the picture's frozen version belongs to the image message alone",
                  s.rows("SELECT child FROM social_part_versions WHERE namespace=? AND child IN(?,?)", execution,
                         *children[:2]), [(children[1],)])
        replay = s.deliver(execution, "text-image")
        ctx.equal("a replay after the unknown image returns the original receipt", replay["parts"], receipt["parts"])
        ctx.check("a replay after the unknown image sends nothing again", quiet(peer))

        quoted, _ = send("quoted-image", {"text": "@Alice 看这个", "file": {"artifact_id": "pic-b"},
                                          "reply_to": event}, [{"message_id": 8104}, {"message_id": 8105}])
        ctx.equal("the quote and the @ stay on the first message, the image follows alone", layout(quoted),
                  [["reply", "at", "text"], ["image"]])
        ctx.equal("the quote names the original message", quoted[0]["params"]["message"][0]["data"]["id"],
                  str(trigger["message_id"]))
        alone, _ = send("image-only", {"file": {"artifact_id": "pic-c"}, "reply_to": event}, [{"message_id": 8106}])
        ctx.equal("a picture alone stays one message and keeps its quote", layout(alone), [["reply", "image"]])
        lines, _ = send("lines-image", {"text": "第一句\n第二句", "file": {"artifact_id": "pic-d"}},
                        [{"message_id": 8107}, {"message_id": 8108}, {"message_id": 8109}])
        ctx.equal("text lines split as usual before the picture", layout(lines), [["text"], ["text"], ["image"]])

        # The sending Bot's own name is never turned into a mention of itself.
        peer.send(s.packet("Yuki is here", group="702", user=BOT, nickname="Yuki"))
        marker = s.packet("after Yuki's own line", group="702")
        peer.send(marker)
        s.until(lambda: s.event(marker["message_id"]))
        named, _ = send("own-name", {"text": "@Yuki 你好"}, [{"message_id": 8110}])
        ctx.equal("a name never selects the sending Bot itself", named[0]["params"]["message"],
                  [{"type": "text", "data": {"text": "@Yuki 你好"}}])

        _, _, private = s.trigger(peer, "send me the report", private=True)
        s.op("social", "bind-media", private, o.actor, "doc-p", "file", "report.txt", "fixtures/report.txt",
             name="bind the private report")
        s.intent(private, "private-file", {"file": {"artifact_id": "doc-p"}})
        pending = pool.submit(s.deliver, private, "private-file")
        file = expect(peer, "send_private_msg")
        ctx.equal("a private file is one send_private_msg file segment",
                  [(x["type"], x["data"]["name"]) for x in file["params"]["message"]], [("file", "report.txt")])
        ack(peer, file, {"message_id": 8201})
        private_receipt = pending.result(timeout=15)
        ctx.equal("a private file's receipt keeps its original message_id",
                  [(p["state"], p["locator"]) for p in private_receipt["parts"]], [("confirmed", "8201")])

        s.op("social", "bind-media", execution, o.actor, "doc-g", "file", "report.txt", "fixtures/report.txt",
             name="bind the group report")
        s.intent(execution, "group-file", {"file": {"artifact_id": "doc-g"}})
        pending = pool.submit(s.deliver, execution, "group-file")
        upload = expect(peer, "upload_group_file")
        ack(peer, upload, {"file_id": "/core072-group-file"})
        group_receipt = pending.result(timeout=15)
        ctx.equal("a group file stays an upload whose receipt has no message ID",
                  [(p["state"], p["locator"]) for p in group_receipt["parts"]], [("confirmed", None)])
        ctx.equal("the group file's file_id stays on its original outbound record",
                  s.rows("SELECT file_id FROM social_outbound WHERE namespace=? AND child=?", execution,
                         group_receipt["parts"][0]["child"]), [("/core072-group-file",)])
    return {"text_image_text": {"layout": layout(wire), "parts": [p["state"] for p in receipt["parts"]]
                                + [p["state"] for p in after["parts"]], "replay_sent": 0},
            "quote_and_mention": layout(quoted), "image_only": layout(alone), "lines_then_image": layout(lines),
            "own_name": named[0]["params"]["message"],
            "private_file": {"action": file["action"], "locator": private_receipt["parts"][0]["locator"]},
            "group_file": {"action": upload["action"], "file_id": "/core072-group-file"},
            "gateway_plugin_platforms": {"status": "pending",
                                         "reason": "gateway plugins plan their own parts over the frozen plugin wire"}}


def disabled(s):
    """Fail 4: once a superuser switches a group off, its plugin commands and new sends are refused."""
    ctx, o = s.ctx, s.o
    s.configure("env")

    def invoked():
        log = s.plugin / "observed.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [json.loads(x)["params"]["arguments"]["text"] for x in lines
                if json.loads(x).get("kind") == "method" and json.loads(x).get("method") == "command.invoke"]

    def replied(peer):
        frame = expect(peer, "send_group_msg")
        ack(peer, frame, {"message_id": 9000 + s.mid})
        return frame["params"]["message"]

    def route():
        return s.rows("SELECT stage,enabled FROM recovered_groups WHERE namespace=? AND native_group='700'", NAMESPACE)

    with o.svc.running(environment=s.env), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))
        peer.send(s.packet("/game start", user="201"))
        s.until(lambda: invoked() == ["/game start"])
        _, _, execution = s.trigger(peer, "an ordinary line before the switch")
        peer.send(s.packet(OFF, user="201"))
        ctx.equal("a member who is not a superuser cannot switch the group off", replied(peer),
                  "group control: denied")
        ctx.equal("the refused switch leaves the group open", route(), [])
        peer.send(s.packet(OFF, user="200"))
        ctx.equal("the superuser's disable closes the group", replied(peer), "group control: disabled")
        ctx.equal("the group's one switch is off on its original receiver", route(), [(o.bot["assignment"], 0)])
        late = s.packet("/game again", user="201")
        peer.send(late)
        marker = s.packet("a private line after the switch", private=True)
        peer.send(marker)
        s.until(lambda: s.event(marker["message_id"]))
        ctx.equal("a plugin command in the closed group is not admitted", s.event(late["message_id"]), [])
        ctx.equal("the closed group routes no plugin command",
                  s.rows("SELECT count(*) FROM host_command_events WHERE plugin='game'"), [(1,)])
        ctx.equal("the plugin was asked only while the group was open", invoked(), ["/game start"])
        s.intent(execution, "after-off", {"text": "关群后的新消息"})
        s.refuse("a new send to the closed group is refused", "social", "deliver", execution, "after-off", o.actor)
        ctx.check("nothing reaches the closed group's wire", quiet(peer))
        ctx.equal("the refused send never left its intent",
                  s.rows("SELECT state FROM operations WHERE namespace=? AND operation_id='after-off'", execution),
                  [("intent",)])
        peer.send(s.packet(ON, user="200"))
        probe = expect(peer, "get_group_member_info")
        ack(peer, probe, {"user_id": int(BOT), "group_id": 700})
        ctx.equal("enable opens the group through recovery", replied(peer), "group recovery: enabled")
        ctx.equal("the group's one switch is on again", route(), [(o.bot["assignment"], 1)])
        peer.send(s.packet("/game resume", user="201"))
        s.until(lambda: invoked() == ["/game start", "/game resume"])
    return {"denied_member_switch": "group control: denied", "closed_by_superuser": True,
            "closed_group": {"plugin_command_admitted": False, "plugin_invocations": 1, "new_send": "refused",
                             "wire_frames": 0},
            "reopened": {"reply": "group recovery: enabled", "plugin_invocations": 2},
            "short_aliases": {"status": "pending",
                              "reason": "#734 reads /ai off and /ai on; the v3.2 ruling adds no alias and CORE-056 keeps /ai on inert"},
            "plugin_platform_spaces": {"status": "pending",
                                       "reason": "a gateway plugin's own Space has no enabled switch in the core"}}


def credentials(s):
    """Fail 1: a key switches only after the new connection proves it is the Bot; the old
    connection's late events are refused and its in-flight receipt stays with the original Bot."""
    ctx, o = s.ctx, s.o
    keys = s.data / "qq-keys"
    s.configure("file")
    address = None
    with o.svc.running(environment=s.env), ExitStack() as stack, ThreadPoolExecutor(1) as pool:
        address = o.svc.address
        old = s.connect(KEYS["first"])
        stack.callback(old.close)
        start = s.status()
        ctx.equal("the key file starts the Bot's first generation",
                  [start["online"], start["generation"], start["credential"], start["staged"]], [True, 1, "file", False])
        _, _, execution = s.trigger(old, "switch fixture", group="701")
        s.intent(execution, "in-flight", {"text": "在途的回条"})
        pending = pool.submit(s.deliver, execution, "in-flight")
        sent = expect(old, "send_group_msg")
        (keys / "100.next").write_text(KEYS["second"] + "\n", encoding="utf-8")
        staged = s.op("qq", "rotate", BOT, "qq-keys/100.next")
        ctx.equal("a staged key does not change the generation", [staged["generation"], staged["staged"]], [1, True])
        kept = s.packet("the current connection while a key is staged", group="701")
        old.send(kept)
        s.until(lambda: s.event(kept["message_id"]))
        new = Peer(address, BOT, KEYS["second"])
        stack.callback(new.close)
        login = new.receive()
        ctx.equal("the new connection is first asked who it is", login["action"], "get_login_info")
        early = s.packet("the candidate before its identity", group="701")
        new.send(early)
        ack(new, login, {"user_id": int(BOT), "nickname": "Yuki"})
        switched = s.until(lambda: (st := s.status())["generation"] == 2 and st)
        ctx.equal("the verified connection takes the next generation",
                  [switched["online"], switched["staged"], switched["last_switch"]], [True, False, "switched"])
        late = s.packet("late from the old connection", group="701")
        old.send(late)
        s.until(lambda: s.status()["late_events_refused"] == 1)
        ctx.equal("a late event from the old connection is not accepted", s.event(late["message_id"]), [])
        ctx.equal("a candidate's event before its identity is not accepted", s.event(early["message_id"]), [])
        ack(new, sent, {"message_id": 9999})
        fresh = s.packet("the new connection after the switch", group="701")
        new.send(fresh)
        s.until(lambda: s.event(fresh["message_id"]))
        ctx.equal("the in-flight part takes no receipt from the new connection",
                  s.rows("SELECT locator FROM social_parts WHERE namespace=? AND operation_id='in-flight'", execution),
                  [(None,)])
        ack(old, sent, {"message_id": 7300})
        pending.result(timeout=15)
        settled = s.until(lambda: (r := s.op("social", "inspect", execution, "in-flight", o.actor,
                                             name="inspect the in-flight send"))["parts"][0]["state"] == "confirmed" and r)
        ctx.equal("the in-flight receipt settles on the original Bot from its own connection",
                  [settled["stage"], settled["parts"][0]["locator"]], [o.bot["assignment"], "7300"])
        ctx.rejects("the old key is refused after the switch", ValueError, lambda: Peer(address, BOT, KEYS["first"]))
        ctx.equal("the key file holds the switched key", (keys / "100.key").read_text().strip() == KEYS["second"], True)

        (keys / "100.bad").write_text(KEYS["foreign"], encoding="utf-8")
        s.op("qq", "rotate", BOT, "qq-keys/100.bad")
        foreign = Peer(address, BOT, KEYS["foreign"])
        stack.callback(foreign.close)
        login = foreign.receive()
        ack(foreign, login, {"user_id": 999, "nickname": "someone else"})
        failed = s.until(lambda: (st := s.status())["last_switch"] == "identity_mismatch" and st)
        ctx.equal("a key whose connection is another account switches nothing",
                  [failed["generation"], failed["staged"], failed["online"]], [2, False, True])
        ctx.rejects("the refused key is not kept", ValueError, lambda: Peer(address, BOT, KEYS["foreign"]))
        s.intent(execution, "after-failed", {"text": "换钥失败之后"})
        pending = pool.submit(s.deliver, execution, "after-failed")
        frame = expect(new, "send_group_msg")
        ack(new, frame, {"message_id": 7301})
        after = pending.result(timeout=15)
        ctx.equal("after a failed switch the Bot still sends through its verified connection",
                  [(p["state"], p["locator"]) for p in after["parts"]], [("confirmed", "7301")])
        ctx.equal("a failed switch leaves the key file alone", (keys / "100.key").read_text().strip() == KEYS["second"],
                  True)
        s.refuse("an environment key changes only on restart", "qq", "rotate", OTHER, "qq-keys/100.next")
    with o.svc.running(environment=s.env), ExitStack() as stack:
        address = o.svc.address
        ctx.rejects("after a restart the old key stays refused", ValueError, lambda: Peer(address, BOT, KEYS["first"]))
        again = s.connect(KEYS["second"])
        stack.callback(again.close)
        restarted = s.status()
        ctx.equal("after a restart the switched key starts the Bot", [restarted["online"], restarted["credential"]],
                  [True, "file"])
    return {"start": {k: start[k] for k in ("generation", "credential", "staged")},
            "staged": {k: staged[k] for k in ("generation", "staged")},
            "switched": {k: switched[k] for k in ("generation", "staged", "last_switch")},
            "old_connection": {"late_event": "refused", "in_flight_receipt": "confirmed on the original Bot",
                               "receipt_from_new_connection": "ignored", "old_key_after_switch": "refused"},
            "candidate_event_before_identity": "refused",
            "failed_switch": {k: failed[k] for k in ("generation", "staged", "last_switch")},
            "environment_key": "restart-only", "after_restart": {"credential": restarted["credential"]}}


def review(ctx):
    path = ctx.root / "baseline/v4/qq-routing-72/domain-source-review.json"
    body = json.loads(path.read_bytes())
    rulings = (ctx.root / "docs/taskbook/v4.1/上游差異與重構裁決表-v4.1.md").read_text(encoding="utf-8")
    ctx.equal("the review covers every PR the card names", [p["number"] for p in body["pull_requests"]],
              [619, 715, 734, 738, 756])
    for pr in body["pull_requests"]:
        ctx.check(f"#{pr['number']} merge commit is the one the rulings pin", pr["merge_commit"] in rulings)
        for finding in pr["findings"]:
            ctx.check(f"#{pr['number']} finding has a verified or pending status with its reason",
                      finding["status"] == "verified" or (finding["status"] == "pending" and finding.get("reason")))
    lock = json.loads((ctx.root / "baseline/v4/upstream-0171.lock.json").read_bytes())
    pinned = {m["version"]: m["blob_sha"] for m in lock["migrations"]}
    ctx.equal("the reviewed migration is the pinned 0157", body["migrations"][0]["blob_sha"], pinned["0157"])
    return body


def secrets(ctx, s):
    """No key reaches an artifact or the database."""
    leaked = []
    for path in sorted(ctx.output.rglob("*")):
        if path.is_file():
            raw = path.read_bytes()
            leaked += [path.name for key in KEYS.values() if key.encode() in raw]
    for name in ("core.sqlite", "core.sqlite-wal"):
        path = s.data / name
        if path.is_file():
            raw = path.read_bytes()
            leaked += [name for key in KEYS.values() if key.encode() in raw]
    ctx.equal("no synthetic key appears in an artifact or the database", leaked, [])


def run(ctx):
    s = Scene(ctx)
    source = review(ctx)
    ctx.write("domain-source-review.json", source)
    evidence = {}
    failures = []
    # Each fail condition runs on its own groups; a red run reports every section's first failure.
    for name, section, artifact in ((2, namespace, "qq-native-namespace.json"), (3, images, "image-part-effects.json"),
                                    (4, disabled, "disabled-group-denials.json"),
                                    (1, credentials, "credential-switch-races.json")):
        try:
            evidence[artifact] = section(s)
            ctx.write(artifact, evidence[artifact])
        except Exception as error:
            failures.append(f"fail {name}: {type(error).__name__}: {error}")
    if failures:
        ctx.write("section-failures.json", failures)
        raise CaseFailure("; ".join(failures))
    secrets(ctx, s)
    return {"card": "CORE-072", "evidence": sorted(evidence) + ["domain-source-review.json"],
            "fail_conditions": {"1": "credential-switch-races.json", "2": "qq-native-namespace.json",
                                "3": "image-part-effects.json", "4": "disabled-group-denials.json"}}
