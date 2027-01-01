"""Stickers outside QQ, on the real owner: Telegram through its installed gateway, and the App and ACP by the Host.

The gateway (tests/peers/stickers/telegram.py), the sticker plugin, the QQ gateway and the model are local stand-ins.
What the real Telegram plugin does with a sticker is proven by the extension repository's EXT-003 and EXT-004."""

import gzip
import hashlib
import json
import os
import signal
import sys
import time
import uuid
from itertools import count
from pathlib import Path
from urllib.request import Request, urlopen

from tests.harness import CaseFailure, sticker_previews
from tests.harness.compact import call, reply
from tests.harness.drawing import BLUE, GREEN, RED, answer_of, inline, picture
from tests.harness.sticker_recovery import quiet
from tests.harness.stickers import CHAT, PLATFORMS, QUIET, RECOVERY, SOCIAL, Chat, Stage, sticker, wire
from tests.peers.chat.recorder import Recorder

APP = "tests/unit/test_app_stickers.py::"
KEEPS = PLATFORMS + "test_telegram_current_and_reply_stickers_keep_original_format"
BOT, PERSON = "80002", "10002"
WEBP = b"RIFF" + (24).to_bytes(4, "little") + b"WEBPVP8L" + bytes(16)
TGS = gzip.compress(json.dumps({"v": "5", "layers": [], "w": 64, "h": 64}).encode(), mtime=0)
WEBM = b"\x1a\x45\xdf\xa3" + bytes(range(64)) * 700  # more than one page of a gateway's transfer
# Upstream's parameters: how Telegram marks it, what it arrives as, the original and the emoji it stands for.
FORMATS = (("flags0-image-static-image/webp", "image", WEBP, "笑"),
           ("flags1-file-animated-application/x-tgsticker", "file", TGS, "开心"),
           ("flags2-video-video-video/webm", "video", WEBM, "得意"))


class Telegram:
    def __init__(self, stage, name="telegram-stand-in", bot=BOT, plugin="telegram-stand-in", namespace="stand-in"):
        self.stage, self.folder, self.numbers = stage, stage.ctx.working / name, count(21)
        (self.folder / "originals").mkdir(parents=True)
        self.plugin, self.application = plugin, {"application": bot}
        o = stage.o
        with stage.opening():
            self.bot = o.op("account", "open", "telegram", namespace, bot, 1, "--start", 1,
                            name="open Yuki's Telegram account")
            o.op("account", "open", "telegram", namespace, PERSON, 1, "--person", o.actor, "--start", 1,
                 name="the same person's Telegram account")
        program = [str(stage.ctx.root / "tests/peers/stickers/telegram.py"), str(self.folder),
                   str(stage.ctx.root / "sdk/python")]
        grants = ["gateway.inbound", "gateway.media", "gateway.send", "media.open", "forget.owner"]
        with (stage.studio.data / "yuki.toml").open("a") as settings:
            settings.write(f'\n[[plugins]]\nid="{plugin}"\nnamespace="{namespace}"\nplatform="telegram"\n'
                           'bot_stage=' + json.dumps(self.bot["assignment"])
                           + "\nprogram=" + json.dumps(sys.executable) + "\nargs="
                           + json.dumps(program) + "\ngrants=" + json.dumps(grants)
                           + f'\n[plugins.gateway_media]\napplication="{bot}"\n')

    def online(self):
        self.stage.o.until(lambda: self.stage.o.rows(
            "SELECT 1 FROM host_installations WHERE plugin=? AND online", self.plugin))

    def read(self, name):
        """How often this original was asked for."""
        log = self.folder / "read.log"
        return log.read_text(encoding="utf-8").splitlines().count(name) if log.exists() else 0

    def say(self, segments, accept=False, edits=None, nickname=None, **beside):
        """A private message as the plugin hands it over; returns its event. `edits` is the one it is an edit of, and
        `beside` what the plugin says of its files and of the message it answers."""
        number = next(self.numbers)
        native = edits or f"{PERSON}:{number}"
        frame = {"source": native, "native_id": native, "sender": PERSON, "kind": "edit" if edits else "message",
                 "native_version": str(number) if edits else None, "accept": accept,
                 "occurred": 1_700_000_000_000 + number, "segments": segments, "media_identity": self.application, **beside}
        if nickname:
            frame["sender_profile"] = {"nickname": nickname}
        event = self.hand(frame)
        self.native, self.frame = native, frame
        return event

    def hand(self, frame):
        receipt = self.folder / "handed.json"
        receipt.unlink(missing_ok=True)
        staged = self.folder / "frame.part"
        staged.write_text(json.dumps(frame, ensure_ascii=False), encoding="utf-8")
        staged.replace(self.folder / "frame.json")
        self.stage.o.until(receipt.exists)
        return json.loads(receipt.read_text(encoding="utf-8"))["result"]["event"]

    def ask(self, text):
        stage = self.stage
        stage.studio.event = self.say([{"type": "text", "text": text}], accept=True)
        stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
        return stage.studio.execution()

    def sent(self):
        log = self.folder / "sent.jsonl"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def digest(data):
    return hashlib.sha256(data).hexdigest()


def answered(stage, args):
    """A send, and everything the model was told of it."""
    identity = stage.start_send(args)
    stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
    return json.dumps(answer_of(stage.studio.body, identity), ensure_ascii=False)


def received(ctx, stage, telegram):
    """What Telegram marks as a sticker is kept as it was sent, animated and video ones too."""
    o = stage.o
    for name, kind, data, emoji in FORMATS:
        reference = f"original-{kind}"
        (telegram.folder / "originals" / reference).write_bytes(data)
        event = telegram.say([{"type": "media", "kind": kind, "reference": reference, "sticker": {"summary": emoji}}])
        native = telegram.native
        o.until(lambda: o.rows("SELECT 1 FROM sticker_sources WHERE event=? AND state!='queued'", event))
        kept = f"a Telegram sticker that is {kind} is received as a sticker and kept byte for byte"
        ctx.equal(kept, o.rows("SELECT t.platform,t.summary,t.state,t.error,s.kind,s.digest FROM sticker_sources t "
                               "JOIN media_sources s USING(event,slot) WHERE t.event=?", event),
                  [("telegram", emoji, "collected", None, kind, digest(data))])
        answer = telegram.say([{"type": "text", "text": "这个"}, {"type": "reply", "native_id": native}])
        quoted = f"a reply to the {kind} sticker carries the same original"
        ctx.equal(quoted, o.rows("SELECT s.event,s.kind,t.summary,s.digest FROM media_handles h JOIN media_sources s "
                                 "ON s.event=h.source AND s.slot=h.source_slot JOIN sticker_sources t "
                                 "ON t.event=s.event AND t.slot=s.slot WHERE h.event=?", answer),
                  [(event, kind, emoji, digest(data))])
        ctx.witness(f"{KEEPS}[{name}]", kept, quoted)
    (telegram.folder / "originals" / "plain").write_bytes(picture(BLUE))
    plain = telegram.say([{"type": "media", "kind": "image", "reference": "plain"}])
    time.sleep(0.8)
    ctx.equal("a Telegram picture that is no sticker is not collected",
              o.rows("SELECT count(*) FROM sticker_sources WHERE event=?", plain), [(0,)])
    ctx.equal("collecting Telegram stickers asks no model and says nothing", (stage.paid(), telegram.sent()), (0, []))
    ctx.equal("without a vision connection no sticker waits to be described",
              (o.rows("SELECT count(*) FROM sticker_descriptions"), stage.asked("annotate")), ([(0,)], []))


def streamed(ctx, stage, telegram):
    """An original of eight MiB passes through the owner in pieces."""
    o, mib = stage.o, 1024 * 1024
    owner, = (int(entry.name) for entry in Path("/proc").iterdir() if entry.name.isdigit()
              and str(stage.studio.data).encode() in (said := command_line(entry)) and said.endswith(b"\0run\0"))

    def anonymous():
        return next(int(line.split()[1]) * 1024 for line in Path(f"/proc/{owner}/status").read_text().splitlines()
                    if line.startswith("RssAnon"))

    def collect(name, size, color):
        data = picture(color)
        data += b"x" * (size - len(data))
        (telegram.folder / "originals" / name).write_bytes(data)
        before, most = anonymous(), 0
        event = telegram.say([{"type": "media", "kind": "image", "reference": name, "sticker": {"summary": "大图"}}])
        until = time.monotonic() + 90
        while not (rows := o.rows("SELECT state,error FROM sticker_sources WHERE event=? AND state!='queued'", event)):
            most = max(most, anonymous())
            if time.monotonic() > until:
                raise CaseFailure(f"{name} was not collected in time")
            time.sleep(0.01)
        return data, rows, max(most, anonymous()) - before

    collect("three-mib", 3 * mib, (3, 3, 3))  # the store's page caches are full after this one
    data, rows, grown = collect("eight-mib", 8 * mib, (8, 8, 8))
    file = stage.studio.workspace / "stickers/telegram/files" / (digest(data) + ".png")
    whole = "an original of eight MiB is collected byte for byte without a vision connection"
    ctx.equal(whole, (rows, file.stat().st_size, digest(file.read_bytes()) == digest(data),
                      o.rows("SELECT count(*) FROM sticker_descriptions")), ([("collected", None)], 8 * mib, True, [(0,)]))
    small = "while it passes through, the owner's memory grows by less than four MiB"
    ctx.check(small, grown < 4 * mib)
    ctx.witness("tests/unit/test_sticker_library.py::test_real_eight_mib_original_without_vision_stays_streamed",
                whole, small)
    return grown


def command_line(entry):
    try:
        return (entry / "cmdline").read_bytes()
    except OSError:
        return b""  # it has ended since


def named(ctx, stage, telegram):
    """Whom a Telegram text names, by the name they use or by their account, as on QQ. The installed gateway sends the
    names as they are written; the Host also tells it whose they are and where they stand."""
    o = stage.o
    telegram.say([{"type": "text", "text": "早"}], nickname="Ice")
    execution = telegram.ask("叫我一声")
    (account,), = o.rows("SELECT id FROM accounts WHERE platform='telegram' AND native=?", PERSON)
    before, text = len(telegram.sent()), "前😀@Ice，@Ice 你好"
    answered(stage, {"text": "前😀@Ice，@{account:%s} 你好" % account})
    stage.close()
    ctx.equal("a Telegram text names an account by the name its person uses, never by its reference",
              [p["part"].get("text") for p in telegram.sent()[before:]], [text])
    plan, = o.rows("SELECT payload FROM operations WHERE namespace=? AND operation_id LIKE '%:gateway:0'", execution)
    ctx.equal("the gateway is told whose each name is and where it stands",
              [(m["account"], m["native"], text.encode()[m["start"]:m["end"]].decode())
               for m in json.loads(plan[0])["mentions"]], [(account, PERSON, "@Ice")] * 2)
    part, = o.rows("SELECT payload FROM operations WHERE namespace=? AND operation_id LIKE '%:gateway:1'", execution)
    ctx.equal("a part sent as it is written is told whose each name in it is",
              [(m["native"], text.encode()[m["start"]:m["end"]].decode())
               for m in json.loads(part[0]).get("mentions", [])], [(PERSON, "@Ice")] * 2)


def telling(ctx, stage, telegram):
    """The text first, then the sticker as Telegram's own kind of message, once."""
    o = stage.o
    text = "@同一个人 看这个"
    execution = telegram.ask("来个得意的")
    before = len(telegram.sent())
    said = answered(stage, {"text": text, "sticker": {"goal": "得意"}})
    at_once = "a Telegram send returns with its sticker accepted"
    ctx.check(at_once, '"sticker": {"status": "accepted"}' in said)
    stage.close()
    done = stage.settled(execution)
    parts = telegram.sent()[before:]
    follows = "on Telegram the text goes first and the sticker follows alone as what it is"
    ctx.equal(follows, (done["state"], [(p["part"].get("text"), p["part"].get("sticker"), p["sha256"]) for p in parts],
                        {p["route"]["chat"] for p in parts}),
              ("confirmed", [(text, None, None), (None, "video/webm", digest(WEBM))], {PERSON}))
    telegram.ask("刚才发了什么")
    reply(stage.studio.answer, calls=[call("read-telegram", "read_chat", {})])
    stage.studio.body, stage.studio.answer = o.wire(stage.http)
    history = json.dumps(answer_of(stage.studio.body, "read-telegram"), ensure_ascii=False)
    named = "Yuki's history names the Telegram sticker by its tags, after its text"
    ctx.check(named, 0 <= history.find(text) < history.find("[表情: 得意]"))
    stage.close()
    ctx.witness(RECOVERY + "test_native_telegram_parts_and_work_projection_use_original_delivery_vector[False]",
                at_once, follows, named)

    execution = telegram.ask("再来一个")
    before = len(telegram.sent())
    (telegram.folder / "lose-pictures").touch()
    lost_said = answered(stage, {"text": text, "sticker": {"goal": "笑"}})
    stage.close()
    lost = stage.settled(execution)
    (telegram.folder / "lose-pictures").unlink()
    unknown = "a Telegram sticker whose answer was lost is unknown, and its text stays sent"
    text_sent = o.rows("SELECT state FROM operations WHERE namespace=? AND operation_id=?",
                       execution, lost["operation"])
    ctx.equal(unknown, (lost["state"], '"sticker": {"status": "accepted"}' in lost_said, text_sent,
                        len(telegram.sent()) - before), ("unknown", True, [("confirmed",)], 2))
    return execution, len(telegram.sent())


def aimed(ctx, stage, telegram, device):
    """The collection is the one of the platform the send goes to, not of where the turn began."""
    o, gateway = stage.o, stage.gateway
    stage.pictures.update({"st-both": picture(GREEN), "st-qq": picture(RED)})
    for name, summary in (("st-both", "[同款]"), ("st-qq", "[开心]"), ("st-qq-only", "[委屈]")):
        stage.pictures.setdefault(name, picture((9, 9, 9)))
        event = stage.say([sticker(name, sub_type=1, summary=summary)], QUIET)
        o.until(lambda: o.rows("SELECT 1 FROM sticker_sources WHERE event=? AND state='collected'", event))
    (telegram.folder / "originals" / "both").write_bytes(WEBP + b"both")
    event = telegram.say([{"type": "media", "kind": "image", "reference": "both", "sticker": {"summary": "同款"}}])
    o.until(lambda: o.rows("SELECT 1 FROM sticker_sources WHERE event=? AND state='collected'", event))
    chat, = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0]

    def outcome(execution):
        done = stage.settled(execution)
        return done["state"], done["error"], stage.asked("select")[-1]["platform"]

    for matching, goal in ((True, "同款"), (False, "得意")):
        sent = len(gateway.sent)
        execution, _ = stage.once("QQ 上来一张", {"text": "给你", "sticker": {"goal": goal},
                                               "target": {"person_id": o.actor}})
        result = outcome(execution)
        name = f"a send to QQ picks from the QQ collection when it {'has' if matching else 'lacks'} a fitting sticker"
        ctx.equal(name, (result, [p for _, p in gateway.sent[sent + 1:]]),
                  (("confirmed", None, "qq"), [wire(picture(GREEN), user_id=200)]) if matching
                  else (("failed", "emoji_no_candidate", "qq"), []))
        ctx.witness(SOCIAL + "test_illustration_uses_actual_target_platform_instead_of_actor_entry"
                    f"[{matching}-qq]", name)
    for kind, where in (("person", {"user_id": 200}), ("space", {"group_id": int(CHAT)})):
        # The person's send is asked for in the group, which makes the group known for the next one.
        chosen = o.actor if kind == "person" else o.rows(
            "SELECT id FROM contact_spaces WHERE json_extract(space_key,'$[0]')='qq'"
            " AND json_extract(space_key,'$[2]')=?", CHAT)[0][0]
        sent = len(gateway.sent)
        execution, said = stage.once("发一张到 " + kind, {"text": "sent", "sticker": {"goal": "同款"},
                                                       "target": {kind + "_id": chosen}}, group=kind == "person")
        name = f"a sticker that follows its text goes to the {kind} the send was for, not to where it was asked for"
        ctx.equal(name, (outcome(execution), said["sticker"]["status"],
                         [{key: params[key] for key in where} for _, params in gateway.sent[sent:]],
                         gateway.sent[-1][1]),
                  (("confirmed", None, "qq"), "accepted", [where, where], wire(picture(GREEN), **where)))
        ctx.witness("tests/unit/test_social_delivery_integrity.py::test_deferred_illustration_keeps_selected_target"
                    f"[{kind}]", name)
    for matching, goal in ((True, "同款"), (False, "委屈")):
        execution = stage.ask("做件事，结果发到 Telegram")
        started = f"start-{goal}"
        reply(stage.studio.answer, calls=[call(started, "manage_task", {"action": "start", "goal": "发到 Telegram"})])
        stage.studio.body, stage.studio.answer = o.wire(stage.http)
        said = answer_of(stage.studio.body, started)
        work = said.get("data", said)["work_id"]
        device.http(f"/client/v1/works/{work}/move", {"request_id": str(uuid.uuid4()), "conversation_id": chat,
                                                       "previous_id": None})
        sent, elsewhere = len(gateway.sent), len(telegram.sent())
        stage.send({"text": "给你", "sticker": {"goal": goal}})
        reply(stage.studio.answer, "done")
        quiet(stage)
        result, parts = outcome(execution), telegram.sent()[elsewhere:]
        name = (f"a QQ task moved to Telegram picks from the Telegram collection when it "
                f"{'has' if matching else 'lacks'} a fitting sticker")
        ctx.equal(name, (result, len(gateway.sent) - sent, [(p["route"]["chat"], p["part"].get("text"), p["sha256"])
                                                            for p in parts]),
                  (("confirmed" if matching else "failed", None if matching else "emoji_no_candidate", "telegram"), 0,
                   [(PERSON, "给你", None), *([(PERSON, None, digest(WEBP + b"both"))] if matching else [])]))
        ctx.witness(SOCIAL + "test_illustration_uses_actual_target_platform_instead_of_actor_entry"
                    f"[{matching}-telegram]", name)


class Device:
    """A paired App."""

    def __init__(self, stage):
        self.stage, self.token = stage, None
        code = stage.o.op("personal", "issue", stage.o.actor, str(uuid.uuid4()), "chat")["code"]
        self.token = self.http("/client/v1/pair", {"code": code, "device_label": "sticker App"})["token"]

    def http(self, path, body=None, session=None):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if session:
            headers["X-Yuki-Conversation"] = session
        request = Request("http://" + self.stage.o.svc.address + path, headers=headers,
                          data=None if body is None else json.dumps(body).encode())
        with urlopen(request, timeout=8) as response:
            said = json.load(response)
        return said.get("data", said)

    def ask(self, text, session=None, attachments=()):
        stage, extra = self.stage, {"attachments": attachments} if attachments else {}
        said = self.http("/client/v1/messages", {"request_id": str(uuid.uuid4()), "text": text, **extra}, session)
        stage.studio.event, self.conversation = said["event_id"], said["conversation_id"]
        stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
        return stage.studio.execution()

    def said(self, session=None):
        items = self.http(f"/client/v1/conversations/{self.conversation}/events", session=session)["items"]
        return [(item["text"], [(a.get("sticker"), a.get("mime_type")) for a in item["attachments"]])
                for item in items if item["direction"] == "outbound"]


def desktop(ctx, stage, device):
    """The App shows a picture from any collection as a sticker; an editor shows none that is not its own."""
    execution = device.ask("发个表情吧")
    said = answered(stage, {"text": "给你一个", "sticker": {"goal": "开心", "emotion": "高兴"}})
    stage.close()
    done, asked = stage.settled(execution), stage.asked("select")[-1]
    chosen = "the App's sticker is a picture from another platform's collection, not a better matching animation"
    ctx.equal(chosen, (done["state"], asked["platform"], asked["shared"], '"sticker": {"status": "accepted"}' in said),
              ("confirmed", "app", True, True))
    reads = "the App reads it as a sticker of its own message after the text"
    ctx.equal(reads, device.said(), [("给你一个", []), ("[表情: [开心]]", [(True, "image/png")])])
    ctx.witness(APP + "test_desktop_sticker_comes_from_any_catalog_and_reads_as_a_sticker", chosen, reads)

    stage.studio.file("/workspace/plain.png").write_bytes(picture(BLUE))
    device.ask("发张图")
    stage.send({"file": {"path": "/workspace/plain.png"}})
    stage.close()
    plain = "an ordinary picture in the App is no sticker"
    ctx.equal(plain, device.said()[-1][1], [(None, "image/png")])
    session = device.http("/client/v1/acp/sessions", {"request_id": str(uuid.uuid4())})["session_id"]
    execution = device.ask("在编辑器里发个表情", session)
    stage.send({"text": "给你一个", "sticker": {"goal": "开心"}})
    stage.close()
    done, asked = stage.settled(execution), stage.asked("select")[-1]
    editor = "an editor's conversation is offered its own collection only"
    ctx.equal(editor, (done["state"], done["error"], asked["platform"], asked["shared"], device.said(session)),
              ("failed", "emoji_no_candidate", "acp", False, [("给你一个", [])]))
    ctx.witness(APP + "test_only_the_desktop_shows_every_catalog_and_plain_pictures_are_no_stickers", chosen, reads,
                plain, editor)


def offered(stage):
    return sorted(tool["function"]["name"] for tool in stage.studio.body["tools"])


def waiting(ctx, stage, telegram):
    """A turn a Telegram message began ends with its text sent and its sticker still to be chosen."""
    execution, before = telegram.ask("临走前来一个"), len(telegram.sent())
    tools = offered(stage)
    stage.hold()
    answered(stage, {"text": "稍等", "sticker": {"goal": "得意"}})
    stage.close()
    ctx.equal("the text is sent and its sticker waits when the owner stops",
              (stage.image(execution)["state"], len(telegram.sent()) - before), ("pending", 1))
    return execution, tools, before


def resumed(ctx, stage, telegram, execution, tools, before):
    """The owner starts before the plugin the turn came from does."""
    stopped = "an owner that stopped sends nothing more of a waiting sticker"
    time.sleep(1)
    ctx.equal(stopped, (stage.image(execution)["state"], len(telegram.sent()) - before), ("pending", 1))
    stage.hold(False)
    (telegram.folder / "hold-start").touch()
    with stage.running():
        time.sleep(1.5)
        waits = "a waiting sticker is neither sent nor given up while its plugin is still starting"
        state = stage.image(execution)["state"]
        ctx.equal(waits, (state in ("pending", "chosen", "sending"), len(telegram.sent()) - before), (True, 1))
        (telegram.folder / "hold-start").unlink()
        telegram.online()
        goes = "it is sent once when the plugin has started"
        ctx.equal(goes, (stage.settled(execution)["state"], len(telegram.sent()) - before), ("confirmed", 2))
        ctx.witness("tests/integration/test_sticker_restart_dependencies.py::"
                    "test_pending_plugin_illustration_resumes_after_real_plugin_start", waits, goes)
        telegram.ask("还在吗")
        again = offered(stage)
        stage.close()
        same = "an owner started again offers the model the same tools, sending and reading a chat among them"
        ctx.equal(same, (again, {"send", "read_chat"} <= set(again)), (tools, True))
        absent(ctx, stage, telegram)
    ctx.witness("tests/integration/test_sticker_container_assembly.py::"
                "test_offline_container_starts_freezes_tools_and_closes_sticker_resources", stopped, goes, same)


def absent(ctx, stage, telegram):
    """The gateway a sticker came through is gone for longer than an original that cannot be read is tried."""
    o, hold, data = stage.o, telegram.folder / "hold-absent", picture((7, 70, 170))
    hold.touch()
    (telegram.folder / "originals" / "absent").write_bytes(data)
    event = telegram.say([{"type": "media", "kind": "image", "reference": "absent", "sticker": {}}])
    o.until(lambda: telegram.read("absent"))
    os.kill(int((telegram.folder / "pid").read_text()), signal.SIGKILL)
    o.until(lambda: not o.rows("SELECT 1 FROM host_installations WHERE plugin='telegram-stand-in' AND online"))
    hold.unlink()

    def state(event=event):
        return o.rows("SELECT state,error FROM sticker_sources WHERE event=?", event)[0]

    # A QQ sticker nobody has the picture of uses up its tries meanwhile, some ten seconds.
    unreadable = stage.say([sticker("never-there", sub_type=1)], QUIET)
    given_up = time.monotonic() + 40
    while state(unreadable)[0] == "queued" and time.monotonic() < given_up:
        time.sleep(0.2)
    ctx.equal("an original that cannot be read is given up", state(unreadable)[0], "failed")
    away = state()
    o.op("host", "restart", "telegram-stand-in")
    telegram.online()
    o.until(lambda: state()[0] != "queued")
    ctx.equal("a sticker waits for the gateway it came through, and is collected when that is back",
              (away, state()), (("queued", None), ("collected", None)))
    o.until(lambda: o.rows("SELECT 1 FROM sticker_descriptions WHERE digest=? AND state='failed'", digest(data)))


def scenes(ctx):
    with Recorder() as http:
        stage = Stage(ctx, http, "platform-stickers")
        telegram = Telegram(stage)
        with stage.running():
            telegram.online()
            received(ctx, stage, telegram)
            grown = streamed(ctx, stage, telegram)
            named(ctx, stage, telegram)
            execution, sent = telling(ctx, stage, telegram)
        stage.sees()
        http.wires = Chat()
        with stage.running():
            telegram.online()
            time.sleep(1.5)
            once = "a restart sends the lost Telegram sticker no second time"
            ctx.equal(once, (stage.image(execution)["state"], len(telegram.sent())), ("unknown", sent))
            ctx.witness(RECOVERY + "test_native_telegram_parts_and_work_projection_use_original_delivery_vector[True]",
                        "a Telegram sticker whose answer was lost is unknown, and its text stays sent", once)
            device = Device(stage)
            aimed(ctx, stage, telegram, device)
            desktop(ctx, stage, device)
            sticker_previews.uploaded(ctx, stage, device)
            sticker_previews.lifetimes(ctx, stage, telegram)
            sticker_previews.underway(ctx, stage, telegram)
            sticker_previews.located(ctx, stage, telegram)
            execution, tools, before = waiting(ctx, stage, telegram)
        resumed(ctx, stage, telegram, execution, tools, before)
        # Three QQ stickers and one of Telegram's that are pictures, and two animations with a still picture.
        described = [inline(body)[0] for body in http.wires.described]
        ctx.equal("a model that sees is asked once about each new sticker with a picture, and about nothing else",
                  (len(described), len(set(described)), stage.paid(vision=True)), (6, 6, 6))
        return {"telegram": "stand-in for the installed gateway", "eight_mib_growth": grown, "sent": telegram.sent(), "images":
                stage.o.rows("SELECT state,error,count(*) FROM social_images GROUP BY state,error ORDER BY 1,2")}
