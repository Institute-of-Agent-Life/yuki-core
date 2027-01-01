"""QQ official and OneBot routing on the real Rust owner: a Bot's key switches only after the new
connection proves it is that Bot, and the old connection's late events are refused while its
in-flight receipts still settle; official and OneBot IDs stay in their own namespaces; every image
leaves as its own message with its own receipt; and a group switched off refuses plugin commands
and new sends. The later sections turn each blocking finding of the first review into its own check."""

import http.client
import json
import os
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from itertools import count

from tests.harness import (CaseFailure, adopted_bot, closed_group, conversation_settings, drawing, group_names, group_recovery,
                           media_rounds, message_views, outcome, plugin_vision, reconnection, route_takeover,
                           separate_pictures, social_delivery, sticker_descriptions, sticker_platforms, sticker_recovery,
                           tool_settings, without_participation)
from tests.harness.snowluma import lifecycle
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder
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
    "third": "core072-third-synthetic-key",
    "fourth": "core072-fourth-synthetic-key",
    "other-file": "core072-other-file-synthetic-key",
    "shared": "core072-shared-synthetic-key",
    "k": "core072-k-synthetic-key",
    "l": "core072-l-synthetic-key",
    "fifth": "core072-fifth-synthetic-key",
}
# The relay's own application, which its inbound messages and native uploads name.
RELAY_MEDIA = {"application": "core072-relay", "tenant": "core072-tenant"}
# Both long forms and exact short aliases use native group authorization.
OFF, ON = "/ai admin group current disable", "/ai admin group current enable"
# What upstream says to the person who switched a group (services/group_recovery.py, services/commands/admin.py).
SWITCHED_ON = "已启用当前群并恢复可用路由；会话和记忆保持不变。"
SWITCH_REPEATED = "该启用请求已处理；如需再次恢复，请发送一条新的 /ai admin group current enable。"
SWITCH_DENIED = "操作未完成：“group disable”只限超级管理员。"
SWITCH_CONFLICT = "操作未完成：idempotency_conflict。这次请求已经执行过另一个内容，没有再执行。"
MEMBER = "00000000-0000-4000-8000-000000000721"
OFFICIAL_PERSON = "00000000-0000-4000-8000-000000000722"


def space(platform, namespace, group):
    return json.dumps([platform, namespace, group], separators=(",", ":"))


def switched_off(group):
    where = space("qq", NAMESPACE, group)
    return f"已停用群 {where}：启用 → 停用，已立即生效。撤回：/ai admin group {where} enable"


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
    return peer.idle(seconds)


def layout(frames):
    return [[segment["type"] for segment in frame["params"]["message"]] for frame in frames]


def kind(stderr):
    """The refusal kind in an operator's stderr; a running service's answer arrives as
    `operator: "<kind>"`."""
    error = json.loads(stderr)["error"]
    return json.loads(error.removeprefix("operator: ")) if error.startswith("operator: ") else error


def steps(*parts):
    """Run every part even when an earlier one fails, so a red run names each broken guard."""
    failures = []
    for part in parts:
        try:
            part()
        except Exception as error:
            failures.append(f"{part.__name__}: {type(error).__name__}: {error}")
    if failures:
        raise CaseFailure("; ".join(failures))


class Scene:
    def __init__(self, ctx):
        self.ctx = ctx
        self.o = Owner(ctx, "core072", 66)
        self.data = self.o.svc.data
        self.mid = 7000
        self.rpc = 100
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
            # The notification targets: a QQ group and the actor's private chat with Bot 100.
            self.notice_entry = o.op("entry", "group", space("qq", NAMESPACE, "705"))["entry"]
            self.private_entry = o.op("entry", "private", o.user["assignment"], o.bot["assignment"])["entry"]
            # Group 710 as an older version stored a group admitted by its bare OneBot value.
            self.bare_entry = o.op("entry", "group", "710")["entry"]
            # A gateway plugin's own Bot and room, where official QQ's plugin gateway stands.
            self.relay_bot = o.op("account", "open", "telegram", "relay", "bot-72", 1, "--start", 1)
            o.op("account", "open", "telegram", "relay", "room-72", 1, "--person", o.actor, "--start", 1)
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
        self.relay = ctx.working / "relay-plugin"
        self.relay.mkdir()
        argv = [str(ctx.root / "tests/peers/host/peer.py"), str(self.plugin), str(ctx.root / "sdk/python")]
        relay = [str(ctx.root / "tests/peers/host-media/peer.py"), str(self.relay), str(ctx.root / "sdk/python")]
        targets = {self.notice_entry: o.bot["assignment"], self.private_entry: o.bot["assignment"],
                   self.bare_entry: o.bot["assignment"]}
        self.base = (self.data / "yuki.toml").read_text(encoding="utf-8") + (
            "\n[media]\ngateway_transfer_directory=" + json.dumps(str(self.data / "media-transfer")) + "\n"
            + '\n[[plugins]]\nid="game"\nnamespace="game.fixture"\nprogram=' + json.dumps(sys.executable)
            + "\nargs=" + json.dumps(argv)
            + '\ngrants=["command.invoke","notification.publish","forget.owner"]\ncommands=["/game"]\n'
            + "[plugins.notifications]\nagent=false\n[plugins.notifications.targets]\n"
            + "".join(json.dumps(entry) + "=" + json.dumps(stage) + "\n" for entry, stage in targets.items())
            + '\n[[plugins]]\nid="relay"\nnamespace="relay"\nprogram=' + json.dumps(sys.executable)
            + "\nargs=" + json.dumps(relay)
            + '\ngrants=["media.open","gateway.inbound","gateway.media","gateway.send","forget.owner"]\n'
            + 'platform="telegram"\nbot_stage=' + json.dumps(self.relay_bot["assignment"]) + "\n"
            + "[plugins.gateway_media]\n" + "".join(k + "=" + json.dumps(v) + "\n" for k, v in RELAY_MEDIA.items()))
        self.env = {**os.environ, "CORE072_KEY": KEYS["env"], "CORE072_OTHER_KEY": KEYS["other"]}
        self.key = KEYS["env"]

    def configure(self, source, other="env", model=None):
        """The QQ section, with each Bot's key from the environment or from its key file, and Main
        only when a section drives a model."""
        first = 'token_env="CORE072_KEY"' if source == "env" else 'token_file="qq-keys/100.key"'
        second = 'token_env="CORE072_OTHER_KEY"' if other == "env" else 'token_file="qq-keys/101.key"'
        self.key = KEYS["env"] if source == "env" else (self.data / "qq-keys/100.key").read_text().strip()
        main = "" if model is None else (
            f"\n[main]\nendpoint={json.dumps(model.url)}\nmodel=\"fixture\"\nname=\"Yuki\"\nmax_output=256\n"
            "root_slots=8\nmax_input_units=4000000\nmerge_ms=1\n")
        groups = "".join(f'"{group}"="open"\n' for group in range(700, 715))
        (self.data / "yuki.toml").write_text(
            self.base + main + f'\n[qq]\nnamespace="{NAMESPACE}"\ndesignated_ingress="{BOT}"\n'
            f'[qq.groups]\n{groups}'
            f'[[qq.bots]]\nself_id="{BOT}"\nstage={json.dumps(self.o.bot["assignment"])}\n{first}\n'
            f'[[qq.bots]]\nself_id="{OTHER}"\nstage={json.dumps(self.other["assignment"])}\n{second}\n',
            encoding="utf-8")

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

    def packet(self, text, *, group="700", user="200", private=False, nickname="Alice", mid=None, at=None):
        """A OneBot message; mid repeats an earlier native message, at puts a Bot's @ first."""
        if mid is None:
            self.mid += 1
        mid = self.mid if mid is None else mid
        message = [{"type": "text", "data": {"text": text}}]
        if at is not None:
            message.insert(0, {"type": "at", "data": {"qq": at}})
        frame = {"post_type": "message", "self_id": int(BOT), "message_type": "private" if private else "group",
                 "user_id": int(user), "message_id": mid, "time": 1_700_000_000 + mid,
                 "sender": {"nickname": nickname, "card": nickname}, "message": message}
        if not private:
            frame["group_id"] = int(group)
        return frame

    def event(self, mid):
        return self.rows("SELECT id FROM events WHERE source_key=? AND bot_stage=?", str(mid),
                         self.o.bot["assignment"])

    def replied(self, peer):
        """The text of the next group reply, acknowledged."""
        frame = expect(peer, "send_group_msg")
        ack(peer, frame, {"message_id": 9000 + self.mid})
        return frame["params"]["message"]

    def route(self, group):
        return self.rows("SELECT stage,enabled FROM recovered_groups WHERE namespace=? AND native_group=?",
                         NAMESPACE, group)

    def invoked(self):
        log = self.plugin / "observed.jsonl"
        lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [x["params"]["arguments"]["text"] for x in lines
                if x.get("kind") == "method" and x.get("method") == "command.invoke"]

    def publish(self, key, target, text):
        """A notification the game plugin publishes through its own connection; returns the call ID."""
        self.rpc += 1
        params = {"event_key": key, "event_type": "subscription_update", "external_source": "core072-feed",
                  "target": target, "occurred_at": "2026-11-05T17:00:00+08:00", "summary": "update " + key,
                  "payload": {"item": key, "revision": 1}, "text": text}
        staged = self.plugin / f"rpc-{self.rpc}.new"
        staged.write_text(json.dumps({"jsonrpc": "2.0", "id": self.rpc, "method": "notification.publish",
                                      "params": params}), encoding="utf-8")
        staged.replace(self.plugin / f"rpc-{self.rpc}.json")
        return self.rpc

    def replies(self, ids):
        log = self.plugin / "observed.jsonl"
        lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        found = {x["frame"]["id"]: x["frame"] for x in lines if x.get("kind") == "reply" and x["frame"].get("id") in ids}
        return found if len(found) == len(ids) else None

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
        # Replay the whole logical batch, text and image then text, as a restart would.
        replay = s.deliver(execution, "text-image")
        replay_after = s.deliver(execution, "text-after")
        ctx.equal("a replay after the unknown image returns the original receipt", replay["parts"], receipt["parts"])
        ctx.equal("a replay of the text after the image returns its original receipt", replay_after["parts"],
                  after["parts"])
        ctx.check("a replay of the whole batch sends nothing again", quiet(peer))
        ctx.equal("the replayed batch keeps its three children and adds no send",
                  s.rows("SELECT count(*),count(DISTINCT child) FROM social_parts WHERE namespace=? "
                         "AND operation_id IN('text-image','text-after')", execution), [(3, 3)])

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
        ctx.equal("each line keeps its words, and the picture has none",
                  [f["params"]["message"][0]["data"].get("text") for f in lines], ["第一句", "第二句", None])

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

        # S1: a quote of a message from another conversation. One asked of a file and its caption goes with the caption,
        # as upstream has it (adapters/onebot/social.py:65); separate_pictures sends that.
        _, elsewhere, _ = s.trigger(peer, "a line of another group", group="703")
        s.intent(execution, "file-quote", {"text": "文件说明", "file": {"artifact_id": "doc-g"}, "reply_to": elsewhere})
        unquotable = s.refuse("a quote the first part cannot carry is refused", "social", "deliver", execution,
                              "file-quote", o.actor)
        ctx.equal("the refusal has its own kind", kind(unquotable), "reply_event_unavailable")
        ctx.check("the refused quote sends nothing", quiet(peer))
        stack.callback(separate_pictures.scenes(ctx, s, peer, pool, execution, event, trigger, ack, expect, quiet).close)
    upstream = separate_pictures.UPSTREAM
    ctx.witness(upstream + "test_f3_text_picture_text_leaves_picture_alone",
                "text, image, text leave as three messages", "the image message carries no caption")
    ctx.witness(upstream + "test_f11_text_lines_split_as_usual_before_picture",
                "text lines split as usual before the picture", "each line keeps its words, and the picture has none")
    return {"text_image_text": {"layout": layout(wire), "parts": [p["state"] for p in receipt["parts"]]
                                + [p["state"] for p in after["parts"]], "replay_sent": 0},
            "quote_and_mention": layout(quoted), "image_only": layout(alone), "lines_then_image": layout(lines),
            "own_name": named[0]["params"]["message"],
            "private_file": {"action": file["action"], "locator": private_receipt["parts"][0]["locator"]},
            "group_file": {"action": upload["action"], "file_id": "/core072-group-file"},
            "whole_batch_replay": {"children": 3, "sends_added": 0},
            "quote_from_elsewhere": kind(unquotable)}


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
                  SWITCH_DENIED)
        ctx.equal("the refused switch leaves the group open", route(), [])
        peer.send(s.packet("/ai off", user="200"))
        ctx.equal("the superuser's disable closes the group", replied(peer), switched_off("700"))
        ctx.equal("the group's one switch is off and pins no Bot", route(), [(None, 0)])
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
        ctx.witness("tests/unit/test_social_concurrency.py::"
                    "test_explicit_group_send_does_not_require_autonomous_participation[False]",
                    "a new send to the closed group is refused", "nothing reaches the closed group's wire")
        ctx.equal("the refused send never left its intent",
                  s.rows("SELECT state FROM operations WHERE namespace=? AND operation_id='after-off'", execution),
                  [("intent",)])
        peer.send(s.packet("/ai on", user="200"))
        probe = expect(peer, "get_group_member_info")
        ack(peer, probe, {"user_id": int(BOT), "group_id": 700})
        ctx.equal("enable opens the group through recovery", replied(peer), SWITCHED_ON)
        ctx.equal("the group's one switch is on again and still pins no Bot", route(), [(None, 1)])
        peer.send(s.packet("/game resume", user="201"))
        s.until(lambda: invoked() == ["/game start", "/game resume"])
    return {"denied_member_switch": SWITCH_DENIED, "closed_by_superuser": True,
            "closed_group": {"plugin_command_admitted": False, "plugin_invocations": 1, "new_send": "refused",
                             "wire_frames": 0},
            "reopened": {"reply": SWITCHED_ON, "plugin_invocations": 2},
            "short_aliases": {"off": "disabled", "on": "enabled"},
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


def switch(s, address, key, generation, name=None):
    """A connection with a staged key that proves it is Bot 100; returns once the Bot has switched. Given a
    name, a switch that never lands fails under that name rather than as the owner's wait."""
    peer = Peer(address, BOT, key)
    login = peer.receive()
    s.ctx.equal("a candidate is first asked who it is", login["action"], "get_login_info")
    ack(peer, login, {"user_id": int(BOT), "nickname": "Yuki"})
    try:
        s.until(lambda: s.status()["generation"] == generation)
    except AssertionError:
        if name is None:
            raise
        peer.close()
        s.ctx.check(name, False)
    if name is not None:
        s.ctx.check(name, True)
    return peer


def keyfile(s):
    """B3: a switch writes the key through a fresh private file of its own, leaves no copy of the key
    when the write fails, and refuses a key file reached through a symlink. r2 B11: a switch writes the
    key file the data directory names when it switches, not one in a directory replaced since start."""
    ctx, o = s.ctx, s.o
    keys = s.data / "qq-keys"
    s.configure("file")
    decoy = keys / ".100.key.switch"
    decoy.write_text("decoy\n", encoding="utf-8")
    decoy.chmod(0o644)
    (keys / "100.third").write_text(KEYS["third"] + "\n", encoding="utf-8")
    (keys / "100.fourth").write_text(KEYS["fourth"] + "\n", encoding="utf-8")
    os.symlink("100.fourth", keys / "100.link")
    evidence = {}

    def copies(key):
        """The files beside the key file holding this key, apart from the one it was staged from."""
        return sorted(p.name for p in keys.iterdir() if p.is_file() and not p.is_symlink()
                      and p.name not in ("100.third", "100.fourth") and key.encode() in p.read_bytes())

    with o.svc.running(environment=s.env), ExitStack() as stack:
        address = o.svc.address
        stack.callback(s.connect(s.key).close)

        def private_file():
            generation = s.status()["generation"]
            s.op("qq", "rotate", BOT, "qq-keys/100.third")
            stack.callback(switch(s, address, KEYS["third"], generation + 1,
                                  "a file at the old temporary name does not stop the switch").close)
            mode = stat.S_IMODE((keys / "100.key").stat().st_mode)
            evidence["mode"] = oct(mode)
            ctx.equal("a switched key file is readable by its owner alone", mode, 0o600)
            ctx.equal("a file already at the old temporary name is left as it was",
                      decoy.read_text(encoding="utf-8") if decoy.exists() else None, "decoy\n")
            ctx.equal("a switch leaves no copy of the key beside the key file", copies(KEYS["third"]), ["100.key"])

        def unwritable():
            before = s.status()
            s.op("qq", "rotate", BOT, "qq-keys/100.fourth")
            (keys / "100.key").rename(keys / "100.key.saved")
            (keys / "100.key").mkdir()
            (keys / "100.key/keep").write_text("x", encoding="utf-8")
            try:
                candidate = Peer(address, BOT, KEYS["fourth"])
                stack.callback(candidate.close)
                ack(candidate, candidate.receive(), {"user_id": int(BOT), "nickname": "Yuki"})
                failed = s.until(lambda: (st := s.status())["last_switch"] == "key_file_unwritable" and st)
                ctx.equal("an unwritable key file switches nothing", [failed["generation"], failed["staged"]],
                          [before["generation"], False])
                evidence["unwritable_copies"] = copies(KEYS["fourth"])
                ctx.equal("a failed write leaves no copy of the key", evidence["unwritable_copies"], [])
            finally:
                (keys / "100.key/keep").unlink()
                (keys / "100.key").rmdir()
                (keys / "100.key.saved").rename(keys / "100.key")

        def symlink():
            s.refuse("a key file reached through a symlink is refused", "qq", "rotate", BOT, "qq-keys/100.link")
            ctx.equal("the refused symlink stages nothing", s.status()["staged"], False)

        def parent_swap():
            # The operator replaces the key directory while the service runs; the candidate is read from
            # the new one, and the switch must land there too.
            generation = s.status()["generation"]
            current = (keys / "100.key").read_text(encoding="utf-8")
            replaced = s.data / "qq-keys-replaced"
            keys.rename(replaced)
            keys.mkdir()
            (keys / "100.key").write_text(current, encoding="utf-8")
            (keys / "100.key").chmod(0o600)
            (keys / "100.fifth").write_text(KEYS["fifth"] + "\n", encoding="utf-8")
            s.op("qq", "rotate", BOT, "qq-keys/100.fifth")
            stack.callback(switch(s, address, KEYS["fifth"], generation + 1,
                                  "a switch after the key directory was replaced lands").close)
            visible = (keys / "100.key").read_text(encoding="utf-8").strip()
            evidence["parent_swap"] = {"visible_key_switched": visible == KEYS["fifth"],
                                       "replaced_directory_unchanged":
                                           (replaced / "100.key").read_text(encoding="utf-8") == current}
            ctx.equal("a switch writes the key file the data directory names now", visible, KEYS["fifth"])
            ctx.equal("the replaced directory's key file is left as it was",
                      evidence["parent_swap"]["replaced_directory_unchanged"], True)

        steps(private_file, unwritable, symlink, parent_swap)
    return {"switched_key_mode": evidence.get("mode"), "decoy_left_alone": True,
            "copies_after_failed_write": evidence.get("unwritable_copies"), "symlink": "refused",
            "parent_swap": evidence.get("parent_swap")}


def rotations(s):
    """B4: a key staged or current for one Bot cannot be staged for another, and a rotate's timeout
    clears only its own candidate (K, L, K)."""
    ctx, o = s.ctx, s.o
    keys = s.data / "qq-keys"
    (keys / "101.key").write_text(KEYS["other-file"] + "\n", encoding="utf-8")
    for name in ("shared", "k", "l"):
        (keys / f"{name}.key").write_text(KEYS[name] + "\n", encoding="utf-8")
    s.configure("file", other="file")
    evidence = {}
    with o.svc.running(environment=s.env), ExitStack() as stack:
        address = o.svc.address
        stack.callback(s.connect(s.key).close)

        def across():
            s.op("qq", "rotate", OTHER, "qq-keys/shared.key")
            s.refuse("a key staged for one Bot cannot be staged for another", "qq", "rotate", BOT,
                     "qq-keys/shared.key")
            s.refuse("a key current for one Bot cannot be staged for another", "qq", "rotate", OTHER,
                     "qq-keys/100.key")
            ctx.equal("the refused stages leave Bot 100 without a candidate", s.status()["staged"], False)

        def own_rotate():
            generation = s.status()["generation"]
            s.op("qq", "rotate", BOT, "qq-keys/k.key")
            held = Peer(address, BOT, KEYS["k"])
            stack.callback(held.close)
            ctx.equal("the first K's connection is asked who it is", held.receive()["action"], "get_login_info")
            s.op("qq", "rotate", BOT, "qq-keys/l.key")
            s.op("qq", "rotate", BOT, "qq-keys/k.key")
            ctx.equal("the first K's connection is closed when its identity times out", held.receive(), None)
            after = s.status()
            evidence["after_first_timeout"] = {k: after[k] for k in ("generation", "staged", "last_switch")}
            ctx.equal("the first K's timeout leaves the third rotate staged", [after["generation"], after["staged"]],
                      [generation, True])
            stack.callback(switch(s, address, KEYS["k"], generation + 1).close)

        steps(across, own_rotate)
    return {"cross_bot_stage": "refused", "k_l_k": evidence.get("after_first_timeout")}


def bare(s):
    """B5: the same bare group value and topic from OneBot and an official Bot never share one entry."""
    ctx, o = s.ctx, s.o

    def frame(source, account, stage, text):
        return json.dumps({"source": source, "native_id": source, "account": account, "bot_stage": stage,
                           "space": "760", "topic": "core072-topic", "occurred": 1000, "observed": 1000,
                           "kind": "message", "segments": [{"type": "text", "text": text}]}, ensure_ascii=False)

    with o.svc.running():
        s.op("ingress", "record", frame("5101", o.user["account"], o.bot["assignment"], "OneBot bare"),
             name="a OneBot bare group still records")
        s.refuse("an official Bot's bare group is refused", "ingress", "record",
                 frame("5101", s.official_user["account"], s.official_bot["assignment"], "official bare"))
    entries = s.rows("SELECT d.space,count(*) FROM events e JOIN entries d ON d.id=e.entry_id "
                     "WHERE e.source_key='5101' AND d.topic='core072-topic' GROUP BY d.id")
    # r3: admission keeps a group under its one spelling, so the bare value is stored as its address.
    ctx.equal("the bare value and topic hold one OneBot event and no official one", entries,
              [(space("qq", NAMESPACE, "760"), 1)])
    return {"onebot_bare": "recorded under the group's one spelling", "official_bare": "refused",
            "shared_entries": 0}


def closed(s):
    """B6: a closed group's command is refused by the operator's accepted record too, and a command queued
    before the group closed is settled as refused instead of being sent."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    hold = s.plugin / "hold-command"
    evidence = {}
    with o.svc.running(environment=s.env), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))
        start = len(s.invoked())

        def queued():
            hold.touch()
            try:
                peer.send(s.packet("/game slow", group="703", user="201"))
                s.until(lambda: s.invoked()[start:] == ["/game slow"])
                second = s.packet("/game second", group="703", user="201")
                peer.send(second)
                event = s.until(lambda: s.event(second["message_id"]))[0][0]
                s.until(lambda: s.rows("SELECT state FROM host_command_events WHERE event=?", event) == [("queued",)])
                peer.send(s.packet(OFF, group="703", user="200"))
                ctx.equal("the superuser closes the group while a command waits", s.replied(peer),
                          switched_off("703"))
            finally:
                hold.unlink(missing_ok=True)
            settled = s.until(lambda: (r := s.rows("SELECT state FROM host_command_events WHERE event=?", event))
                              and r[0][0] != "queued" and r)
            evidence["queued_command"] = settled[0][0]
            ctx.equal("the command queued before the switch is settled as refused", settled, [("refused",)])
            ctx.equal("the plugin is never asked for the queued command", s.invoked()[start:], ["/game slow"])
            ctx.check("no reply reaches the closed group", quiet(peer))

        def reopened():
            """r3 B1: a command queued before a disable stays refused when the group opens again at once."""
            begin = len(s.invoked())
            hold.touch()
            try:
                peer.send(s.packet("/game hold", group="711", user="201"))
                s.until(lambda: s.invoked()[begin:] == ["/game hold"])
                waiting = s.packet("/game waiting", group="711", user="201")
                peer.send(waiting)
                event = s.until(lambda: s.event(waiting["message_id"]))[0][0]
                s.until(lambda: s.rows("SELECT state FROM host_command_events WHERE event=?", event) == [("queued",)])
                peer.send(s.packet(OFF, group="711", user="200"))
                ctx.equal("the superuser closes the group while a command waits behind another", s.replied(peer),
                          switched_off("711"))
                peer.send(s.packet(ON, group="711", user="200"))
                probe = expect(peer, "get_group_member_info")
                ack(peer, probe, {"user_id": int(BOT), "group_id": 711})
                ctx.equal("the superuser opens the group again at once", s.replied(peer), SWITCHED_ON)
            finally:
                hold.unlink(missing_ok=True)
            settled = s.until(lambda: (r := s.rows("SELECT state FROM host_command_events WHERE event=?", event))
                              and r[0][0] != "queued" and r)
            evidence["queued_across_reopen"] = settled[0][0]
            ctx.equal("a command queued before a disable stays refused after a quick enable", settled, [("refused",)])
            ctx.equal("the plugin is never asked for the command that crossed the disable", s.invoked()[begin:],
                      ["/game hold"])

        def record(source, where):
            return json.dumps({"source": source, "native_id": source, "account": s.member["account"],
                               "bot_stage": o.bot["assignment"], "space": where, "occurred": 2000,
                               "observed": 2000, "kind": "message",
                               "segments": [{"type": "text", "text": "/game recorded"}]})

        def recorded():
            s.refuse("an accepted record of a closed group's command is refused", "ingress", "record",
                     record("core072-closed-command", space("qq", NAMESPACE, "703")), "--accept")
            ctx.equal("the refused record routes no command",
                      s.rows("SELECT count(*) FROM events WHERE source_key='core072-closed-command'"), [(0,)])

        def other_spellings():
            """r2 B2: the bare OneBot value and a numeric ID name the same closed group."""
            for source, where, name in (
                    ("core072-closed-bare", "703",
                     "an accepted record naming the closed group by its bare OneBot value is refused"),
                    ("core072-closed-number", json.dumps(["qq", NAMESPACE, 703], separators=(",", ":")),
                     "an accepted record naming the closed group by a numeric ID is refused"),
                    ("core072-closed-zero", space("qq", NAMESPACE, "0703"),
                     "an accepted record naming the closed group with a leading zero is refused")):
                s.refuse(name, "ingress", "record", record(source, where), "--accept")
            ctx.equal("the refused bare and numeric records route no command",
                      s.rows("SELECT count(*) FROM events WHERE source_key IN"
                             "('core072-closed-bare','core072-closed-number','core072-closed-zero')"), [(0,)])
            evidence["other_spellings"] = "refused"

        steps(queued, reopened, recorded, other_spellings)
    return {"queued_before_close": evidence.get("queued_command"),
            "queued_across_disable_and_enable": evidence.get("queued_across_reopen"),
            "operator_accepted_record": "refused", "bare_and_numeric_records": evidence.get("other_spellings")}


def spellings(s):
    """r3 B2-B4: one key per QQ group, computed at admission. Every spelling of a group's number names that
    group: a record under another spelling of a closed group is refused and a send there is refused too;
    one native message under several spellings is one event in one entry; a group admitted by its bare
    value or a numeric ID is answered; a group an older version stored under its bare value is notified;
    and an entry stored under an older spelling is found by the one spelling, with no second entry."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    evidence = {}

    def frame(source, where, text, topic=None):
        # The actor's own messages: a send from their execution is theirs to make.
        return json.dumps({"source": source, "native_id": source, "account": o.user["account"],
                           "bot_stage": o.bot["assignment"], "space": where, "topic": topic, "reply_bot": BOT,
                           "occurred": 3000, "observed": 3000, "kind": "message",
                           "segments": [{"type": "text", "text": text}]}, ensure_ascii=False)

    def number(group):
        return json.dumps(["qq", NAMESPACE, group], separators=(",", ":"))

    with o.svc.running(environment=s.env), ExitStack() as stack, ThreadPoolExecutor(1) as pool:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))

        # Each send gets its own message ID: two sends to one group share an entry, and a
        # repeated ID there is the same message.
        message_ids = count(9700)

        def sent(execution, operation, text):
            """The group send a delivery puts on the wire, acknowledged, and its receipt; a refusal raises."""
            while not quiet(peer, 0.2):  # a frame an earlier, failed step left unanswered
                ack(peer, peer.receive())
            s.intent(execution, operation, {"text": text})
            pending = pool.submit(s.deliver, execution, operation)
            while not pending.done() and quiet(peer, 0.1):
                pass
            if quiet(peer, 0):
                pending.result(timeout=15)
                raise CaseFailure(operation + " put nothing on the wire")
            frame = expect(peer, "send_group_msg")
            ack(peer, frame, {"message_id": next(message_ids)})
            return frame, pending.result(timeout=15)

        def one_event():
            """B3: the same native message from the same Bot and topic, its group spelled three ways."""
            events = [s.op("ingress", "record", frame("core072-spelled", where, "同一条", topic="core072-spelled"),
                           name="record one native message with its group spelled " + where)["event"]
                      for where in (space("qq", NAMESPACE, "707"), number(707), "707")]
            evidence["one_message_three_spellings"] = len(set(events))
            ctx.equal("one native message under three spellings of its group is one event", len(set(events)), 1)
            ctx.equal("that event is in one entry, stored under the group's one spelling",
                      s.rows("SELECT d.space,count(*) FROM events e JOIN entries d ON d.id=e.entry_id "
                             "WHERE e.source_key='core072-spelled' GROUP BY d.id"), [(space("qq", NAMESPACE, "707"), 1)])

        older = {}

        def older_entry():
            """Rows written before: group 708 has an entry an older version stored as "0708"."""
            older["entry"] = s.op("entry", "group", space("qq", NAMESPACE, "0708"),
                                  name="an entry stored under an older spelling of group 708")["entry"]
            older["event"] = s.op("ingress", "record", frame("core072-older-708", space("qq", NAMESPACE, "0708"),
                                                             "旧写法"), "--accept",
                                  name="record a message under the older spelling of group 708")["event"]
            packet = s.packet("群 708 的新消息", group="708")
            peer.send(packet)
            arrived = s.until(lambda: s.event(packet["message_id"]))[0][0]
            ctx.equal("the gateway's message to group 708 is found in the entry stored under its older spelling",
                      s.rows("SELECT entry_id FROM events WHERE id IN(?,?) ORDER BY id", older["event"], arrived),
                      [(older["entry"],), (older["entry"],)])
            ctx.equal("group 708 keeps one entry",
                      s.rows("SELECT count(*) FROM entries WHERE scope='group' AND instr(space,'708')>0"), [(1,)])

        def closed_older():
            """B2: group 708 closed, its older spelling "0708" is closed with it."""
            execution = s.op("ingress", "claim", older["event"],
                             name="claim the message under the older spelling")["execution"]
            wire, receipt = sent(execution, "to-708", "回 708")
            ctx.equal("a send to the older spelling goes to group 708", wire["params"]["group_id"], 708)
            ctx.equal("that send is confirmed", [p["state"] for p in receipt["parts"]], ["confirmed"])
            peer.send(s.packet(OFF, group="708", user="200"))
            ctx.equal("the superuser closes group 708", s.replied(peer), switched_off("708"))
            s.intent(execution, "after-708-off", {"text": "关群后"})
            s.refuse("a send to the closed group under its older spelling is refused", "social", "deliver", execution,
                     "after-708-off", o.actor)
            ctx.check("nothing reaches the closed group 708", quiet(peer))
            s.refuse("an accepted record naming closed group 708 as 0708 is refused", "ingress", "record",
                     frame("core072-closed-0708", space("qq", NAMESPACE, "0708"), "/game 0708"), "--accept")
            ctx.equal("the refused record leaves no event",
                      s.rows("SELECT count(*) FROM events WHERE source_key='core072-closed-0708'"), [(0,)])
            evidence["older_spelling"] = {"sent_to": 708, "after_close": "refused"}

        def answered():
            """B4: a group admitted by its bare value and by a numeric ID is one group, answered there."""
            bare = s.op("ingress", "record", frame("core072-bare-709", "709", "裸写法"), "--accept",
                        name="record a message in group 709 by its bare value")["event"]
            numeric = s.op("ingress", "record", frame("core072-number-709", number(709), "数字写法"), "--accept",
                           name="record a message in group 709 by a numeric ID")["event"]
            replies = []
            for event, name in ((bare, "bare"), (numeric, "numeric")):
                execution = s.op("ingress", "claim", event, name="claim the message by its " + name + " group")["execution"]
                wire, receipt = sent(execution, "answer-" + name, "回答")
                replies.append((wire["params"]["group_id"], [p["state"] for p in receipt["parts"]]))
            evidence["answered"] = replies
            ctx.equal("a group admitted by its bare value or a numeric ID is answered there", replies,
                      [(709, ["confirmed"]), (709, ["confirmed"])])
            ctx.equal("the bare value and the numeric ID are one group, stored under its one spelling",
                      s.rows("SELECT DISTINCT d.space FROM events e JOIN entries d ON d.id=e.entry_id WHERE e.id IN(?,?)",
                             bare, numeric), [(space("qq", NAMESPACE, "709"),)])

        def notified():
            """B4: a notification to group 710, whose entry an older version stored under its bare value."""
            target = {"target_type": "group", "target_id": space("qq", NAMESPACE, "710"),
                      "conversation_id": s.bare_entry}
            rpc = s.publish("bare-group", target, "旧群通知")
            answer = s.until(lambda: s.replies([rpc]))[rpc]
            if "result" not in answer:
                raise CaseFailure("the notification to the bare group was refused: " + json.dumps(answer.get("error")))
            notification = answer["result"]["notification_id"]
            wire = expect(peer, "send_group_msg")
            ack(peer, wire, {"message_id": 9790})
            s.until(lambda: s.rows("SELECT state FROM notification_deliveries WHERE publication=?", notification)
                    == [("confirmed",)])
            evidence["notified"] = wire["params"]["group_id"]
            ctx.equal("a notification to a group stored under its bare value reaches that group",
                      wire["params"]["group_id"], 710)

        steps(one_event, older_entry, closed_older, answered, notified)
    return evidence


def older_rows(s):
    """Rows written before the one spelling: an entry and an event stored under the numeric spelling of
    group 712 are found again by the one spelling, with no second entry and no second event."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    source = json.dumps({"source": "core072-older-event", "native_id": "core072-older-event",
                         "account": o.user["account"], "bot_stage": o.bot["assignment"],
                         "space": space("qq", NAMESPACE, "712"), "topic": "core072-older", "reply_bot": BOT,
                         "occurred": 3100, "observed": 3100, "kind": "message",
                         "segments": [{"type": "text", "text": "旧事件"}]}, ensure_ascii=False)
    with o.svc.running(environment=s.env):
        event = s.op("ingress", "record", source, name="record the message an older version will have stored")["event"]
    entry = s.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
    older = json.dumps(["qq", NAMESPACE, 712], separators=(",", ":"))
    # What an older version stored for this message: the numeric spelling in its entry, its source
    # scope and its envelope.
    with closing(sqlite3.connect(s.data / "core.sqlite")) as db:
        db.execute("UPDATE entries SET space=? WHERE id=?", (older, entry))
        db.execute("UPDATE events SET source_scope=?,envelope=json_set(envelope,'$.space',?) WHERE id=?",
                   (json.dumps(["group", older, "core072-older", o.bot["assignment"]], separators=(",", ":")),
                    older, event))
        db.commit()
    with o.svc.running(environment=s.env):
        again = s.op("ingress", "record", source, name="deliver the older message again under the one spelling")
        later = json.loads(source)
        later.update(source="core072-later-event", native_id="core072-later-event")
        fresh = s.op("ingress", "record", json.dumps(later, ensure_ascii=False),
                     name="record a new message in the group stored under the numeric spelling")
    ctx.equal("the older message delivered again is the same event", again["event"], event)
    ctx.equal("a new message joins the entry stored under the numeric spelling",
              s.rows("SELECT entry_id FROM events WHERE id=?", fresh["event"]), [(entry,)])
    ctx.equal("group 712's topic keeps one entry and two events",
              s.rows("SELECT count(DISTINCT e.entry_id),count(*) FROM events e JOIN entries d ON d.id=e.entry_id "
                     "WHERE d.topic='core072-older'"), [(1, 2)])
    return {"same_event": again["event"] == event, "entry": "found under the older spelling"}


def two_bots(s):
    """B7: a full disable and enable of a configured group keeps its route: @B is answered by B before
    and after."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    answers = []
    with o.svc.running(environment=s.env), ExitStack() as stack, ThreadPoolExecutor(1) as pool:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        other = Peer(o.svc.address, OTHER, KEYS["other"])
        stack.callback(other.close)
        s.until(lambda: s.status(OTHER)["online"])

        def answer(text):
            frame = s.packet(text, group="704", at=OTHER)
            peer.send(frame)
            event = s.until(lambda: s.event(frame["message_id"]))[0][0]
            execution = s.op("ingress", "claim", event, name="claim the @B message")["execution"]
            operation = "at-other-" + str(frame["message_id"])
            s.intent(execution, operation, {"text": "B 在"})
            pending = pool.submit(s.deliver, execution, operation)
            sent = expect(other, "send_group_msg")
            ack(other, sent, {"message_id": 9400 + len(answers)})
            receipt = pending.result(timeout=15)
            inspected = s.op("social", "inspect", execution, operation, o.actor, name="inspect the @B answer")
            answers.append((inspected["stage"] == s.other["assignment"], [p["state"] for p in receipt["parts"]]))
            return answers[-1]

        def attempt(text):
            try:
                return answer(text)
            except Exception:  # B never answered: the switch moved the group's route
                return None

        ctx.equal("@B is answered by B before the switch", attempt("before the switch"), (True, ["confirmed"]))
        peer.send(s.packet(OFF, group="704", user="200"))
        ctx.equal("the superuser closes the two-Bot group", s.replied(peer), switched_off("704"))
        peer.send(s.packet(ON, group="704", user="200"))
        probe = expect(peer, "get_group_member_info")
        ack(peer, probe, {"user_id": int(BOT), "group_id": 704})
        ctx.equal("the superuser opens it again", s.replied(peer), SWITCHED_ON)
        ctx.equal("@B is answered by B after the switch", attempt("after the switch"), (True, ["confirmed"]))
        ctx.equal("the switch pins no Bot to the configured group", s.route("704"), [(None, 1)])
    return {"answered_by_b": [a[0] for a in answers], "route_after": "unpinned"}


def notices(s):
    """B8: notifications already published to a group that closes settle as refusals, so more than 32 of
    them never hold back a notification to an open target."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    group = {"target_type": "group", "target_id": space("qq", NAMESPACE, "705"), "conversation_id": s.notice_entry}
    private = {"target_type": "private", "target_id": o.actor, "conversation_id": s.private_entry}
    with o.svc.running(environment=s.env), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))
        # One at a time: a plugin has at most 32 calls in flight.
        published = []
        for n in range(41):
            rpc = s.publish(f"closing-{n}", group, f"通知 {n}")
            published.append(s.until(lambda: s.replies([rpc]))[rpc])
        ctx.check("every notification to the open group is published", all("result" in f for f in published))
        # The first notification on the wire stays unanswered while the group closes.
        peer.send(s.packet(OFF, group="705", user="200"))
        held = []
        while True:
            frame = peer.receive()
            if frame["action"] == "send_group_msg" and frame["params"]["message"] == switched_off("705"):
                ack(peer, frame, {"message_id": 9500})
                break
            held.append(frame)
        for n, frame in enumerate(held):
            ack(peer, frame, {"message_id": 9501 + n})
        normal = s.publish("open-private", private, "私聊通知")
        notification = s.until(lambda: s.replies([normal]))[normal]["result"]["notification_id"]
        try:
            sent = expect(peer, "send_private_msg")
        except OSError:  # nothing reached the wire before the peer's timeout
            sent = None
        ctx.check("a notification to an open target is not held back by the closed group's", sent is not None)
        ack(peer, sent, {"message_id": 9550})
        s.until(lambda: s.rows("SELECT state FROM notification_deliveries WHERE publication=?", notification)
                == [("confirmed",)])
        states = s.rows("SELECT d.state,c.error_category,count(*) FROM notification_deliveries d "
                        "JOIN notification_outbox_control c USING(publication,ordinal) "
                        "JOIN notification_publications p ON p.id=d.publication WHERE p.entry=? "
                        "GROUP BY d.state,c.error_category ORDER BY d.state", s.notice_entry)
        refused = sum(n for state, category, n in states if (state, category) == ("failed", "group_closed"))
        ctx.check("more than 32 notifications to the closed group settle as refusals", refused > 32)
        ctx.equal("no notification to the closed group stays pending",
                  [n for state, _, n in states if state == "pending"], [])
    return {"published_to_group": len(published), "on_the_wire_before_close": len(held),
            "refused_after_close": refused, "open_target": "confirmed"}


def control_replay(s):
    """B9: a group control's replay compares its action: the same action answers as before, a different
    action under the same native message is a conflict."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    with o.svc.running(environment=s.env), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        peer.send(s.packet(OFF, group="706", user="200"))
        ctx.equal("the superuser closes the group", s.replied(peer), switched_off("706"))
        on = s.packet(ON, group="706", user="200")
        peer.send(on)
        probe = expect(peer, "get_group_member_info")
        ack(peer, probe, {"user_id": int(BOT), "group_id": 706})
        ctx.equal("the superuser opens it again", s.replied(peer), SWITCHED_ON)
        peer.send(s.packet(ON, group="706", user="200", mid=on["message_id"]))
        ctx.equal("the same enable under its native message answers as before", s.replied(peer),
                  SWITCH_REPEATED)
        peer.send(s.packet(OFF, group="706", user="200", mid=on["message_id"]))
        ctx.equal("a disable under the enable's native message is a conflict", s.replied(peer),
                  SWITCH_CONFLICT)
        ctx.equal("the conflicting replay leaves the group open", s.route("706"), [(None, 1)])
        # Another platform's gateway is no part of what the switch depends on, there or gone.
        def relay():
            return s.rows("SELECT online FROM host_installations WHERE plugin='relay' AND enabled")

        def receipts():
            return s.rows("SELECT count(*) FROM group_recovery_receipts WHERE native_group='706'")[0][0]

        for gone in (False, True):
            s.until(lambda: relay() == [(1,)])
            peer.send(s.packet(OFF, group="706", user="200"))
            ctx.equal("the superuser closes the group beside another platform", s.replied(peer), switched_off("706"))
            before, on = receipts(), s.packet(ON, group="706", user="200")
            peer.send(on)
            probe = expect(peer, "get_group_member_info")
            if gone:
                s.op("host", "enable", "relay", "false")
                s.until(lambda: not relay())
            ack(peer, probe, {"user_id": int(BOT), "group_id": 706})
            name = "a group opens by its own platform's connection alone: another platform's is " + ("gone" if gone else "there")
            ctx.equal(name, (s.replied(peer), s.route("706"), receipts() - before, s.event(on["message_id"])),
                      (SWITCHED_ON, [(None, 1)], 1, []))
            ctx.witness("tests/unit/test_group_route_recovery.py::"
                        "test_group_recovery_depends_only_on_its_actual_platform_connection[%s]" % gone, name)
        s.op("host", "enable", "relay", "true")
    return {"same_action": SWITCH_REPEATED, "other_action": SWITCH_CONFLICT}


def restarted_notice(s):
    """r2 B3: the platform confirmed a notification to a group, the group then closed, and the process
    stopped before the delivery recorded the receipt. After the restart the delivery settles from that
    receipt, and a later notification still goes out."""
    ctx, o = s.ctx, s.o
    s.configure("env")
    group = {"target_type": "group", "target_id": space("qq", NAMESPACE, "705"), "conversation_id": s.notice_entry}
    private = {"target_type": "private", "target_id": o.actor, "conversation_id": s.private_entry}
    evidence = {}

    def delivery(notification):
        return s.rows("SELECT state FROM notification_deliveries WHERE publication=?", notification)

    with o.svc.running(environment=s.env), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))
        peer.send(s.packet(ON, group="705", user="200"))
        probe = expect(peer, "get_group_member_info")
        ack(peer, probe, {"user_id": int(BOT), "group_id": 705})
        ctx.equal("the superuser opens the notice group again", s.replied(peer), SWITCHED_ON)
        rpc = s.publish("acked-before-restart", group, "重启前已确认")
        notification = s.until(lambda: s.replies([rpc]))[rpc]["result"]["notification_id"]
        sent = expect(peer, "send_group_msg")
        ack(peer, sent, {"message_id": 9600})
        s.until(lambda: delivery(notification) == [("confirmed",)])
        peer.send(s.packet(OFF, group="705", user="200"))
        ctx.equal("the superuser closes the notice group before the restart", s.replied(peer),
                  switched_off("705"))
    # The platform's receipt is committed and the delivery's own row is not, as if the process had
    # stopped between the two writes.
    with closing(sqlite3.connect(s.data / "core.sqlite")) as db:
        db.execute("UPDATE notification_deliveries SET state='pending' WHERE publication=?", (notification,))
        db.execute("UPDATE notification_outbox_control SET attempts=attempts-1 WHERE publication=?", (notification,))
        db.execute("UPDATE executions SET state='running' WHERE id="
                   "(SELECT delivery_execution FROM notification_publications WHERE id=?)", (notification,))
        db.commit()
    with o.svc.running(environment=s.env), ExitStack() as stack:
        peer = s.connect(s.key)
        stack.callback(peer.close)
        s.until(lambda: s.rows("SELECT plugin FROM host_installations WHERE plugin='game' AND online"))
        deadline = time.monotonic() + 8
        while delivery(notification) == [("pending",)] and time.monotonic() < deadline:
            time.sleep(0.1)
        evidence["acked_before_restart"] = delivery(notification)[0][0]
        ctx.equal("a notification the platform confirmed before the restart settles from its receipt",
                  evidence["acked_before_restart"], "confirmed")
        ctx.check("the confirmed notification is not sent again", quiet(peer))
        later = s.publish("after-restart", private, "重启后的通知")
        later_id = s.until(lambda: s.replies([later]))[later]["result"]["notification_id"]
        sent = expect(peer, "send_private_msg")
        ack(peer, sent, {"message_id": 9601})
        s.until(lambda: delivery(later_id) == [("confirmed",)])
        evidence["later_notification"] = "confirmed"
    return evidence


def model(s):
    """B10 on a gateway plugin, and B11: a model's text and picture reach the gateway as two plans and
    two effects; a PNG sent as a file with a caption reads back as a file and its caption. Round 2: the
    picture effect carries no text (B7), an upload between text and picture is found by its own child
    (B6), a mixed plan frozen before the upgrade resumes as it was planned (B8), and a file reads back
    with a caption of two lines (B9)."""
    ctx, o = s.ctx, s.o
    evidence = {}
    (s.relay / "ready.json").unlink(missing_ok=True)
    try:
        with Recorder() as http:
            s.configure("env", model=http)
            with o.svc.running(environment=s.env), ExitStack() as stack:
                peer = s.connect(s.key)
                stack.callback(peer.close)
                s.until((s.relay / "ready.json").exists)

                def as_file():
                    message = s.packet("send me the picture as a file", private=True)
                    peer.send(message)
                    _, q = o.wire(http)
                    event = s.event(message["message_id"])[0][0]
                    execution = s.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
                    s.op("social", "bind-media", execution, o.actor, "pic-f", "image", "a.png", "fixtures/a.png",
                         name="bind the picture sent as a file")
                    reply(q, calls=[call("as-file", "send", {"text": "图片说明", "file": {"artifact_id": "pic-f"},
                                                             "as_file": True})])
                    file = expect(peer, "send_private_msg")
                    ack(peer, file, {"message_id": 8301})
                    caption = expect(peer, "send_private_msg")
                    ack(peer, caption, {"message_id": 8302})
                    wire, q = o.wire(http)
                    result = json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == "as-file"))
                    reply(q, "done")
                    o.finished(event)
                    ctx.equal("the file goes first as one file segment, then its caption",
                              [layout([file]), layout([caption])], [[["file"]], [["text"]]])
                    evidence["as_file"] = {"artifact_id": result.get("artifact_id"), "words": "图片说明" in json.dumps(
                        result, ensure_ascii=False), "parts": [(p["kind"], p["status"]) for p in result.get("parts") or []]}
                    ctx.equal("a PNG sent as a file reads back as a file and its caption", evidence["as_file"],
                              {"artifact_id": "pic-f", "words": False,
                               "parts": [("file", "succeeded"), ("text", "succeeded")]})

                def as_file_lines():
                    message = s.packet("send me the picture as a file with two lines", private=True)
                    peer.send(message)
                    _, q = o.wire(http)
                    event = s.event(message["message_id"])[0][0]
                    execution = s.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
                    s.op("social", "bind-media", execution, o.actor, "pic-l", "image", "c.png", "fixtures/c.png",
                         name="bind the picture sent as a file with two caption lines")
                    reply(q, calls=[call("as-file-lines", "send", {"text": "图片说明\n第二行",
                                                                   "file": {"artifact_id": "pic-l"}, "as_file": True})])
                    frames = []
                    for n in range(3):
                        frames.append(expect(peer, "send_private_msg"))
                        ack(peer, frames[-1], {"message_id": 8310 + n})
                    wire, q = o.wire(http)
                    result = json.loads(next(m["content"] for m in wire["messages"]
                                             if m.get("tool_call_id") == "as-file-lines"))
                    reply(q, "done")
                    o.finished(event)
                    ctx.equal("a file and two caption lines leave as three messages", layout(frames),
                              [["file"], ["text"], ["text"]])
                    evidence["as_file_lines"] = {"artifact_id": result.get("artifact_id"),
                                                 "parts": [(p["kind"], p["status"]) for p in result.get("parts") or []]}
                    ctx.equal("a file with a two-line caption reads back as a file and both lines",
                              evidence["as_file_lines"], {"artifact_id": "pic-l", "parts": [
                                  ("file", "succeeded"), ("text", "succeeded"), ("text", "succeeded")]})

                def as_file_alone():
                    """r3 B8: a file with no caption line reads back as a file with its own receipt."""
                    message = s.packet("send me the picture as a file alone", private=True)
                    peer.send(message)
                    _, q = o.wire(http)
                    event = s.event(message["message_id"])[0][0]
                    execution = s.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
                    s.op("social", "bind-media", execution, o.actor, "pic-z", "image", "d.png", "fixtures/d.png",
                         name="bind the picture sent as a file with no caption")
                    reply(q, calls=[call("as-file-alone", "send", {"file": {"artifact_id": "pic-z"}, "as_file": True})])
                    file = expect(peer, "send_private_msg")
                    ack(peer, file, {"message_id": 8320})
                    wire, q = o.wire(http)
                    result = json.loads(next(m["content"] for m in wire["messages"]
                                             if m.get("tool_call_id") == "as-file-alone"))
                    reply(q, "done")
                    o.finished(event)
                    ctx.equal("a file with no caption leaves as one file message", layout([file]), [["file"]])
                    evidence["as_file_alone"] = {**result, "event_id": s.rows(
                        "SELECT d.event FROM personal_deliveries d JOIN social_outbound a ON a.id=d.outbound"
                        " WHERE a.namespace=?", execution) == [(result.get("event_id"),)]}
                    evidence["as_file_alone"].pop("operation_id", None)
                    ctx.equal("a file with no caption reads back as a file with its own receipt",
                              evidence["as_file_alone"], {"status": "succeeded", "artifact_id": "pic-z", "event_id": True})

                def named_text():
                    """What the model is told of a text that mentions somebody: the words as sent, and whom they name."""
                    message = s.packet("say my name", private=True)
                    peer.send(message)
                    _, q = o.wire(http)
                    event = s.event(message["message_id"])[0][0]
                    reply(q, calls=[call("named-text", "send", {"text": "@ Alice 收到 @{account:%s}" % MEMBER})])
                    sent = expect(peer, "send_private_msg")
                    ack(peer, sent, {"message_id": 8330})
                    wire, q = o.wire(http)
                    data = json.loads(next(m["content"] for m in wire["messages"]
                                           if m.get("tool_call_id") == "named-text"))
                    reply(q, "done")
                    o.finished(event)
                    account = o.user["account"]
                    ctx.equal("the model reads whom its text mentioned, and which account it named is none here",
                              (sent["params"]["message"][0], "delivered_text" in data, data.get("mentioned_accounts"),
                               data.get("unresolved_mentions")),
                              ({"type": "at", "data": {"qq": "200"}}, False,
                               [{"account_id": account, "display_name": "Alice", "reference": "@{account:%s}" % account}],
                               [{"text": "@{account:%s}" % MEMBER, "error": "account_unavailable"}]))

                def inbound(source, occurred):
                    """A message from the relay's own room, accepted under the relay's own application."""
                    (s.relay / "probed.json").unlink(missing_ok=True)
                    command = s.relay / "probe.tmp"
                    command.write_text(json.dumps({"method": "gateway.inbound", "params": {
                        "source": source, "native_id": source, "sender": "room-72", "occurred": occurred,
                        "kind": "message", "segments": [{"type": "text", "text": "send me a picture"}],
                        "accept": True, "media_identity": RELAY_MEDIA}}), encoding="utf-8")
                    command.rename(s.relay / "probe.json")
                    s.until((s.relay / "probed.json").exists)
                    accepted = json.loads((s.relay / "probed.json").read_bytes())
                    ctx.equal("the gateway's own room is accepted under its application", accepted["denied"], False)
                    event = accepted["result"]["event"]
                    _, q = o.wire(http)
                    return event, s.rows("SELECT id FROM executions WHERE source=?", event)[0][0], q

                def answered(key):
                    wire, q = o.wire(http)
                    return json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == key)), q

                def children(execution, operation):
                    """The send's gateway children in order: ordinal, method, state and arguments."""
                    return [(int(op.rsplit(":", 1)[1]), method, state, json.loads(args)) for op, method, state, args
                            in s.rows("SELECT operation,method,state,args FROM host_calls WHERE execution=? AND "
                                      "operation LIKE ? ORDER BY rowid", execution, operation + ":gateway:%")]

                def image_text():
                    (s.relay / "tamper-image-text").touch()
                    try:
                        event, execution, q = inbound("relay-image-text", 12)
                        s.op("social", "bind-media", execution, o.actor, "pic-t", "image", "c.png", "fixtures/c.png",
                             name="bind the picture whose plan adds text")
                        reply(q, calls=[call("image-text", "send", {"text": "前面", "file": {"artifact_id": "pic-t"}})])
                        result, q = answered("image-text")
                        reply(q, "done")
                        o.finished(event)
                    finally:
                        (s.relay / "tamper-image-text").unlink()
                    operation = outcome.effect(o, execution, "image-text")
                    error = s.rows("SELECT json_extract(result,'$.error') FROM operations WHERE namespace=? AND "
                                   "operation_id=?", execution, operation)[0][0]
                    evidence["image_text"] = {"state": outcome.state(result), "error": error,
                                              "picture_effects": sum("media" in c[3] for c in children(execution, operation)
                                                                     if c[1] == "gateway.dispatch_part")}
                    ctx.equal("a picture plan that adds text is refused before the picture leaves", evidence["image_text"],
                              {"state": "failed", "error": "gateway_plan_text_mismatch", "picture_effects": 0})

                def uploaded():
                    (s.relay / "prepare-image").touch()
                    try:
                        event, execution, q = inbound("relay-upload", 13)
                        s.op("social", "bind-media", execution, o.actor, "pic-u", "image", "d.png", "fixtures/d.png",
                             name="bind the picture the gateway uploads first")
                        reply(q, calls=[call("upload-image", "send", {"text": "前面", "file": {"artifact_id": "pic-u"}})])
                        result, q = answered("upload-image")
                        reply(q, "done")
                        o.finished(event)
                    finally:
                        (s.relay / "prepare-image").unlink()
                    operation = outcome.effect(o, execution, "upload-image")
                    found = children(execution, operation)
                    evidence["upload"] = {"children": [c[:3] for c in found], "state": outcome.state(result),
                                          "prepared_by": (found[-1][3].get("prepared") or {}).get("operation", "")
                                          .removeprefix(operation)}
                    ctx.equal("text, upload, then picture: each child keeps its own ordinal", evidence["upload"]["children"],
                              [(0, "gateway.plan_send", "confirmed"), (1, "gateway.dispatch_part", "confirmed"),
                               (2, "gateway.plan_send", "confirmed"), (3, "gateway.prepare_part", "confirmed"),
                               (4, "gateway.dispatch_part", "confirmed")])
                    ctx.equal("the picture is sent with its own upload's receipt", evidence["upload"]["prepared_by"],
                              ":gateway:3")
                    ctx.equal("text, upload and picture are all confirmed", evidence["upload"]["state"], "confirmed")

                def legacy_plan():
                    event, execution, q = inbound("relay-legacy", 14)
                    s.op("social", "bind-media", execution, o.actor, "pic-m", "image", "a.png", "fixtures/a.png",
                         name="bind the picture of a plan frozen before the upgrade")
                    (s.relay / "route-plan-waiting.json").unlink(missing_ok=True)
                    (s.relay / "pause-route-plan").touch()
                    try:
                        # The second send waits behind the first, whose plan is paused, and is still an intent.
                        reply(q, calls=[call("before-legacy", "send", {"text": "先发"}),
                                        call("legacy", "send", {"text": "前面", "file": {"artifact_id": "pic-m"}})])
                        s.until((s.relay / "route-plan-waiting.json").is_file)
                        route = json.loads(s.rows("SELECT args FROM host_calls WHERE execution=? AND "
                                                  "method='gateway.plan_send'", execution)[0][0])["route"]
                        operation = outcome.effect(o, execution, "legacy")
                        media = {"artifact_id": "pic-m",
                                 "version": s.rows("SELECT digest FROM media_versions WHERE id='pic-m'")[0][0]}
                        # What main froze for this send before the upgrade: one confirmed plan for the text and the
                        # picture together, while the send itself is not yet settled.
                        frozen = {"route": route, "media": media, "message": {
                            "text": "前面", "artifact_id": "pic-m", "attachment_kind": "image", "name": "a.png"}}
                        planned = {"parts": [{"text": "selected result", "media": media}]}

                        def canonical(value):
                            return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

                        revision, generation = s.rows("SELECT revision,generation FROM host_installations "
                                                      "WHERE plugin='relay'")[0]
                        with closing(sqlite3.connect(s.data / "core.sqlite")) as db:
                            db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,"
                                       "state,result) VALUES(?,?,'external','gateway.plan_send',?,?,0,'confirmed',?)",
                                       (execution, operation + ":gateway:0", canonical(frozen), operation,
                                        canonical(planned)))
                            db.execute("INSERT INTO host_calls VALUES(?,'relay',?,?,?,?,'gateway.plan_send',?,'confirmed',?)",
                                       (str(uuid.uuid4()), revision, generation, execution, operation + ":gateway:0",
                                        canonical(frozen), canonical(planned)))
                            db.commit()
                    finally:
                        (s.relay / "pause-route-plan").unlink()
                    result, q = answered("legacy")
                    reply(q, "done")
                    o.finished(event)
                    evidence["legacy_plan"] = {"state": outcome.state(result),
                                               "children": [c[:2] for c in children(execution, operation)]}
                    ctx.equal("a mixed plan frozen before the upgrade resumes without a conflict and settles",
                              evidence["legacy_plan"]["state"], "confirmed")
                    ctx.equal("the frozen plan keeps its ID and sends its text and picture as it planned",
                              evidence["legacy_plan"]["children"], [(0, "gateway.plan_send"), (1, "gateway.dispatch_part")])

                def legacy_picture():
                    """r3 B7: main froze a picture-only send whose plan put text beside the picture, and that
                    child is confirmed while the send is not settled. Resumed, it settles from that receipt."""
                    event, execution, q = inbound("relay-legacy-picture", 15)
                    s.op("social", "bind-media", execution, o.actor, "pic-o", "image", "b.png", "fixtures/b.png",
                         name="bind the picture of a picture-only plan frozen before the upgrade")
                    (s.relay / "route-plan-waiting.json").unlink(missing_ok=True)
                    (s.relay / "pause-route-plan").touch()
                    try:
                        reply(q, calls=[call("before-picture", "send", {"text": "先发"}),
                                        call("legacy-picture", "send", {"file": {"artifact_id": "pic-o"}})])
                        s.until((s.relay / "route-plan-waiting.json").is_file)
                        route = json.loads(s.rows("SELECT args FROM host_calls WHERE execution=? AND "
                                                  "method='gateway.plan_send'", execution)[0][0])["route"]
                        operation = outcome.effect(o, execution, "legacy-picture")
                        media = {"artifact_id": "pic-o",
                                 "version": s.rows("SELECT digest FROM media_versions WHERE id='pic-o'")[0][0]}
                        frozen = {"route": route, "media": media, "message": {
                            "text": "", "artifact_id": "pic-o", "attachment_kind": "image", "name": "b.png"}}
                        part = {"text": "selected result", "media": media}
                        child = {"route": route, "part": part, "part_ordinal": 0, "media": media, "purpose": "deliver"}
                        receipt = {"state": "confirmed", "locator": "original-native-" + operation + ":gateway:1"}

                        def canonical(value):
                            return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

                        revision, generation = s.rows("SELECT revision,generation FROM host_installations "
                                                      "WHERE plugin='relay'")[0]
                        with closing(sqlite3.connect(s.data / "core.sqlite")) as db:
                            for ordinal, method, payload, result in (
                                    (0, "gateway.plan_send", frozen, {"parts": [part]}),
                                    (1, "gateway.dispatch_part", child, receipt)):
                                key = f"{operation}:gateway:{ordinal}"
                                db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,parent,"
                                           "ordinal,state,result) VALUES(?,?,'external',?,?,?,?,'confirmed',?)",
                                           (execution, key, method, canonical(payload), operation, ordinal,
                                            canonical(result)))
                                db.execute("INSERT INTO host_calls VALUES(?,'relay',?,?,?,?,?,?,'confirmed',?)",
                                           (str(uuid.uuid4()), revision, generation, execution, key, method,
                                            canonical(payload), canonical(result)))
                            db.commit()
                    finally:
                        (s.relay / "pause-route-plan").unlink()
                    result, q = answered("legacy-picture")
                    reply(q, "done")
                    o.finished(event)
                    evidence["legacy_picture"] = {"state": outcome.state(result),
                                                  "children": [c[:3] for c in children(execution, operation)]}
                    ctx.equal("a picture-only send frozen with text beside its picture settles from its confirmed child",
                              evidence["legacy_picture"]["state"], "confirmed")
                    ctx.equal("the frozen picture-only send keeps its plan and child and sends nothing again",
                              evidence["legacy_picture"]["children"],
                              [(0, "gateway.plan_send", "confirmed"), (1, "gateway.dispatch_part", "confirmed")])

                def gateway():
                    command = s.relay / "probe.tmp"
                    command.write_text(json.dumps({"method": "gateway.inbound", "params": {
                        "source": "relay-1", "native_id": "relay-1", "sender": "room-72", "occurred": 10,
                        "kind": "message", "segments": [{"type": "text", "text": "send me a picture"}],
                        "accept": True}}), encoding="utf-8")
                    command.rename(s.relay / "probe.json")
                    s.until((s.relay / "probed.json").exists)
                    inbound = json.loads((s.relay / "probed.json").read_bytes())
                    ctx.equal("the gateway's own room is accepted", inbound["denied"], False)
                    event = inbound["result"]["event"]
                    _, q = o.wire(http)
                    execution = s.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
                    s.op("social", "bind-media", execution, o.actor, "pic-g", "image", "b.png", "fixtures/b.png",
                         name="bind the gateway picture")
                    reply(q, calls=[call("gateway-image", "send", {"text": "前面", "file": {"artifact_id": "pic-g"}})])
                    wire, q = o.wire(http)
                    result = json.loads(next(m["content"] for m in wire["messages"]
                                             if m.get("tool_call_id") == "gateway-image"))
                    reply(q, "done")
                    o.finished(event)
                    plans = [json.loads(a) for (a,) in s.rows(
                        "SELECT args FROM host_calls WHERE execution=? AND method='gateway.plan_send' ORDER BY rowid",
                        execution)]
                    parts = [json.loads(a) for (a,) in s.rows(
                        "SELECT args FROM host_calls WHERE execution=? AND method='gateway.dispatch_part' ORDER BY rowid",
                        execution)]
                    evidence["gateway"] = {"plans": [(p["message"].get("text"), "media" in p) for p in plans],
                                           "effects": ["media" in p for p in parts]}
                    ctx.equal("the text and the picture reach the gateway as two plans", evidence["gateway"]["plans"],
                              [("前面", False), (None, True)])
                    ctx.equal("the picture leaves as its own gateway effect", evidence["gateway"]["effects"],
                              [False, True])
                    ctx.equal("both gateway effects are confirmed", outcome.state(result), "confirmed")
                    picture = {"artifact_id": "pic-g",
                               "version": s.rows("SELECT digest FROM media_versions WHERE id='pic-g'")[0][0]}
                    evidence["gateway"]["dispatched"] = [{"text": p["part"].get("text"), "media": p["part"].get("media")}
                                                         for p in parts]
                    ctx.equal("the text effect carries text alone and the picture effect the picture alone",
                              evidence["gateway"]["dispatched"],
                              [{"text": "selected result", "media": None}, {"text": None, "media": picture}])

                steps(as_file, as_file_lines, as_file_alone, named_text, gateway, image_text, uploaded, legacy_plan,
                      legacy_picture)
    finally:
        # The sections after this one start from the configuration without QQ or Main.
        (s.data / "yuki.toml").write_text(s.base, encoding="utf-8")
    return evidence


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


def snowluma(s):
    """Exercise authentication and reconnects through the actual reverse socket and HTTP listener."""
    ctx, service = s.ctx, s.o.svc
    path = "/onebot/v11/snowluma/ws"
    key = KEYS["env"]
    env = {**s.env, "ONEBOT_ACCESS_TOKEN": key}
    def read(auth=None):
        headers = {"Authorization": auth} if auth else {}
        with closing(http.client.HTTPConnection(service.address, timeout=5)) as client:
            client.request("GET", "/onebot/v11/snowluma/lifecycle-state", headers=headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())

    def state():
        code, body = read("bearer " + key)
        ctx.equal("authenticated health endpoint", code, 200)
        return body

    # Without a data directory, and beside a setting no server would start with.
    def declared(provider):
        done = subprocess.run([service.checked_argv()[0], "gateway", "doctor", "--provider", provider], capture_output=True,
                              text=True, timeout=20, env={**s.env, "ONEBOT_ACCESS_TOKEN": key, "ASR_ENABLED": "neither"})
        return done.returncode, done.stdout

    code, printed = declared("snowluma")
    contract = json.loads(printed) if code == 0 else {}
    actions = {item["action"]: item for item in contract.pop("core_actions", ())}
    ctx.equal("the gateway contract names the path, the actions the core relies on, and that nothing was asked",
              (code, contract, sorted(actions), actions.get("get_image"), key in printed,
               [word for word in ("access_token", "cookie", "qq_number") if word in printed.casefold()]),
              (0, {"provider_id": "snowluma", "protocol": "onebot_v11", "reverse_ws_paths": [path],
                   "contract_status": "declared", "live_probe": "not_run", "provider_private_actions": "not_guaranteed"},
               ["get_forward_msg", "get_friend_msg_history", "get_group_member_info", "get_group_msg_history", "get_image",
                "send_group_msg", "send_private_msg"],
               {"action": "get_image", "effect": "read", "provider_capability": "media_fetch",
                "required_parameters": ["file"]}, False, []))
    for provider in ("telegram", "app", "acp"):
        ctx.equal("no OneBot contract is declared for " + provider, declared(provider), (2, ""))
    (s.data / "yuki.toml").write_text(s.base, encoding="utf-8")
    with service.running(environment={**s.env, "ONEBOT_ACCESS_TOKEN": ""}):
        ctx.equal("an unconfigured lifecycle token is never accepted", read("Bearer " + key)[0], 401)
        ctx.rejects("SnowLuma reverse socket is absent without a token", ValueError,
                    lambda: Peer(service.address, BOT, key, path=path))
    with service.running(environment=env):
        ctx.equal("the monitor is unavailable before QQ is configured", read("Bearer " + key)[0], 503)
        ctx.equal("an invalid token cannot discover monitor readiness", read("Bearer nope")[0], 401)
    s.configure("env")
    startup = ctx.working / "startup-snowluma" / "config" / "onebot.json"
    bundled = {**env, "COMPOSE_PROFILES": "snowluma", "SNOWLUMA_CONFIG_OUTPUT": str(startup),
               "SNOWLUMA_REVERSE_WS_URL": "ws://gateway.test/snowluma/ws"}
    if os.name == "posix":
        bundled.update(SNOWLUMA_UID=str(os.getuid()), SNOWLUMA_GID=str(os.getgid()))
    with service.running(environment=bundled):
        client, = json.loads(startup.read_text())["networks"]["wsClients"]
        ctx.check("startup passes the configured token and reverse URL privately",
                  client["accessToken"] == key and client["url"] == bundled["SNOWLUMA_REVERSE_WS_URL"])
        if os.name == "posix":
            ctx.equal("gateway file and directory retain the configured owner",
                      [(p.stat().st_uid, p.stat().st_gid) for p in (startup, startup.parent)],
                      [(os.getuid(), os.getgid())] * 2)
        for auth in (None, "Bearer wrong", "Basic " + key, "Bearer " + KEYS["other"]):
            ctx.equal("missing, foreign and malformed bearer credentials fail", read(auth)[0], 401)
        offline = state()
        ctx.equal("the monitor starts offline", offline["connected"], False)
        # Its close is on the wire and nobody has read it when the account itself connects.
        stranger = Peer(service.address, BOT, None, path=path)
        with closing(Peer(service.address, BOT, key, path=path)) as peer, closing(stranger):
            s.until(lambda: state()["good"])
            ctx.equal("a refused socket that is still closing does not hold the account",
                      (stranger.receive(), stranger.closure, state()["connected"]),
                      (None, (1008, "Missing Authorization Header"), True))
            for secret, reason in ((None, "Missing Authorization Header"), ("wrong", "Authorization Header is invalid"),
                                   (key, "provider_conflict")):
                with closing(Peer(service.address, BOT, secret, path=path + "/")) as duplicate:
                    ctx.equal("a rejected socket receives a close", duplicate.receive(), None)
                    ctx.equal("authentication precedes duplicate-account checks", duplicate.closure, (1008, reason))
            def heartbeat(online):
                peer.send({"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": int(BOT),
                           "status": {"online": online, "good": online}, "interval": 30000})
                s.until(lambda: state()["online"] == online)
            heartbeat(False)
            ctx.equal("an offline heartbeat retains the connection", state()["connected"], True)
            heartbeat(True)
            packet = s.packet("existing session remains usable", private=True)
            packet["time"] = int(time.time())
            peer.send(packet)
            s.until(lambda: s.event(packet["message_id"]))
            live = state()
            execution = s.op("ingress", "claim", s.event(packet["message_id"])[0][0])["execution"]
            s.intent(execution, "snow-pending", {"text": "生命周期回条"})
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(s.deliver, execution, "snow-pending")
                sent = expect(peer, "send_private_msg")
                busy = state()
                ctx.check("the monitor reports an outstanding gateway send", busy["in_flight_count"] >= 1)
                ack(peer, sent, {"message_id": 990073})
                pending.result(timeout=15)
                s.until(lambda: state()["in_flight_count"] == 0)
        s.until(lambda: not state()["connected"])
        with closing(Peer(service.address, BOT, key, path=path + "/")) as peer:
            s.until(lambda: state()["online"])
            ctx.equal("the account connects again when its first connection is gone, by the path with a slash",
                      state()["connected"], True)
            target = s.packet("missed while reconnecting", private=True)
            target["time"] = packet["time"]
            old = s.packet("beyond maximum replay age", private=True)
            old["time"] = target["time"] - 3601
            for _ in range(80):
                action = peer.receive()
                if action["action"] == "get_friend_msg_history" and action["params"]["user_id"] == 200:
                    ack(peer, action, {"messages": [packet, target, old, target]})
                    break
                ack(peer, action, {"messages": []})
            s.until(lambda: s.event(target["message_id"]))
            marker = s.packet("history barrier", private=True)
            peer.send(marker)
            s.until(lambda: s.event(marker["message_id"]))
            ctx.equal("history respects age, original identity and replay deduplication",
                      [len(s.event(p["message_id"])) for p in (packet, target, old)], [1, 1, 0])
        s.until(lambda: not state()["connected"])
        upstream = "tests/integration/test_onebot_reverse_ws_auth.py::"
        ctx.witness(upstream + "test_unauthenticated_socket_is_refused_for_the_token_not_the_online_account",
                    "a rejected socket receives a close", "authentication precedes duplicate-account checks")
        ctx.witness(upstream + "test_closing_unauthenticated_socket_does_not_hold_the_account",
                    "a refused socket that is still closing does not hold the account")
        doctor, named = "tests/unit/test_gateway_providers.py::test_", (
            "the gateway contract names the path, the actions the core relies on, and that nothing was asked")
        ctx.witness(doctor + "builtin_provider_doctor_freezes_the_core_onebot_contract", named)
        ctx.witness(doctor + "gateway_doctor_does_not_require_runtime_settings", named)
        for provider in ("telegram", "app", "acp"):
            ctx.witness(doctor + "onebot_doctor_declares_only_the_onebot_provider[%s]" % provider,
                        "no OneBot contract is declared for " + provider)
        ctx.witness("tests/unit/test_gateway_providers.py::test_snowluma_registers_dedicated_websocket_routes",
                    "a refused socket that is still closing does not hold the account",
                    "the account connects again when its first connection is gone, by the path with a slash")
        return {"initial": offline, "live": live, "busy": busy, "closed": state(), "conflict": "provider_conflict",
                "catchup": target["message_id"]}


def run(ctx):
    s = Scene(ctx)
    source = review(ctx)
    ctx.write("domain-source-review.json", source)
    # Each fail condition and each review finding runs on its own groups; a red run reports every
    # section's first failure. These share one owner and one store, so they run one after another. The model
    # section runs first, before other sections leave messages waiting for Main.
    shared = (("B10-B11", model, "model-send-receipts.json"),
              (2, namespace, "qq-native-namespace.json"), (3, images, "image-part-effects.json"),
              (4, disabled, "disabled-group-denials.json"), (1, credentials, "credential-switch-races.json"),
              ("B3", keyfile, "key-file-writes.json"), ("B4", rotations, "rotate-identities.json"),
              ("B5", bare, "bare-group-spaces.json"), ("B6", closed, "closed-group-commands.json"),
              ("B7", two_bots, "two-bot-group-switch.json"), ("B8", notices, "closed-group-notifications.json"),
              ("closed", lambda s: closed_group.scenes(s, space, NAMESPACE, expect, ack, quiet), "closed-group-calls.json"),
              ("B9", control_replay, "group-control-replays.json"),
              ("r2-B3", restarted_notice, "restarted-group-notification.json"),
              ("r3-B2-B4", spellings, "group-spellings.json"), ("r3-rows", older_rows, "older-group-rows.json"),
              ("snowluma", snowluma, "snowluma-lifecycle.json"), ("deployment", lifecycle, "snowluma-deployment.json"))
    # Each of these has its own data directory, owner process, loopback port, peers and recorder, and changes no
    # state of this process, so they run beside the ones above and one another.
    apart = (("recovery", group_recovery.scenes, "group-recovery.json"),
             ("takeover", route_takeover.scenes, "route-takeover.json"),
             ("delivery", social_delivery.scenes, "social-delivery.json"),
             ("views", message_views.scenes, "message-view-counts.json"),
             ("names", group_names.messages, "group-names.json"),
             ("window", reconnection.windows, "history-windows.json"),
             ("boundaries", reconnection.boundaries, "history-boundaries.json"),
             ("adoption", adopted_bot.scenes, "adopted-bot.json"),
             ("called", adopted_bot.called, "called-by-name.json"),
             ("alone", without_participation.scenes, "without-participation.json"),
             ("limits", adopted_bot.limits, "deployment-limits.json"),
             ("conversation", conversation_settings.scenes, "conversation-settings.json"),
             ("tools", tool_settings.scenes, "tool-settings.json"),
             ("drawing", lambda ctx: drawing.delivery(ctx, ack, expect), "drawing-delivery.json"),
             ("stickers", sticker_recovery.scenes, "sticker-delivery.json"),
             ("platform-stickers", sticker_platforms.scenes, "platform-stickers.json"),
             ("described-stickers", sticker_descriptions.scenes, "described-stickers.json"),
             ("plugin-vision", plugin_vision.scenes, "plugin-vision.json"),
             ("media-rounds", media_rounds.scenes, "media-rounds.json"))

    def ran(section, on):
        try:
            return section(on), None
        except Exception as error:
            return None, error

    evidence = {}
    failures = []
    with ThreadPoolExecutor(4) as pool:
        in_turn = pool.submit(lambda: [ran(section, s) for _, section, _ in shared])
        beside = [pool.submit(ran, section, ctx) for _, section, _ in apart]
        outcomes = in_turn.result() + [one.result() for one in beside]
    for (name, _, artifact), (found, error) in zip(shared + apart, outcomes, strict=True):
        if error is None:
            evidence[artifact] = found
            ctx.write(artifact, found)
        else:
            failures.append(f"fail {name}: {type(error).__name__}: {error}")
    if failures:
        ctx.write("section-failures.json", failures)
        raise CaseFailure("; ".join(failures))
    secrets(ctx, s)
    return {"card": "CORE-072", "evidence": sorted(evidence) + ["domain-source-review.json"],
            "fail_conditions": {"1": "credential-switch-races.json", "2": "qq-native-namespace.json",
                                "3": "image-part-effects.json", "4": "disabled-group-denials.json"}}
