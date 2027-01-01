"""What a turn is told of its platform, of a forward and of its own tool results, on the owner of `send_reach`."""

import json
import uuid

from tests.harness.compact import call, reply
from tests.harness.own_lines import GROUPS

ACTIVATION = "tests/unit/test_current_activation_material.py::"
FORWARD = "tests/unit/test_forward_history.py::"
COMPOSITION = "tests/unit/test_main_turn_composition.py::"
PLATFORM = "tests/integration/test_platform_prompt_context.py::"


def exercise(reach):
    telegram(reach)
    forwarded(reach)
    batched(reach)
    paired(reach)
    noted(reach)
    failed(reach)


def private(reach):
    """What a turn is told for itself alone, that the kept history holds."""
    texts = [text for text, in reach.o.rows("SELECT message FROM compact_view_items WHERE message IS NOT NULL")]
    return bool(texts), [word for word in ("短记录：", "当前是群聊。", "dynamic_snapshot", "插件资料：", "tool_call")
                         if any(word in text for text in texts)]


def telegram(reach):
    ctx, o = reach.ctx, reach.o
    bot = o.op("account", "open", "telegram", "compact", "88002", 1, "--start", 1)
    who = str(uuid.uuid4())
    o.op("person", "create", who)
    author = o.op("account", "open", "telegram", "compact", "42", 1, "--person", who, "--start", 1)

    def turn(text):
        event = reach.hears(author, text, "--accept", bot=bot, reply_bot="88002")
        wire, q = o.wire(reach.model)
        reach.end(q, event)
        return event, wire

    def stored(event):
        return o.rows("SELECT q.request_json FROM model_requests q JOIN activations a ON a.id=q.activation"
                      " JOIN executions e ON e.id=a.execution WHERE e.source=?", event)

    event, wire = turn("hello")
    texts = {role: "\n".join(str(m.get("content")) for m in wire["messages"] if (m["role"] == "system") is role)
             for role in (True, False)}
    name = "a Telegram turn has the one system prompt, with her name, and is told its platform outside it"
    ctx.equal(name, ("当前角色的名称是 Yuki" in texts[True], '"platform":"telegram"' in texts[True],
                     '"platform":"telegram"' in texts[False]), (True, False, True))
    before = stored(event)
    _, later = turn("another turn")
    same = "the next turn changes neither that prompt nor the request already sent"
    ctx.equal(same, (len(before), stored(event) == before, later["messages"][0] == wire["messages"][0]), (1, True, True))
    ctx.witness(PLATFORM + "test_telegram_main_has_neutral_static_prompt_and_current_platform", name, same)


def forwarded(reach):
    ctx, o = reach.ctx, reach.o
    event = reach.hears(o.user, "", space=GROUPS["700"], segments=[
        {"type": "text", "text": "hello"}, {"type": "media", "kind": "forward", "reference": "outer"}])
    wire = reach.turn_wire("那份转发呢", "700")
    line, = [m["content"] for m in wire["messages"] if "#%d>hello" % event in str(m.get("content"))
             or "#%d|" % event in str(m.get("content"))]
    name = "a forward in the history is one mark after the message's text, and is not opened"
    ctx.equal(name, (line.count("[含合併轉發]"), "hello\n[含合併轉發]" in line, "outer" in line, reach.quiet()),
              (1, True, False, True))
    ctx.witness(FORWARD + "test_pure_forward_remains_an_unexpanded_ledger_marker", name)


def batched(reach):
    ctx, o = reach.ctx, reach.o
    asked, _, q = reach.turn("看看后续说了什么", "700")
    reply(q, calls=[call("batch-%d" % n, "read_chat", {}) for n in range(2)])
    wire, q = o.wire(reach.model)
    pages = [json.loads(m["content"]) for m in wire["messages"] if m["role"] == "tool"]
    reach.end(q, asked)
    name = "two reads of the history asked for together are each answered, and QQ is asked for nothing"
    ctx.equal(name, ([("ok" in page, bool(page["events"]), bool(page["sources"])) for page in pages], reach.quiet(),
                     reach.model.wires.empty()), ([(False, True, True)] * 2, True, True))
    ctx.witness(FORWARD + "test_same_batch_history_reads_original_ledger_per_call", name)


def paired(reach):
    ctx, o = reach.ctx, reach.o
    asked = o.human("记两条", GROUPS["700"])
    wires = []
    for n in (1, 2):
        wire, q = o.wire(reach.model)
        wires.append(wire)
        reply(q, calls=[call("slot-%d" % n, "set_short_note", {"slot": n, "text": "tool-value-%d" % n}),
                        call("history-%d" % n, "read_chat", {})])
    wire, q = o.wire(reach.model)
    wires.append(wire)
    reach.end(q, asked)
    name = "each request of a turn begins with the whole of the one before it"
    ctx.equal(name, [later["messages"][:len(earlier["messages"])] == earlier["messages"]
                     for earlier, later in zip(wires, wires[1:])], [True, True])
    order = "every call has its result, in the order they were asked, before anything later"
    ctx.equal(order, [([c["id"] for m in wire["messages"] for c in m.get("tool_calls") or ()],
                       [m["tool_call_id"] for m in wire["messages"] if m["role"] == "tool"]) for wire in wires[1:]],
              [(ids, ids) for ids in (["slot-1", "history-1"], ["slot-1", "history-1", "slot-2", "history-2"])])
    kept = "the history keeps the conversation and nothing that only a turn was told"
    ctx.equal(kept, private(reach), (True, []))
    ctx.witness(ACTIVATION + "test_parallel_tool_receipts_stay_before_later_inputs", name, order, kept)


def noted(reach):
    """A short note reads as it is now in each turn, whoever writes, and no turn's note is in the conversation."""
    ctx, o = reach.ctx, reach.o

    def note(slot, text):
        asked, _, q = reach.turn("记一下", "701")
        reply(q, calls=[call("note-%d" % asked, "set_short_note", {"slot": slot, "text": text})])
        _, q = o.wire(reach.model)
        reach.end(q, asked)

    def turn(text, account=o.user):
        event = reach.hears(account, text, "--accept", space=GROUPS["700"])
        wire, q = o.wire(reach.model)
        reach.end(q, event)
        return event, wire["messages"], [m["content"] for m in wire["messages"][1:-2]]

    def view(*events):
        return {row for event in events for row in o.rows(
            "SELECT v.entry,v.generation,v.checkpoint FROM compact_views v JOIN executions e ON e.id=v.execution"
            " WHERE e.source=?", event)}

    note(2, "")
    note(1, "original-snapshot")
    first, asked, old = turn("第一条")
    note(1, "fresh-next-activation")
    second, answered, _ = turn("继续处理")
    before, after = (json.dumps(messages, ensure_ascii=False) for messages in (asked, answered))
    fresh = "each turn is given the short note as it is when the turn begins, and never an earlier one"
    ctx.equal(fresh, ([[word in body for word in ("original-snapshot", "fresh-next-activation")] for body in (before, after)],
                      first != second), ([[True, False], [False, True]], True))
    ctx.witness(COMPOSITION + "test_projection_turn_composes_only_the_selected_context_and_refreshes_state", fresh)
    seen = []
    for n, value in enumerate(("original-snapshot", "new-value", "", "")):
        note(1, value)
        _, messages, _ = turn("继续%d" % n)
        body = "\n".join(str(m.get("content")) for m in messages)
        end = body.index("继续%d" % n)
        seen.append((messages[-1]["content"].endswith("继续%d" % n), body.index("</runtime_context>") < end,
                     [body.count(word) for word in ("original-snapshot", "new-value", "short_state")],
                     bool(value) and body.index(value) < end))
    ctx.equal("a note is told once and before the message, and an emptied one is not told at all", seen,
              [(True, True, [1, 0, 1], True), (True, True, [0, 1, 1], True)] + [(True, True, [0, 0, 0], False)] * 2)

    third, _, frozen = turn("同一人的第二条原输入")
    note(1, "second-person-current")
    _, (other,) = reach.person("71012")
    fourth, messages, latest = turn("另一人的当前要求", other)
    same = "another person's turn reads the conversation exactly as the one before it did, each message once"
    ctx.equal(same, (frozen[:len(old)] == old, latest[:len(frozen)] == frozen,
                     {[m.get("content") for m in messages].count(text) for text in frozen}), (True, True, {1}))
    window = "both turns are in the one window of that conversation"
    ctx.equal(window, (len(view(first, second, third, fourth)), len(view(fourth))), (1, 1))
    kept = "the kept conversation holds neither the note nor the scene of any of these turns"
    texts = "\n".join(text for text, in o.rows("SELECT message FROM compact_view_items WHERE message IS NOT NULL"))
    ctx.equal(kept, (private(reach), [word for word in ("original-snapshot", "new-value", "second-person-current", "short_state")
                                      if word in texts]), ((True, []), []))
    ctx.witness(ACTIVATION + "test_subject_switch_keeps_identical_old_chat_without_scene_or_slots", same, window, kept)
    note(1, "")


def failed(reach):
    """The model refuses the request that follows a send. This turn stays unfinished, so it comes last."""
    ctx, o = reach.ctx, reach.o
    asked, _, q = reach.turn("只发一次", "701")
    reply(q, calls=[call("only-send", "send", {"text": "只发送这一次已确认的结果。"})])
    packet = reach.qq.receive()
    reach.qq.send({"status": "ok", "retcode": 0, "data": {"message_id": 9998}, "echo": packet["echo"]})
    wire, q = o.wire(reach.model)
    receipt = next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == "only-send")
    q.put(({"error": {"message": "synthetic rejection"}}, 0, 401))
    state, = o.until(lambda: o.rows("SELECT state FROM executions WHERE source=? AND state IN('completed','held')", asked))[0]
    name = "a send stays confirmed when the model then refuses the turn"
    ctx.equal(name, (packet["action"], receipt["status"], sorted(receipt), state),
              ("send_group_msg", "succeeded", ["event_id", "operation_id", "status"], "held"))
    # The platform delivers the same message once more.
    o.seq -= 1
    again = o.human("只发一次", GROUPS["701"])
    once = "the same message delivered again asks the model for nothing and sends nothing"
    ctx.equal(once, (again, reach.quiet(), reach.model.wires.empty(),
                     len(o.rows("SELECT 1 FROM executions WHERE source=?", asked))), (asked, True, True, 1))
    kept = "nothing of the failed turn's own material is in the history"
    ctx.equal(kept, private(reach), (True, []))
    ctx.witness(ACTIVATION + "test_actual_http_failure_preserves_send_receipt_without_material_history", name, once, kept)
