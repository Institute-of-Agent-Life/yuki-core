"""Stickers on the real owner: collected from what people send, picked by the sticker plugin, and sent once.

The plugin (tests/peers/stickers/peer.py), the QQ gateway and the model are local stand-ins; the plugin's own
collection is proven on the original Manager by the extension repository's EXT-032."""

import base64
import hashlib
import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from itertools import count

from tests.harness.compact import call, reply
from tests.harness.drawing import BLUE, GREEN, RED, Studio, answer_of, base, picture, profile
from tests.peers.onebot.peer import Peer

SOCIAL = "tests/unit/test_social_illustrations.py::"
RECOVERY = "tests/unit/test_social_illustration_recovery.py::"
ADMISSION = "tests/unit/test_sticker_text_admission_recovery.py::"
ORDINARY = "tests/unit/test_sticker_ordinary_admission.py::"
PLATFORMS = "tests/unit/test_sticker_platforms.py::"
KEY, OTHER_KEY = "sticker-gateway-synthetic", "sticker-other-gateway-synthetic"
CHAT, QUIET = "820", "821"  # one group Yuki answers in when named, one she only reads
HAPPY = {"text": "正文先到", "sticker": {"goal": "开心", "emotion": "高兴"}}


class Gateway:
    """A stand-in for SnowLuma. It answers each send with a message number unless `fate` says otherwise:
    fate(params) gives the answer's fields, or None to leave the send unanswered until `release`."""

    def __init__(self, address, pictures, bot="100", key=KEY):
        self.pictures, self.sent, self.held, self.fate = pictures, [], [], None
        self.numbers, self.lock = count(91001), threading.Lock()
        self.peer = Peer(address, bot, key)
        self.peer.socket.settimeout(None)
        plain = self.peer.frame

        def frame(opcode, data):
            with self.lock:
                plain(opcode, data)

        self.peer.frame = frame
        self.thread = threading.Thread(target=self.follow, daemon=True)
        self.thread.start()

    def follow(self):
        try:
            self.serve()
        except OSError:
            pass  # a killed owner cuts the connection

    def serve(self):
        while (frame := self.peer.receive()) is not None:
            action, params, data = frame.get("action"), frame.get("params") or {}, {}
            if action == "get_image":
                found = self.pictures.get(params.get("file"))
                data = {"base64": base64.b64encode(found).decode()} if found else {}
            elif action in ("send_private_msg", "send_group_msg", "upload_group_file"):
                self.sent.append((action, params))
                said = self.fate(params) if self.fate else {}
                if said is None:
                    self.held.append(frame)
                    continue
                self.answer(frame, said)
                continue
            self.peer.send({"echo": frame.get("echo"), "status": "ok", "retcode": 0, "data": data})

    def answer(self, frame, said):
        self.peer.send({"echo": frame.get("echo"), "status": "ok", "retcode": 0,
                        "data": {"message_id": next(self.numbers)}, **said})

    def release(self):
        self.fate, held = None, self.held
        self.held = []
        for frame in held:
            self.answer(frame, {})

    def images(self):
        return [params for _, params in self.sent
                if any(segment["type"] == "image" for segment in params.get("message", []))]

    def texts(self):
        return ["".join(s["data"].get("text", "") for s in params["message"]) for _, params in self.sent
                if any(s["type"] == "text" for s in params.get("message", []))]

    def close(self):
        try:
            self.peer.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # the owner closed it first
        self.thread.join(timeout=5)
        self.peer.close()


def pictured(params):
    return any(segment["type"] == "image" for segment in params.get("message", []))


class Chat(queue.Queue):
    """A chat model's requests without those to describe a sticker, each of which is kept in `described` and refused at
    once. The scene says how many there may be."""

    def __init__(self):
        super().__init__()
        self.described = []

    def put(self, item, *args, **kwargs):
        if "为共享表情图片建立检索资料".encode() in item[1]:
            self.described.append(json.loads(item[1]))
            return item[2].put(({"error": {"message": "not here"}}, 0, 400))
        super().put(item, *args, **kwargs)


class Stage:
    """The chat model reads no pictures, so that nothing is described, until `sees`."""

    def __init__(self, ctx, http, name="stickers"):
        self.ctx, self.http = ctx, http
        self.folder = ctx.working / (name + "-plugin")
        self.folder.mkdir()
        inputs = ctx.working / name / "media-inputs"
        argv = [str(ctx.root / "tests/peers/stickers/peer.py"), str(self.folder), str(ctx.root / "sdk/python"),
                str(inputs)]
        transfer = "gateway_transfer_directory=" + json.dumps(str(ctx.working / name / "media-transfer")) + "\n"
        plugin = (transfer + '\n[[plugins]]\nid="stickers"\nnamespace="official.stickers"\nprogram=' + json.dumps(sys.executable)
                  + "\nargs=" + json.dumps(argv) + '\ngrants=["tool.call","forget.owner"]\n'
                  '[[plugins.tools]]\nname="sticker_catalog"\ndescription="Collect a sticker or pick one."\n'
                  'parallel_read=false\ncacheable=false\nschema={type="object"}\n')
        self.studio = Studio(ctx, name, http, {"main": self.blind()},
                             schema=66, extra=plugin)
        self.o = self.studio.o
        with self.o.svc.running():
            self.other_bot = self.o.op("account", "open", "qq", "compact", "101", 1, "--start", 1,
                                       name="open Yuki's second account")
        settings = self.studio.data / "yuki.toml"
        settings.write_text(settings.read_text() + '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n'
                            f'"{CHAT}"="open"\n"{QUIET}"="observe"\n[[qq.bots]]\nself_id="100"\nstage='
                            + json.dumps(self.o.bot["assignment"]) + '\ntoken_env="STICKER_QQ_KEY"\n'
                            '[[qq.bots]]\nself_id="101"\nstage=' + json.dumps(self.other_bot["assignment"])
                            + '\ntoken_env="STICKER_OTHER_KEY"\n')
        self.env = {**os.environ, "STICKER_QQ_KEY": KEY, "STICKER_OTHER_KEY": OTHER_KEY}
        self.native, self.calls = count(83001), count(1)
        self.pictures, self.gateway, self.up = {}, None, False

    def blind(self):
        return profile(base(self.http), "openai_compatible", capabilities=["tools"])

    def sees(self, extra=()):
        """From the next start the chat model reads pictures."""
        self.studio.profiles({"main": profile(base(self.http), "openai_compatible")}, extra=extra)

    @contextmanager
    def opening(self):
        """The owner while accounts are opened; who opens more within it shares its one start."""
        if self.up:
            yield
            return
        with self.o.svc.running(environment=self.env):
            self.up = True
            try:
                yield
            finally:
                self.up = False

    @contextmanager
    def connected(self):
        self.gateway = Gateway(self.o.svc.address, self.pictures)
        try:
            self.o.until(lambda: self.o.op("qq", "status", "100")["online"])
            self.o.until(lambda: self.o.rows("SELECT 1 FROM host_installations WHERE plugin='stickers' AND online"))
            yield self.gateway
        finally:
            self.gateway.close()

    @contextmanager
    def running(self):
        with self.o.svc.running(environment=self.env), self.connected() as gateway:
            yield gateway

    @contextmanager
    def killed(self):
        """An owner that dies where the block ends."""
        server = subprocess.Popen([*self.o.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True, env=self.env)
        try:
            self.o.svc.address = json.loads(server.stdout.readline())["listen"]
            gateway = Gateway(self.o.svc.address, self.pictures)
            try:
                self.gateway = gateway
                self.o.until(lambda: self.o.op("qq", "status", "100")["online"])
                self.o.until(lambda: self.o.rows("SELECT 1 FROM host_installations WHERE plugin='stickers' AND online"))
                yield gateway
            finally:
                server.kill()
                server.wait(timeout=10)
                gateway.close()
        finally:
            if server.poll() is None:
                server.kill()
                server.wait(timeout=10)
            server.stdout.close()

    def say(self, segments, group=None, mid=None, user=200):
        """A message through the gateway; returns its event. `mid` repeats an earlier one."""
        mid = mid or next(self.native)
        self.last = mid
        frame = {"self_id": 100, "user_id": user, "post_type": "message", "message_id": mid,
                 "time": 1_700_000_000 + mid, "sender": {"nickname": "Alice"}, "message": segments,
                 "message_type": "group" if group else "private", "sub_type": "normal" if group else "friend"}
        if group:
            frame["group_id"] = int(group)
        self.gateway.peer.send(frame)
        return self.o.until(lambda: self.o.rows("SELECT event_id FROM event_locators WHERE native_id=?", str(mid)))[0][0]

    def ask(self, text, group=False, user=200):
        """One live turn; the scene answers for the model."""
        segments = [{"type": "text", "data": {"text": text}}]
        if group:
            segments.insert(0, {"type": "at", "data": {"qq": "100"}})
        self.studio.event = self.say(segments, CHAT if group else None, user=user)
        self.studio.body, self.studio.answer = self.o.wire(self.http)
        return self.studio.execution()

    def start_send(self, args):
        identity = f"sticker-send-{next(self.calls)}"
        reply(self.studio.answer, calls=[call(identity, "send", args)])
        return identity

    def told(self, identity):
        self.studio.body, self.studio.answer = self.o.wire(self.http)
        said = answer_of(self.studio.body, identity)
        return said.get("data", said)

    def send(self, args):
        return self.told(self.start_send(args))

    def close(self):
        self.studio.close()

    def once(self, text, args, group=False, user=200):
        """A whole turn that sends once and ends."""
        execution = self.ask(text, group, user)
        said = self.send(args)
        self.close()
        return execution, said

    def hold(self, held=True, words=""):
        """The plugin answers no choice, or none whose goal has one of `words`."""
        path = self.folder / "hold-select"
        path.write_text(words, encoding="utf-8") if held else path.unlink(missing_ok=True)

    def asked(self, action, kind="answered"):
        log = self.folder / "observed.jsonl"
        lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [line for line in lines if line["kind"] == kind and line["action"] == action]

    def image(self, execution):
        rows = self.o.rows("SELECT state,error,delivery,operation_id,child FROM social_images WHERE namespace=? "
                           "ORDER BY rowid DESC LIMIT 1", execution)
        return dict(zip(("state", "error", "delivery", "operation", "child"), rows[0])) if rows else None

    def settled(self, execution):
        def done():
            image = self.image(execution)
            return image if image and image["state"] not in ("pending", "chosen", "sending") else None
        return self.o.until(done)

    def receipts(self, execution):
        """The platform's own answers for the picture's send."""
        return self.o.rows("SELECT r.state FROM social_images i JOIN social_parts p ON p.namespace=i.namespace "
                           "AND p.operation_id=i.delivery JOIN social_part_receipts r ON r.namespace=p.namespace "
                           "AND r.child=p.child WHERE i.namespace=?", execution)

    def paid(self, vision=None):
        """All paid requests, or only those to describe a picture, or only the others."""
        only = "" if vision is None else f" WHERE (coalesce(r.route_task,'')='vision')={int(vision)}"
        return self.o.rows("SELECT count(*) FROM model_attempts t JOIN model_requests r ON r.id=t.logical" + only)[0][0]


def sticker(name, **marks):
    return {"type": "image", "data": {"file": name, **marks}}


def wire(content, **where):
    return {**where, "message": [{"type": "image", "data": {
        "file": "base64://" + base64.b64encode(content).decode(), "sub_type": 1}}]}


def collecting(ctx, stage):
    """What a platform marks as a sticker is kept once; nothing else is, and no model is asked."""
    o, gateway = stage.o, stage.gateway
    red, green = picture(RED), picture(GREEN)
    stage.pictures.update({"st-happy": red, "st-native": green, "plain": picture(BLUE), "st-again": red})

    def sources(event):
        return o.rows("SELECT slot,platform,summary,state FROM sticker_sources WHERE event=? ORDER BY slot", event)

    def collected(event):
        return o.until(lambda: (rows := sources(event)) and all(r[3] != "queued" for r in rows) and rows)

    def stored(event):
        return json.loads(o.rows("SELECT envelope FROM events WHERE id=?", event)[0][0])["segments"]

    before = stage.paid()
    marked = stage.say([sticker("st-happy", sub_type=1, summary="[开心]")], QUIET)
    native = stage.say([sticker("st-native", emoji_id="native")], QUIET)
    for index, (event, summary, how) in enumerate(((marked, "[开心]", "its sub_type"), (native, "", "its emoji"))):
        kept = f"a QQ image marked by {how} is received as a sticker"
        ctx.equal(kept, collected(event), [(0, "qq", summary, "collected")])
        historical = f"the stored message marked by {how} still says it is a sticker"
        ctx.equal(historical, stored(event)[0].get("sticker"), {"summary": summary} if summary else {})
        ctx.witness(f"{PLATFORMS}test_qq_sticker_metadata_survives_original_event_projection[metadata{index}]",
                    kept, historical)
    ordinary = stage.say([{"type": "face", "data": {"id": "1"}}, sticker("plain", sub_type=0)], QUIET)
    time.sleep(1.2)
    nothing = "an ordinary image and a built-in face are no stickers"
    ctx.equal(nothing, (sources(ordinary), len(o.rows("SELECT 1 FROM media_sources WHERE event=?", ordinary)),
                        [s for s in stored(ordinary) if "sticker" in s]), ([], 1, []))
    ctx.witness(PLATFORMS + "test_qq_ordinary_image_and_builtin_face_do_not_invent_sticker_files", nothing)
    files = sorted(path.name for path in (stage.studio.workspace / "stickers/qq/files").iterdir())
    ctx.equal("the collection holds the originals byte for byte and nothing else", files,
              sorted(hashlib.sha256(data).hexdigest() + ".png" for data in (red, green)))
    handed = len(stage.asked("collect"))
    again = stage.say([sticker("st-again", sub_type=1, summary="[另一句]")], QUIET)
    ctx.equal("the same sticker sent again is known and not copied again",
              (collected(again)[0][3], len(stage.asked("collect"))), ("collected", handed))
    ctx.equal("collecting stickers asks no model", (stage.paid(), stage.http.wires.empty()), (before, True))
    ctx.equal("collecting stickers says nothing in the chat", gateway.sent, [])
    return marked


def illustrating(ctx, stage):
    """The text goes at once; the picture follows alone, once, under its own receipt."""
    o, gateway, red = stage.o, stage.gateway, picture(RED)
    stage.studio.file("/workspace/plain.png").write_bytes(picture(BLUE))
    encoded = "base64://" + base64.b64encode(picture(BLUE)).decode()

    stage.hold()
    execution = stage.ask("配个表情")
    said = stage.send(HAPPY)
    at_once = "a send returns with its text delivered while its sticker is still being chosen"
    ctx.equal(at_once, (said.get("status"), said.get("delivered_text"), said.get("sticker"), gateway.texts(),
                        gateway.images()), ("succeeded", "正文先到", {"status": "accepted"}, ["正文先到"], []))
    stage.close()
    ended = "the turn ends without waiting for its sticker"
    ctx.equal(ended, (stage.image(execution)["state"], stage.http.wires.empty()), ("pending", True))
    before = stage.paid()
    stage.hold(False)
    image = stage.settled(execution)
    followed = "the sticker follows as one message of its own"
    ctx.equal(followed, (image["state"], len(gateway.sent), stage.receipts(execution)), ("confirmed", 2, [("confirmed",)]))
    small = "a private sticker reaches QQ as a small sticker and nothing more"
    ctx.equal(small, gateway.sent[-1], ("send_private_msg", wire(red, user_id=200)))
    ctx.equal("choosing and sending a sticker asks no model", (stage.paid(), stage.http.wires.empty()), (before, True))
    ctx.witness(SOCIAL + "test_real_agent_finishes_work_without_waiting_for_illustration[\\u6b63\\u6587\\u5148\\u5230-False]",
                at_once, ended, followed)
    ctx.witness(ORDINARY + "test_ordinary_main_admits_and_delivers_without_registering_a_work[\\u6b63\\u6587\\u5148\\u53d1]",
                at_once, followed)

    # The same operation again, as a restart or a second caller would ask it.
    for _ in range(2):
        o.op("social", "deliver", execution, image["operation"], o.actor)
    time.sleep(0.8)
    ctx.equal("asking for a delivered send again sends neither text nor sticker", len(gateway.sent), 2)

    stage.ask("刚才发了什么")
    reply(stage.studio.answer, calls=[call("read-sent", "read_chat", {})])
    stage.studio.body, stage.studio.answer = o.wire(stage.http)
    history = json.dumps(answer_of(stage.studio.body, "read-sent"), ensure_ascii=False)
    named = "Yuki's history names the sticker she sent by its tags"
    ctx.check(named, "[表情: [开心]]" in history)
    ctx.witness(SOCIAL + "test_text_returns_while_selection_never_finishes", at_once, followed, named)

    def plain_and_file(where):
        stage.send({"file": {"path": "/workspace/plain.png"}})
        plain = gateway.sent[-1]
        stage.send({"file": {"path": "/workspace/plain.png"}, "as_file": True})
        ctx.equal(f"an ordinary {where} picture is no sticker", plain[1]["message"],
                  [{"type": "image", "data": {"file": encoded}}])
        return gateway.sent[-1]

    action, params = plain_and_file("private")
    filed = "a private picture sent as a file is one file segment"
    ctx.equal(filed, (action, [s["type"] for s in params["message"]], params["message"][0]["data"]["name"]),
              ("send_private_msg", ["file"], "plain.png"))
    stage.close()
    ctx.witness(SOCIAL + "test_qq_library_sticker_reaches_native_small_sticker_payload_only[True]",
                small, "an ordinary private picture is no sticker", filed, named)

    execution, _ = stage.once("群里配个表情", HAPPY, group=True)
    stage.settled(execution)
    grouped = "a group sticker reaches QQ as a small sticker and nothing more"
    ctx.equal(grouped, gateway.sent[-2:], [
        ("send_group_msg", {"group_id": 820, "message": [{"type": "text", "data": {"text": "正文先到"}}]}),
        ("send_group_msg", wire(red, group_id=820))])
    stage.ask("群里发图片", group=True)
    action, params = plain_and_file("group")
    uploaded = "a group picture sent as a file is an upload"
    ctx.equal(uploaded, (action, params["name"]), ("upload_group_file", "plain.png"))
    stage.close()
    ctx.witness(SOCIAL + "test_qq_library_sticker_reaches_native_small_sticker_payload_only[False]",
                grouped, "an ordinary group picture is no sticker", uploaded, named)

    # A sticker alone: accepted, with no text to pretend about.
    stage.hold()
    sent, chosen = len(gateway.sent), len(stage.asked("select"))
    alone = {"sticker": {"goal": "开心" * 800, "emotion": "高兴" * 200}}
    execution, said = stage.once("只发表情", alone)
    accepted = "a sticker alone is accepted and nothing is sent for it yet"
    ctx.equal(accepted, (said.get("sticker"), "delivered_text" in said, len(gateway.sent) - sent),
              ({"status": "accepted"}, False, 0))
    operation = stage.image(execution)["operation"]
    o.op("social", "deliver", execution, operation, o.actor)
    o.svc.command("operator", "effect", "intent", execution, operation, o.actor, "external", "send",
                  json.dumps({"sticker": {"goal": "另一张"}}), accepted=False,
                  name="another sticker under the same operation is refused")
    stage.hold(False)
    image = stage.settled(execution)
    single = "a sticker alone is chosen once and is one message"
    ctx.equal(single, (image["state"], len(gateway.sent) - sent, len(stage.asked("select")) - chosen),
              ("confirmed", 1, 1))
    ctx.witness(SOCIAL + "test_pure_illustration_is_accepted_without_fake_text_receipt", accepted, single,
                "another sticker under the same operation is refused")
    ctx.witness(SOCIAL + "test_real_agent_finishes_work_without_waiting_for_illustration[-False]", accepted, single)
    ctx.witness(ORDINARY + "test_ordinary_main_admits_and_delivers_without_registering_a_work[]", accepted, single,
                "choosing and sending a sticker asks no model")

    # A quote and an @ without words are the text's own message.
    sent = len(gateway.sent)
    event = stage.say([{"type": "text", "data": {"text": "大家好"}}], QUIET)
    execution = stage.ask("回我一张", group=True)
    quoted = stage.last
    stage.send({"text": "@Alice", "sticker": {"goal": "开心"}, "reply_to": stage.studio.event})
    stage.close()
    stage.settled(execution)
    frames = [params["message"] for _, params in gateway.sent[sent:]]
    mention = "a quote and an @ go first, and the sticker follows alone"
    ctx.equal(mention, ([[s["type"] for s in f if s["type"] != "text" or s["data"]["text"].strip()] for f in frames],
                        frames[0][0]["data"]["id"]), ([["reply", "at"], ["image"]], str(quoted)))
    ctx.check("the group Yuki only reads gets no answer", event and all(
        params.get("group_id") != int(QUIET) for _, params in gateway.sent))
    ctx.witness(RECOVERY + "test_pure_illustration_keeps_internal_reply_and_mention_without_foreground_probe", mention)
    ctx.witness(SOCIAL + "test_real_agent_finishes_work_without_waiting_for_illustration[-True]", mention, ended)


def outcomes(ctx, stage):
    """An empty choice, a failed or lost text, a lost picture, and several senders at once."""
    o, gateway = stage.o, stage.gateway
    execution, said = stage.once("没有这种表情", {"text": "只有正文", "sticker": {"goal": "难过"}})
    image = stage.settled(execution)
    empty = "no fitting sticker leaves the text sent and says so"
    ctx.equal(empty, (said.get("status"), image["state"], image["error"], stage.receipts(execution)),
              ("succeeded", "failed", "emoji_no_candidate", []))
    ctx.witness(SOCIAL + "test_empty_library_does_not_block_text", empty)

    chosen, sent = len(stage.asked("select", "asked")), len(gateway.sent)
    for lines, split in (("一句话", False), ("第一句\n第二句", True)):
        execution, _ = stage.once("只要文字", {"text": lines})
        time.sleep(0.6)
        plain = f"a plain text of {1 + split} message{'s' if split else ''} never asks for a sticker"
        ctx.equal(plain, (stage.image(execution), len(stage.asked("select", "asked")) - chosen,
                          len(gateway.sent) - sent), (None, 0, 1 + split))
        sent = len(gateway.sent)
        ctx.witness(f"{ADMISSION}test_plain_text_never_wakes_optional_illustration_queue[{split}]", plain)

    refused = {"status": "failed", "retcode": 1200, "data": {}}
    for uncertain, answer in ((False, refused), (True, {"data": {}})):
        gateway.fate = lambda params, answer=answer: {} if pictured(params) else answer
        sent = len(gateway.images())
        execution, _ = stage.once("正文发不出去", {"text": "第一句\n第二句", "sticker": {"goal": "开心"}})
        image = stage.settled(execution)
        states = [r[0] for r in o.rows("SELECT state FROM social_parts WHERE namespace=? AND operation_id=? ORDER BY ordinal",
                                       execution, image["operation"])]
        name = f"a text whose outcome is {'unknown' if uncertain else 'failed'} does not take its sticker with it"
        ctx.equal(name, (states[0], image["state"], len(gateway.images()) - sent),
                  ("unknown" if uncertain else "failed", "confirmed", 1))
        ctx.witness(f"{ADMISSION}test_text_failure_ends_its_dispatch_without_requiring_success_for_image[{uncertain}]",
                    name)
    gateway.fate = lambda params: {"data": {}} if pictured(params) else {}
    execution, _ = stage.once("回执丢了", HAPPY)
    lost = stage.settled(execution)
    sent = len(gateway.sent)
    o.op("social", "deliver", execution, lost["delivery"], o.actor)
    time.sleep(0.8)
    ctx.equal("a sticker whose receipt is lost stays unknown and is not sent again",
              (lost["state"], stage.receipts(execution), len(gateway.sent) - sent), ("unknown", [("unknown",)], 0))
    gateway.fate = lambda params: None if pictured(params) else {}
    execution, _ = stage.once("回执迟到", HAPPY)
    waited = stage.settled(execution)["state"]
    sent = len(gateway.sent)
    gateway.release()
    o.until(lambda: stage.image(execution)["state"] == "confirmed")
    image = stage.image(execution)
    ctx.equal("a receipt that comes after its sticker was given up as unknown settles the sticker, and nothing is sent again",
              (waited, o.rows("SELECT state FROM operations WHERE namespace=? AND operation_id IN(?,?)", execution,
                              image["child"], image["delivery"]), len(gateway.sent) - sent),
              ("unknown", [("confirmed",)] * 2, 0))

    # Four callers of one operation.
    execution = stage.ask("一起发")
    o.op("effect", "intent", execution, "together", o.actor, "external", "send", json.dumps(HAPPY, ensure_ascii=False),
         name="record the send four callers deliver")
    sent, chosen = len(gateway.sent), len(stage.asked("select"))
    with ThreadPoolExecutor(4) as pool:
        # The first to come sends; the others read where it is.
        jobs = [pool.submit(subprocess.run, [*o.svc.checked_argv(), "operator", "social", "deliver", execution,
                                             "together", o.actor], capture_output=True, timeout=20) for _ in range(4)]
        ctx.check("every one of four callers is answered", all(job.result().returncode == 0 for job in jobs))
    image = stage.settled(execution)
    o.op("social", "deliver", execution, "together", o.actor)
    time.sleep(0.5)
    together = "four callers of one send give one text and one sticker"
    ctx.equal(together, (image["state"], len(gateway.sent) - sent, len(stage.asked("select")) - chosen,
                         o.rows("SELECT count(*) FROM social_images WHERE namespace=?", execution)),
              ("confirmed", 2, 1, [(1,)]))
    ctx.witness(SOCIAL + "test_original_replay_and_concurrent_acceptance_send_once", together,
                "every one of four callers is answered")
    stage.close()

    # A sticker still at the gateway, or still being chosen, holds up no other.
    gateway.fate = lambda params: None if pictured(params) else {}
    slow, _ = stage.once("慢的", HAPPY)
    o.until(lambda: gateway.held)
    gateway.fate = None
    fast, _ = stage.once("快的", {"text": "第二条正文", "sticker": {"goal": "开心"}})
    passed = "a sticker the gateway has not answered for holds up no other"
    ctx.equal(passed, (stage.settled(fast)["state"], stage.image(slow)["state"]), ("confirmed", "sending"))
    o.op("model", "cancel", slow, name="cancel the turn whose sticker is at the gateway")
    gateway.release()
    late = "a cancellation after the sticker left does not undo its receipt"
    ctx.equal(late, (stage.settled(slow)["state"], stage.receipts(slow)), ("confirmed", [("confirmed",)]))
    ctx.witness(RECOVERY + "test_slow_illustration_does_not_block_another_intent[network]", passed, late)
    ctx.witness(SOCIAL + "test_cancellation_after_claim_preserves_confirmed_image", late)


def revoking(ctx, stage):
    """What takes back the authority of the turn stops a sticker that has not left; the text stays sent."""
    o, gateway = stage.o, stage.gateway

    def stopped(what, revoke, error):
        stage.hold()
        execution, said = stage.once("配图 " + what, HAPPY)
        images = len(gateway.images())
        revoke(execution)
        stage.hold(False)
        image = stage.settled(execution)
        name = f"a sticker is not sent after {what}"
        operation = said["operation_id"]
        ctx.equal(name, (image["state"], image["error"], len(gateway.images()) - images,
                         o.rows("SELECT state FROM social_parts WHERE namespace=? AND operation_id=?", execution, operation)),
                  ("failed" if error else "erased", error, 0, [("confirmed",)]))
        return name

    def fresh(_execution):
        event = stage.say([{"type": "text", "data": {"text": "/ai new"}}])
        o.until(lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", event))

    name = stopped("a new conversation", fresh, "emoji_source_obsolete")
    ctx.witness(SOCIAL + "test_completed_work_releases_lease_but_real_revocation_stops_image[generation]", name)
    name = stopped("its turn is cancelled", lambda execution: o.op("model", "cancel", execution, name="cancel a finished turn"),
                   "emoji_source_cancelled")
    ctx.witness(SOCIAL + "test_completed_work_releases_lease_but_real_revocation_stops_image[scope_cancel]", name)
    name = stopped("its message is erased", lambda _: o.op(
        "privacy", "erase", "sticker-request", o.actor, json.dumps([stage.studio.event]), name="erase the asking message"), None)
    ctx.witness(SOCIAL + "test_deferred_effect_keeps_real_actor_source_and_presence[event_removed]", name)
    name = stopped("its person is disabled", lambda _: o.op("person", "set-enabled", o.actor, "false"), "permission_denied")
    ctx.witness(SOCIAL + "test_deferred_effect_keeps_real_actor_source_and_presence[person_disabled]", name)
    o.op("person", "set-enabled", o.actor, "true")

    # Chosen, with its text still at the gateway: the cancellation is seen before the picture is sent.
    gateway.fate = lambda params: None
    images = len(gateway.images())
    execution = stage.ask("选好了再取消")
    stage.start_send(HAPPY)
    o.until(lambda: gateway.held and (stage.image(execution) or {}).get("state") == "chosen")
    o.op("model", "cancel", execution, name="cancel the turn whose sticker is chosen")
    gateway.release()
    image = stage.settled(execution)
    rechecked = "a cancellation between the choice and the send is seen"
    ctx.equal(rechecked, (image["state"], image["error"], image["delivery"], len(gateway.images()) - images),
              ("failed", "emoji_source_cancelled", None, 0))
    ctx.witness(SOCIAL + "test_cancellation_between_selection_and_claim_is_rechecked", rechecked)


def restarts(ctx, stage, source):
    """An owner killed at each step: one choice, one picture at most, and no sticker twice."""
    o, http = stage.o, stage.http

    def finish(execution):
        """The turn a kill cut goes on after the restart; the model has nothing more to say."""
        def over():
            if not http.wires.empty():
                _, answer = o.wire(http)
                reply(answer, "done")
            return o.rows("SELECT 1 FROM executions WHERE id=? AND state NOT IN('pending','running')", execution)
        o.until(over)

    # Killed while the plugin was choosing.
    stage.hold()
    with stage.killed() as gateway:
        first, _ = stage.once("选图时断电", HAPPY)
        o.until(lambda: stage.asked("select", "asked") and stage.image(first)["state"] == "pending")
        ctx.equal("nothing but the text left before the kill", (len(gateway.sent), gateway.images()), (1, []))
        chosen = len(stage.asked("select"))
    time.sleep(0.5)  # the plugin went with its owner, its choice never made
    stage.hold(False)

    # Killed after the choice, with the text unanswered.
    with stage.killed() as gateway:
        resumed = "a sticker not yet chosen at a kill is chosen and sent once after it"
        ctx.equal(resumed, (stage.settled(first)["state"], len(gateway.sent), len(stage.asked("select")) - chosen),
                  ("confirmed", 1, 1))
        ctx.witness(SOCIAL + "test_restart_recovers_original_selection_input[False]", resumed)
        gateway.fate = lambda params: None
        second = stage.ask("选好后断电")
        stage.start_send(HAPPY)
        o.until(lambda: gateway.held and (stage.image(second) or {}).get("state") == "chosen")
        chosen = len(stage.asked("select", "asked"))

    # Killed with the picture at the gateway.
    with stage.killed() as gateway:
        kept = "a sticker chosen before a kill is sent as it was chosen, and its text is not sent again"
        ctx.equal(kept, (stage.settled(second)["state"], gateway.texts(), len(gateway.images()),
                         len(stage.asked("select", "asked")) - chosen), ("confirmed", [], 1, 0))
        ctx.witness(SOCIAL + "test_restart_recovers_original_selection_input[True]", kept)
        finish(second)
        gateway.fate = lambda params: None if pictured(params) else {}
        third, _ = stage.once("送达前断电", HAPPY)
        o.until(lambda: gateway.held)
        repeated = stage.last

    # The originals are past their day, and one of their messages is forgotten.
    with closing(sqlite3.connect(stage.studio.data / "core.sqlite")) as db:
        db.execute("UPDATE media_sources SET expires=0 WHERE event IN(SELECT event FROM sticker_sources)")
        db.commit()
    with stage.running() as gateway:
        time.sleep(1.2)
        unknown = "a sticker at the gateway when the owner died stays unknown and is never sent again"
        ctx.equal(unknown, (stage.settled(third)["state"], stage.receipts(third), gateway.sent),
                  ("unknown", [("unknown",)], []))
        ctx.witness(SOCIAL + "test_claimed_unknown_media_is_never_resent_after_restart", unknown)

        files = sorted((stage.studio.workspace / "stickers/qq/files").iterdir())
        rows, handed = o.rows("SELECT count(*) FROM sticker_sources"), len(stage.asked("collect"))
        native = int(o.rows("SELECT native_id FROM event_locators WHERE event_id=?", source)[0][0])
        ctx.check("the message with the sticker is an earlier one", native < repeated)
        same = stage.say([sticker("st-happy", sub_type=1, summary="[开心]")], QUIET, mid=native)
        time.sleep(1.2)
        ctx.equal("a sticker message delivered again after a restart collects nothing twice",
                  (same, o.rows("SELECT count(*) FROM sticker_sources"), len(stage.asked("collect")),
                   sorted((stage.studio.workspace / "stickers/qq/files").iterdir())), (source, rows, handed, files))

        execution, _ = stage.once("过期的原图", HAPPY)
        ctx.equal("a collected sticker is sent after its temporary original expired",
                  (stage.settled(execution)["state"], gateway.sent[-1][1]), ("confirmed", wire(picture(RED), user_id=200)))
        o.op("privacy", "erase", "sticker-source", o.actor, json.dumps([source]), name="erase the message a sticker came in")
        execution, _ = stage.once("忘掉来源以后", HAPPY)
        ctx.equal("forgetting the message takes what it said of the sticker and leaves Yuki's own file",
                  (o.rows("SELECT summary,state FROM sticker_sources WHERE event=?", source),
                   stage.settled(execution)["state"]), ([("", "collected")], "confirmed"))

        text = o.op("host", "stickers")["text"]
        ctx.equal("an administrator reads the collection's size", text, "qq · 2 个表情 · 索引已建立")
        ctx.equal("an administrator rebuilds the index", o.op("host", "stickers", "rebuild", "qq")["text"],
                  "表情索引重建：2 个文件，2 个表情，0 个错误。")

        o.op("host", "enable", "stickers", "false")
        sent = len(gateway.sent)
        _, said = stage.once("没有表情库", HAPPY)
        ctx.equal("without the sticker plugin the text still goes and the sticker says why it cannot",
                  (said.get("status"), said.get("sticker"), len(gateway.sent) - sent),
                  ("succeeded", {"status": "failed", "error": "sticker_library_unavailable"}, 1))
    counts = o.rows("SELECT max(n) FROM (SELECT count(*) AS n FROM social_images i JOIN social_parts p "
                    "ON p.namespace=i.namespace AND p.operation_id=i.delivery GROUP BY i.namespace,i.operation_id)")
    ctx.equal("no request for a sticker ever had more than one platform message", counts, [(1,)])
