"""T3727 and T3729: a message of Yuki's is delivered in a group, and what the model answers after it ends the turn.

The assertions follow upstream's tests/unit/test_provider_native_result_boundaries.py. The model is a local vendor of
the Responses protocol that offers its own search; the group is a local OneBot peer."""

import json
from contextlib import closing

from tests.harness.model_fallback import NATIVE, Vendor, spoken
from tests.harness.model_provider import Live
from tests.harness.model_wire import BOUNDS
from tests.peers.onebot.peer import Peer

KEY = "native-sends-fixture"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))


def answer(*items):
    return {"id": "resp_1", "status": "completed", "output": list(items),
            "usage": {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}}


def function(name, **arguments):
    return {"type": "function_call", "id": "fc-" + name, "call_id": name + "-call", "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False)}


def said(live, qq, vendor, *script):
    """One request in the group: how its turn and its Work ended, what reached the group, and what it cost."""
    vendor.play(*script, 500)
    event = live.o.human("回复我", group=GROUP)
    packet = qq.receive()
    qq.send({"status": "ok", "retcode": 0, "data": {"message_id": 9000 + event}, "echo": packet["echo"]})
    execution, state = live.o.until(lambda: live.o.rows(
        "SELECT id,state FROM executions WHERE source=? AND state IN ('completed','held')", event))[0]
    work = live.o.rows("SELECT n.status,n.summary FROM work_runs r JOIN work_nodes n ON n.id=r.work WHERE r.execution=?",
                       execution)
    ctx = live.ctx
    qq.idle(0.5)
    ctx.equal("one message reaches the group", (packet["action"], qq.held), ("send_group_msg", []))
    tools = [body["tools"] for body in vendor.bodies]
    spent = [(json.loads(row[5] or "{}").get("total"), row[2]) for row in live.attempts(execution)]
    return state, work, json.dumps(packet["params"], ensure_ascii=False), (
        vendor.requests, all(each == tools[0] for each in tools), any(tool["type"] == "web_search" for tool in tools[0]),
        [total for total, _ in spent])


def run(ctx):
    with Vendor(500) as vendor:
        live = Live(ctx, "native-sends")
        with (live.studio.data / "yuki.toml").open("a") as settings:
            settings.write(f'\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n[[qq.bots]]\n'
                           f'self_id="100"\nstage={json.dumps(live.o.bot["assignment"])}\ntoken_env="NATIVE_SENDS_QQ"\n')
        with live.o.svc.running(environment={**live.environment(), "NATIVE_SENDS_QQ": KEY}), \
                closing(Peer(live.o.svc.address, "100", KEY)) as qq:
            live.o.until(lambda: live.o.op("qq", "status", "100")["online"])
            live.serve((vendor, {**spoken("responses"), "capabilities": NATIVE, "search_mode": "native", "max_retries": 3}))
            tail = {"type": "reasoning", "id": "tail-reason", "summary": [], "encrypted_content": "retained-tail"}
            for searched in (False, True):
                for mode in ("disabled", "unfinished"):
                    begun = [answer(function("manage_task", action="start", goal="finish later"))] * (mode == "unfinished")
                    text = "开始查询，稍后给结果。" if searched else "已确认送达的消息"
                    search = {"type": "web_search_call", "id": "tail-native",
                              "status": "failed" if mode == "disabled" else "in_progress",
                              "action": {"type": "search", "query": "unconfirmed"}}
                    state, work, sent, wire = said(live, qq, vendor, *begun, answer(function("send", text=text)),
                                                   answer(tail, *[search] * searched))
                    asked = 2 + len(begun)
                    where = f"{'a Work' if begun else 'a turn without a Work'}, {'a search' if searched else 'no search'} after"
                    name = f"{where}: what was delivered is not sent again, and an empty answer after it buys no request"
                    ctx.equal(name, (text in sent, wire), (True, (asked, True, True, [13] * asked)))
                    ends = f"{where}: it {'fails' if searched else 'ends well'}"
                    ctx.equal(ends, (state, [status for status, _ in work]),
                              ("held" if searched else "completed",
                               (["failed"] if searched else ["completed"]) if begun else []))
                    ctx.witness(f"{BOUNDS}test_confirmed_send_native_empty_tail_stops_without_failure_or_paid_replay"
                                f"[{searched}-{mode}]", name, ends)
            state, work, sent, wire = said(
                live, qq, vendor, answer(function("manage_task", action="start", goal="finish original task"),
                                         function("send", text="已确认交付。")),
                answer({**function("manage_task", action="finish", result="内部结果不外发"), "call_id": "completion"}))
            name = "a Work that sent its answer and is finished then asks for nothing more, and its result is not sent"
            ctx.equal(name, ("已确认交付。" in sent, "内部结果不外发" in sent, wire, state, work),
                      (True, False, (2, True, True, [13, 13]), "completed", [("completed", "内部结果不外发")]))
            ctx.witness(BOUNDS + "test_caller_send_then_complete_result_ends_without_third_request", name)
