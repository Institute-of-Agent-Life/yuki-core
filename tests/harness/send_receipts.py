"""What Main reads of a message it sent: that it arrived and its number, each part's own when there are more, and never the
words again (upstream `social/agent_adapter.py`, `receipt_view`)."""

import json
import os
import re
import uuid
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.harness.compact_rounds import answer
from tests.harness.drawing import base
from tests.harness.model_fallback import READER, Chain, spare, spoken
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

PARTS = ("tests/integration/test_result_receipt_boundaries.py::"
         "test_main_send_preview_keeps_each_real_part_identity_and_status[%s]")
ECHO = ("tests/unit/test_main_agent_send_observation_boundary.py::"
        "test_main_gemini_continues_after_send_without_repeating_its_ledger_echo[%s]")
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
SENT, FOREIGN, INCOMING = "本轮已经发送的真实结果。", "另一个执行刚刚发送的真实消息。", "并发到达的普通群消息。"
QQ = ('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n'
      '[[qq.bots]]\nself_id="100"\nstage=%s\ntoken_env="SEND_RECEIPTS_QQ"\n')
KEY = {"SEND_RECEIPTS_QQ": "send-receipts-fixture"}


def takes(qq, action):
    """The next message QQ is asked to send; what else it is asked meanwhile has no answer here."""
    while (frame := qq.receive())["action"] != action:
        qq.send({"echo": frame.get("echo"), "status": "ok", "retcode": 0, "data": {}})
    return frame


def acked(qq, frame, number):
    qq.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {"message_id": number}})


def connected(o):
    qq = Peer(o.svc.address, "100", KEY["SEND_RECEIPTS_QQ"])
    o.until(lambda: o.op("qq", "status", "100")["online"])
    return qq


def parts(ctx):
    """Two real messages of one send, under a result budget that neither of them would fit."""
    o = Owner(ctx, "send-parts", 63)
    with Recorder() as model:
        o.config(model, "root_tool_calls=40\n", binding=False)
        path = o.svc.data / "yuki.toml"
        path.write_text(path.read_text(encoding="utf-8") + QQ % json.dumps(o.bot["assignment"]), encoding="utf-8")
        limits = {"AGENT_TOOL_RESULT_MAX_CHARACTERS": "1400", "REPLY_HARD_MAX_MESSAGES": "2"}
        with o.svc.running(environment={**os.environ, **KEY, **limits}):
            for lost in (False, True):
                with closing(connected(o)) as qq:
                    event = o.human("分两段发出去")
                    _, q = o.wire(model)
                    reply(q, calls=[call(f"accept-{lost}", "manage_task", {"action": "start", "goal": "original parts"})])
                    _, q = o.wire(model)
                    key = f"original-send-{lost}"
                    reply(q, calls=[call(key, "send", {"text": "FIRST " + "a" * 1500 + "\nSECOND " + "b" * 1500})])
                    first = takes(qq, "send_private_msg")
                    acked(qq, first, 9701 + 10 * lost)
                    second = takes(qq, "send_private_msg")
                    if not lost:
                        acked(qq, second, 9702)
                    else:
                        qq.close()
                    wire, q = o.wire(model)
                    raw, = [m["content"] for m in wire["messages"] if m.get("tool_call_id") == key]
                    reply(q, calls=[call(f"finish-{lost}", "manage_task", {"action": "finish", "result": "checked"})])
                    o.until(lambda: o.rows("SELECT 1 FROM work_nodes w JOIN executions x ON x.id=w.owner_execution"
                                           " WHERE x.source=? AND w.status='completed'", event))
                view = json.loads(raw)
                stored = o.rows("SELECT CASE p.state WHEN 'confirmed' THEN 'succeeded' ELSE p.state END,d.event,p.child"
                                " FROM social_parts p JOIN model_tool_intents i ON i.execution=p.namespace AND i.operation_id=p.operation_id"
                                " LEFT JOIN social_outbound a ON a.namespace=p.namespace AND a.child=p.child"
                                " LEFT JOIN personal_deliveries d ON d.outbound=a.id WHERE i.call_id=? ORDER BY p.ordinal", key)
                each = ("a send whose second message is lost" if lost else "a send of two messages") + (
                    " is read by its parts, each with what became of it and its own number")
                ctx.equal(each, ([(p["status"], p.get("event_id"), p["operation_id"], p["kind"]) for p in view["parts"]],
                                 [status for status, _, _ in stored], [bool(event) for _, event, _ in stored]),
                          ([(status, event, child, "text") for status, event, child in stored],
                           ["succeeded", "unknown" if lost else "succeeded"], [True, not lost]))
                whole = ("lost" if lost else "sent") + ": the receipt is whole in a budget its words would not fit, and has none of them"
                ctx.equal(whole, ("truncated" in view, "FIRST" in raw, "SECOND" in raw, len(raw) <= 1400,
                                  ["".join(s["data"].get("text", "") for s in f["params"]["message"])[:7] for f in (first, second)]),
                          (False, False, False, True, ["FIRST a", "SECOND "]))
                names = [each, whole]
                if lost:
                    names.append("a send with a message that may have arrived is unknown, and says how to look it up")
                    ctx.equal(names[-1], (view["ok"], view["status"], "operation_id" in view["message"], "read_chat" in view["message"]),
                              (False, "unknown", True, True))
                ctx.witness(PARTS % lost, *names)


class Scene:
    """One group and a second person, before a model of the Gemini protocol."""

    def __init__(self, ctx, o, model, qq):
        self.ctx, self.o, self.model, self.qq, self.number = ctx, o, model, qq, 9800
        self.other = str(uuid.uuid4())
        o.op("person", "create", self.other)
        self.account = o.op("account", "open", "qq", "compact", "9966001", 1, "--person", self.other, "--start", 1)

    def asked(self):
        _, raw, q = self.model.wires.get(timeout=25)
        return json.loads(raw), q

    def says(self, text, account, *flags, group=False):
        self.o.seq += 1
        at = 100 * self.o.seq
        frame = {"source": "receipts-%d" % self.o.seq, "account": account["account"], "bot_stage": self.o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": at, "observed": at, "segments": [{"type": "text", "text": text}]}
        if group:
            frame["space"] = GROUP
        return self.o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *flags)["event"]

    def arrives(self, frame):
        self.number += 1
        acked(self.qq, frame, self.number)
        return self.o.until(lambda: self.o.rows(
            "SELECT d.event FROM personal_deliveries d JOIN social_outbound s ON s.id=d.outbound WHERE s.locator=?",
            str(self.number)))[0][0]


def ends(q):
    q.put((answer("gemini", 9, "内部结束，不再发送。"), 0))


def calling(q, *calls):
    """The model answers with these calls, as Gemini sends them: the parts it is to be given back unchanged."""
    made = [answer("gemini", 1, call=one)["candidates"][0]["content"]["parts"][0] for one in calls]
    q.put(({"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": made}}]}, 0))
    return made


def held(body, key):
    return [part[key] for item in body["contents"] for part in item["parts"] if key in part]


def plain(item):
    return "\n".join(part.get("text", "") for part in item["parts"])


def continued(s, case):
    """A message is sent, others are said behind it, and the model is asked again.

    The second call of the turn holds its next request until those others have been said."""
    ctx, o = s.ctx, s.o
    event = s.says("请说一声 " + case, o.user, "--accept", group=True)
    _, q = s.asked()
    text = SENT + case
    calls = [("send", {"text": text}, "boundary-" + case)]
    if case != "none":
        calls.append(("send", {"text": "稍等", "target": {"person_id": s.other}}, "slow-" + case))
    made = calling(q, *calls)
    own, foreign, incoming = s.arrives(takes(s.qq, "send_group_msg")), None, None
    if case != "none":
        slow = takes(s.qq, "send_private_msg")
        asks = s.says("去群里说一声 " + case, s.account, "--accept")
        _, other = s.asked()
        space, = o.rows("SELECT id FROM contact_spaces WHERE space_key=?", GROUP)[0]
        calling(other, ("send", {"text": FOREIGN + case, "target": {"space_id": space}}, "foreign-" + case))
        foreign = s.arrives(takes(s.qq, "send_group_msg"))
        _, other = s.asked()
        ends(other)
        o.finished(asks)
        if case == "outbound_and_inbound":
            incoming = s.says(INCOMING + case, o.user, group=True)
        s.arrives(slow)
    body, q = s.asked()
    ends(q)
    o.finished(event)
    contents = body["contents"]
    answers = {r["id"]: json.dumps(r["response"], ensure_ascii=False) for r in held(body, "functionResponse")}
    receipt = answers["boundary-" + case]
    kept = case + ": the model goes on from its own call and a receipt that names the message and repeats nothing of it"
    ctx.equal(kept, ([part for item in contents for part in item["parts"] if "functionCall" in part], sorted(answers),
                     "succeeded" in receipt, re.findall(r'event_id\W+(\d+)', receipt), SENT in receipt,
                     any(text in plain(item) for item in contents), contents[-1]["role"]),
              (made, sorted(key for _, _, key in calls), True, [str(own)], False, False, "user"))
    names = [kept]
    if foreign:
        lines = [(item["role"], plain(item)) for item in contents if FOREIGN + case in plain(item)]
        names.append(case + ": what another turn of hers wrote there meanwhile is read once, as said by her")
        ctx.equal(names[-1], ([role for role, _ in lines], [words.count(FOREIGN + case) for _, words in lines],
                              f"#{foreign}" in lines[0][1], "presence:" + o.bot["assignment"] in lines[0][1]),
                  (["user"], [1], True, True))
        names.append(case + ": what was said there meanwhile is read too, where anything was")
        ctx.equal(names[-1], any(INCOMING + case in plain(item) for item in contents), bool(incoming))
    later = s.says("随后继续这段聊天 " + case, o.user, "--accept", group=True)
    body, q = s.asked()
    ends(q)
    o.finished(later)
    marks = [text, *([FOREIGN + case] if foreign else []), *([INCOMING + case] if incoming else [])]
    whole = [(item["role"], plain(item)) for item in body["contents"]]
    order = case + ": the next turn reads each line once, in the order they were said, and hers as hers"
    ctx.equal(order, ([[role for role, words in whole for _ in range(words.count(mark))] for mark in marks],
                      sorted(marks, key="\n".join(words for _, words in whole).find)),
              ([["model"]] * (2 if foreign else 1) + [["user"]] * bool(incoming), marks))
    once = case + ": it was sent once"
    ctx.equal(once, o.rows("SELECT count(*) FROM social_outbound WHERE instr(body,?)", text), [(1,)])
    ctx.witness(ECHO % case, *names, order, once)


def echoes(ctx):
    chain = Chain(ctx, "send-echo")
    o = chain.o
    settings = o.svc.data / "yuki.toml"
    settings.write_text(settings.read_text(encoding="utf-8") + QQ % json.dumps(o.bot["assignment"]), encoding="utf-8")
    with Recorder() as model:
        chain.write({"head": spare(base(model), "head", **spoken("gemini"))})
        with o.svc.running(environment={**os.environ, **KEY, "FALLBACK_READER": READER}), closing(connected(o)) as qq:
            s = Scene(ctx, o, model, qq)
            first = s.says("在吗", s.account, "--accept")
            _, q = s.asked()
            ends(q)
            o.finished(first)
            for case in ("none", "outbound_and_inbound", "outbound_only"):
                continued(s, case)


def exercise(ctx):
    parts(ctx)
    echoes(ctx)
    return {"sent": "each part by its own number"}
