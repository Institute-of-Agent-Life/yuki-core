"""How Yuki's own messages read in the history of the conversation they went to: in the order she sent them, and, where a
message elsewhere made her write, naming that message by its ID and nothing of what it said."""

import json
import os
import re
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

RELAY = "tests/integration/test_relay_provenance_e2e.py::"
ORDER = "tests/integration/test_public_send_order_e2e.py::"
QUEUED = "tests/integration/test_queued_trigger_order_e2e.py::"
SECRET = "私聊里的原话不该进群"
GROUPS = {number: json.dumps(["qq", "compact", number], separators=(",", ":")) for number in ("700", "701")}


def exercise(ctx):
    o = Owner(ctx, "own-lines", 66)
    with Recorder() as model:
        o.config(model, "root_tool_calls=40\n", binding=False)
        path = o.svc.data / "yuki.toml"
        path.write_text(path.read_text(encoding="utf-8").replace("root_slots=8\n", "root_slots=30\n")
                        + '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n"701"="open"\n'
                        + '[[qq.bots]]\nself_id="100"\nstage=%s\ntoken_env="OWN_LINES_QQ"\n' % json.dumps(o.bot["assignment"]),
                        encoding="utf-8")
        with o.svc.running(environment={**os.environ, "OWN_LINES_QQ": "own-lines-fixture"}), \
                closing(Peer(o.svc.address, "100", "own-lines-fixture")) as qq:
            o.until(lambda: o.op("qq", "status", "100")["online"])
            lines = Lines(ctx, o, model, qq)
            relayed(lines)
            ordered(lines)
    return {"sent": lines.sent}


class Lines:
    def __init__(self, ctx, o, model, qq):
        self.ctx, self.o, self.model, self.qq, self.sent = ctx, o, model, qq, []

    def turn(self, text, group=None):
        """A message to Yuki: its event, the history Main reads with it, and Main's open request."""
        event = self.o.human(text, group and GROUPS[group])
        wire, q = self.o.wire(self.model)
        return event, self.history(wire), q

    def history(self, wire):
        """The stored messages before the current one: role, event ID, the fields after it, and the text."""
        return [(m["role"], int(event), fields, text) for m in wire["messages"][1:-2] if isinstance(m.get("content"), str)
                for event, fields, text in re.findall(r"^#(\d+)([^>\n]*)>(.*)$", m["content"], re.MULTILINE)]

    def send(self, q, *texts, **more):
        """Main sends these in one answer and QQ takes each. Returns their events and Main's next request."""
        reply(q, calls=[call("send-%d" % (len(self.sent) + n), "send", {"text": text, **more}) for n, text in enumerate(texts)])
        events = []
        for text in texts:
            packet = self.qq.receive()
            locator = str(9100 + len(self.sent))
            self.sent.append((packet["action"], text))
            self.qq.send({"status": "ok", "retcode": 0, "data": {"message_id": int(locator)}, "echo": packet["echo"]})
            events.append(self.o.until(lambda: self.o.rows(
                "SELECT d.event FROM personal_deliveries d JOIN social_outbound s ON s.id=d.outbound WHERE s.locator=?",
                locator))[0][0])
        _, q = self.o.wire(self.model)
        return events, q

    def end(self, q, event):
        reply(q, "NO_REPLY")
        self.o.finished(event)


def relayed(lines):
    ctx, o = lines.ctx, lines.o
    spaces = {}
    for group in GROUPS:
        event, _, q = lines.turn("认识一下", group)
        lines.end(q, event)
        spaces[group] = o.rows("SELECT id FROM contact_spaces WHERE space_key=?", GROUPS[group])[0][0]

    request, _, q = lines.turn(SECRET)
    (to_group,), q = lines.send(q, "主人让我说一声：周六拍照", target={"space_id": spaces["700"]})
    lines.end(q, request)
    asked, history, q = lines.turn("群里有人在吗", "700")
    name = "what a private message made her say in a group names that message, and nothing of it is in the group"
    ctx.equal(name, ([row for row in history if row[1] == to_group], SECRET in str(history)),
              ([("assistant", to_group, "|转达:#%d" % request, "主人让我说一声：周六拍照")], False))

    (own,), q = lines.send(q, "群里直接回")
    (private,), q = lines.send(q, "群里有人找你", target={"person_id": o.actor})
    (other,), q = lines.send(q, "那边的群在问", target={"space_id": spaces["701"]})
    lines.end(q, asked)
    read = {}
    for group in ("700", None, "701"):
        event, history, q = lines.turn("现在呢", group)
        lines.end(q, event)
        read[group] = {row[1]: row[2] for row in history if row[0] == "assistant"}
    name = "an answer in the conversation it was asked in names no other message"
    ctx.equal(name, read["700"][own], "")
    ctx.witness(RELAY + "test_r2_same_conversation_reply_has_no_cause", name)
    name = "what a group message made her write to a person in private names that message"
    ctx.equal(name, read[None], {private: "|转达:#%d" % asked})
    ctx.witness(RELAY + "test_r3_group_to_private_names_the_request_event", name)
    name = "what a group message made her say in another group names that message"
    ctx.equal(name, read["701"], {other: "|转达:#%d" % asked})
    ctx.witness(RELAY + "test_r5_group_to_another_group", name)


def ordered(lines):
    ctx, o = lines.ctx, lines.o

    def later(*events):
        """The next two turns of the group, and what each reads of these messages."""
        shown = []
        for text in ("第二轮", "第三轮"):
            event, history, q = lines.turn(text, "701")
            lines.end(q, event)
            shown.append([(role, event) for role, event, _, _ in history if event in events])
        return shown

    event, _, q = lines.turn("一句一句说", "701")
    sent = []
    for text in ("SEND_a", "SEND_b", "SEND_c"):
        one, q = lines.send(q, text)
        sent += one
    lines.end(q, event)
    name = "messages sent one a round are read in the order they were sent, by every later turn alike"
    ctx.equal(name, (sorted(sent), later(*sent)), (sent, [[("assistant", event) for event in sent]] * 2))
    ctx.witness(ORDER + "test_sends_in_separate_rounds_keep_event_order", name)

    event, _, q = lines.turn("一次说完", "701")
    sent, q = lines.send(q, "BATCH_a", "BATCH_b", "BATCH_c")
    lines.end(q, event)
    name = "messages sent in one answer are read in the order they were sent"
    ctx.equal(name, (sorted(sent), later(*sent)[0]), (sent, [("assistant", event) for event in sent]))
    ctx.witness(ORDER + "test_sends_in_one_response_keep_event_order", name)

    event, _, q = lines.turn("开个任务", "701")
    reply(q, calls=[call("begin", "manage_task", {"action": "start", "goal": "PROJECT_X track"})])
    _, q = o.wire(lines.model)
    sent = []
    for text in ("WORK_a", "WORK_b", "WORK_c"):
        one, q = lines.send(q, text)
        sent += one
    reply(q, calls=[call("hold", "wait", {"for": [{"seconds": 3600}]})])
    o.finished(event)
    name = "messages a Work sent as it started are all read, in order, by every later turn alike"
    ctx.equal(name, (sorted(sent), later(*sent)), (sent, [[("assistant", event) for event in sent]] * 2))
    ctx.witness(ORDER + "test_sends_in_a_work_start_keep_event_order", name)

    event, _, q = lines.turn("再开一个任务", "701")
    reply(q, calls=[call("again", "manage_task", {"action": "start", "goal": "PROJECT_B"})])
    _, q = o.wire(lines.model)
    reply(q, calls=[call("soon", "wait", {"for": [{"seconds": 1}]})])
    o.finished(event)
    _, q = o.wire(lines.model)
    (first,), q = lines.send(q, "SEND_b0")
    reply(q, calls=[call("peek", "read_chat", {})])
    _, q = o.wire(lines.model)
    (second,), q = lines.send(q, "SEND_b1")
    reply(q, calls=[call("rest", "wait", {"for": [{"seconds": 3600}]})])
    o.until(lambda: len(o.rows("SELECT 1 FROM work_waits WHERE state='armed'")) == 2)
    event = o.human("USER_chat", GROUPS["701"])
    wire, q = o.wire(lines.model)
    lines.end(q, event)
    carrying = [(m["role"], [int(n) for n in re.findall(r"^#(\d+)[^>\n]*>", m["content"], re.MULTILINE)])
                for m in wire["messages"][1:-1] if "SEND_b" in str(m.get("content"))]
    name = "messages a resumed Work sent with nothing between them are one message of hers"
    ctx.equal(name, carrying, [("assistant", [first, second])])
    ctx.witness(QUEUED + "test_work_lines_with_nothing_between_keep_their_shape", name)
