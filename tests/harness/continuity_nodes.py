"""Upstream's scenes of a private request that goes on for many steps, is spoken into, and is looked back on later."""
import json
import queue
import re
import time

from tests.harness.compact_rounds import Rounds, answer, kinds

FILE = "tests/integration/test_execution_continuity_e2e.py::"
REFUSED = "有新消息到了，这次没有执行；先处理新消息，仍然需要时再调用。"


def facts(body):
    """What the last runtime context of a request says, its parts laid together."""
    said = [message["content"] for message in body["messages"] if "<runtime_context>\n" in str(message["content"])][-1]
    state = json.loads(said.split("<runtime_context>\n", 1)[1].split("\n</runtime_context>", 1)[0])
    return {key: value for part in state.get("materials", [state]) for key, value in part.items()}


def results(body):
    return {message["tool_call_id"]: json.loads(message["content"]) for message in body["messages"]
            if message.get("role") == "tool"}


def tools(steps):
    return {step.get("tool") for step in steps}


def script(*steps):
    """A model that gives these answers in turn. A text ends the turn, a tuple is a call, a list is a batch of them."""
    left = iter(steps)

    def respond(body, kind):
        step = next(left)
        return (step, None) if isinstance(step, str) else ("", step)
    return respond


def note(text, call):
    return "set_short_note", {"slot": 1, "text": text}, call


def send(text, call):
    return "send", {"text": text}, call


def ending(r, source):
    """What the trace says of the end of the turn that this message began."""
    turn, = r.d.rows("SELECT x.id FROM executions x JOIN events e ON e.id=x.source WHERE e.source_key=?", source)[0]
    end, = [item["payload"]["data"]["result"] for item in trace(r, turn) if item["kind"] == "turn_end"]
    return end


def new_works(r, before):
    return [row for row in r.d.rows("SELECT w.id,w.goal,w.status,a.admission,e.source_key FROM work_nodes w "
                                    "LEFT JOIN work_accept_sources a ON a.work=w.id LEFT JOIN events e ON e.id=a.event "
                                    "ORDER BY w.rowid") if row[0] not in before]


def known(r):
    return {row[0] for row in r.d.rows("SELECT id FROM work_nodes")}


def owned(r, work):
    """The requests a Work was charged for, and its calls: each with its owner, its request and its state."""
    count = r.d.rows("SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation "
                     "JOIN work_runs w ON w.execution=a.execution WHERE w.work=?", work)[0][0]
    return count, r.d.rows("SELECT i.call_id,i.logical,o.state FROM work_runs w JOIN model_tool_intents i "
                           "ON i.execution=w.execution JOIN operations o ON o.namespace=i.execution "
                           "AND o.operation_id=i.operation_id WHERE w.work=? ORDER BY i.rowid", work)


class Hand:
    """The model answered by hand, for a turn that is spoken into while it runs."""

    def __init__(self, r):
        self.r, self.bodies = r, []

    def ask(self):
        raw, self.reply = self.r.model.receive()
        self.bodies.append(json.loads(raw))
        self.r.calls += 1
        return self.bodies[-1]

    def tell(self, text="", call=None):
        self.reply.put((answer("chat", self.r.calls, text, call), 0))

    def over(self, key):
        self.r.d.until(lambda: self.r.d.rows("SELECT 1 FROM events e JOIN main_inputs i ON i.event=e.id "
                                             "JOIN executions x ON x.id=i.execution WHERE e.source_key=? "
                                             "AND x.state='completed'", key))


def ordinary_ownership(ctx, r, turn, work, scope):
    owner = f"{scope}: each request after the first is recorded under the admitted Work"
    owners = []
    for item in turn:
        (original,), = r.d.rows("SELECT original_work_id FROM model_requests WHERE id=?", item["logical"])
        owners.append(original)
    ctx.equal(owner, owners, [None] + [work] * (len(turn) - 1))
    visible = f"{scope}: Main keeps the initial activation without a Work ID or goal"
    states = [facts(item["body"]) for item in turn]
    ctx.equal(visible, [(state["state"], state["state_scope"], "work_id" in state, "goal" in state)
                        for state in states], [("no_active_work", "current_activation", False, False)] * len(turn))
    return owner, visible


def incident(ctx, r):
    before, said = known(r), len(r.sent)
    steps = [note(f"step-{n}", f"s{n}") for n in range(1, 31)]
    turn = r.turn("把那份报告放到这个电脑里", script(*steps, send("报告已经传到电脑上了", "deliver"), "执行完成"))
    (work, *admitted), = new_works(r, before)
    count, calls = owned(r, work)
    one = "a private request of 32 requests ends in the one Work the Host admitted for it, which has no goal of its own"
    ctx.equal(one, (kinds(turn), admitted, count), (["main"] * 32, ["", "completed", "host", r.said], 32))
    owner, visible = ordinary_ownership(ctx, r, turn, work, "private")
    effects = "its 31 calls each ran once, and one message was sent"
    ctx.equal(effects, ([call for call, _, _ in calls], {state for _, _, state in calls}, r.sent[said:]),
              ([f"s{n}" for n in range(1, 31)] + ["deliver"], {"confirmed"}, [(None, "报告已经传到电脑上了")]))
    ctx.witness(FILE + "test_incident_private_execution_beyond_24_requests_completes_in_host_work", one, owner, visible, effects)


def incident_in_a_group(ctx, r):
    before, said = known(r), len(r.sent)
    r.group += 1
    steps = [note(f"step-{n}", f"g{n}") for n in range(1, 27)]
    turn = r.turn("群里长任务", script(*steps, send("完成", "group-deliver"), "done"), r.group)
    works = new_works(r, before)
    count, calls = owned(r, works[0][0])
    one = "a group request said to the Bot runs its 28 requests in the one Work the Host admitted for it"
    ctx.equal(one, (kinds(turn), [row[1:] for row in works], count, len(calls), r.sent[said:]),
              (["main"] * 28, [("", "completed", "host", r.said)], 28, 27, [(r.group, "完成")]))
    owner, visible = ordinary_ownership(ctx, r, turn, works[0][0], "group")
    ctx.witness(FILE + "test_group_direct_turn_is_admitted_and_runs_beyond_24", one, owner, visible)


def batch(ctx, r):
    before = known(r)
    turn = r.turn("并行读", script([("read_chat", {}, "read-a"), ("read_chat", {}, "read-b")], "done"))
    works = new_works(r, before)
    calls = owned(r, works[0][0])[1]
    shared = "two reads of one answer belong to the one Work admitted for them, and to one request of it"
    ctx.equal(shared, (len(works), [(call, state) for call, _, state in calls], len({at for _, at, _ in calls}),
                       kinds(turn)),
              (1, [("read-a", "confirmed"), ("read-b", "confirmed")], 1, ["main"] * 2))
    ctx.witness(FILE + "test_parallel_batch_shares_the_admitted_work", shared)


def looked_back(ctx, r):
    before, told = known(r), {}
    r.turn("复制一下", script(note("copied", "copy"), send("好了", "deliver"), "done"))
    (work, *_), = new_works(r, before)
    steps = iter(["lookup", "answer"])

    def respond(body, kind):
        step = next(steps, None)
        if step == "lookup":
            told.update(facts(body)["recent_execution"])
            return "", ("get_tasks", {"id": told["work_id"]}, step)
        return ("", send("刚才写入了一次状态并回复了你", step)) if step else ("done", None)
    turn = r.turn("刚才做了什么", respond)
    recent = "the next private turn is told the last execution, by its Work and by what its calls were"
    ctx.equal(recent, (told["work_id"], told["request"], tools(told["recent_steps"])),
              (work, "复制一下", {"set_short_note", "send"}))
    found = results(turn[1]["body"])["lookup"]
    listed = "get_tasks answers that Work's id with the same calls"
    ctx.equal(listed, (found.get("id"), found.get("ok") is not False,
                       {"set_short_note", "send"} <= tools(found["recent_activity"])), (work, True, True))
    ctx.witness(FILE + "test_next_private_turn_reads_previous_execution_facts", recent, listed)


def passing(ctx, r):
    before = known(r)
    r.turn("A", script(("manage_task", {"action": "start", "goal": "A"}, "start"), "A done"))
    next_steps = {"next_steps": [{"text": "verify", "refs": ["goal"]}]}
    checked = r.turn("临时查一下", script(note("temporary", "temp"), (
        "manage_task", {"action": "update", "note": next_steps}, "note"), "checked"))
    turn = r.turn("继续", script(("get_tasks", {"status": "all"}, "list"), "answer"))
    works = {goal: work for work, goal, *_ in new_works(r, before)}
    told = facts(turn[0]["body"])
    kept = "a passing execution leaves the last goal in its place, and is told beside it without one"
    ctx.equal(kept, (set(works), told["recent_work"]["work_id"], told["recent_work"]["goal_excerpt"],
                     told["recent_execution"]["work_id"], "goal_excerpt" in told["recent_execution"],
                     "set_short_note" in tools(told["recent_execution"]["recent_steps"])),
              ({"A", ""}, works.get("A"), "A", works.get(""), False, True))
    cited = "a note may cite the goal of a Work that never named one"
    ctx.check(cited, "error" not in results(checked[2]["body"])["note"])
    listed = [task["id"] for task in results(turn[1]["body"])["list"]["tasks"]]
    named = "the list of all tasks holds the named one, and nothing the Host admitted and nobody named"
    ctx.equal(named, (works.get("A") in listed, [work for work in listed if work not in before]),
              (True, [works.get("A")]))
    unnamed = {row[0] for row in r.d.rows("SELECT id FROM work_nodes WHERE goal=''")}
    ctx.check("no completed Work without a goal is listed", not unnamed & set(listed))
    ctx.witness(FILE + "test_temporary_steps_keep_the_previous_goal_and_original_owner", kept, cited, named)


def interjected(ctx, r):
    before, said, hand = known(r), len(r.sent), Hand(r)
    key = str(r._said("把报告放到电脑里")["message_id"])
    hand.ask()
    hand.tell(call=note("base64-read", "read"))
    hand.ask()
    r.interject("放到 Documents 目录，不要覆盖原文件")
    hand.tell(call=note("mac-write", "write"))
    body = hand.ask()
    hand.tell(call=send("已按补充改用正确路径", "deliver"))
    hand.ask()
    hand.tell(call=("manage_task", {"action": "finish"}, "finish"))
    hand.over(key)
    works = new_works(r, before)
    joined = "what is said into an admitted execution reaches its next request, and one Work ends it in four requests"
    ctx.equal(joined, ([row[2] for row in works], "放到 Documents 目录" in json.dumps(body, ensure_ascii=False),
                       len(hand.bodies), owned(r, works[0][0])[0], r.sent[said:]),
              (["completed"], True, 4, 4, [(None, "已按补充改用正确路径")]))
    end = ending(r, key)
    ctx.equal("a turn that finished its Work ends with that Work named as completed and nothing to deliver",
              [end[name] for name in ("work_id", "work_state", "suppress_delivery", "messages_sent", "outcome")],
              [works[0][0], "completed", True, 1, None])
    refused = results(body)["write"]
    stale = "the call decided before it was said is not carried out, and says so"
    ctx.equal(stale, (refused["error"], refused["executed"], refused["message"], facts(body).get("short_state")),
              ("new_input_before_execution", False, REFUSED, None))
    kept = "the note that call would have written is not kept"
    ctx.check(kept, not r.d.rows("SELECT 1 FROM operations o JOIN model_tool_intents i ON i.execution=o.namespace "
                                 "AND i.operation_id=o.operation_id WHERE i.call_id='write' AND o.state='confirmed'"))
    ctx.witness(FILE + "test_interjection_joins_admitted_execution_without_second_main", joined, stale, kept)


def corrected_in_a_group(ctx, r):
    r.group += 1
    before, hand = known(r), Hand(r)
    key = str(r._said("记一下颜色是红色", r.group)["message_id"])
    hand.ask()
    hand.tell(call=note("group-red", "red"))
    hand.ask()
    r.interject("改成蓝色", r.group)
    hand.tell(call=note("group-red-again", "red-again"))
    body = hand.ask()
    hand.tell(call=note("group-blue", "blue"))
    last = hand.ask()
    hand.tell(call=("manage_task", {"action": "finish"}, "finish"))
    hand.over(key)
    works = new_works(r, before)
    refused, done = results(body)["red-again"], results(last)["blue"]
    ctx.equal("a correction said to the Bot in a group stops the call decided before it, and the next request reads it",
              (len(works), refused.get("error"), refused.get("executed"),
               "改成蓝色" in json.dumps(body, ensure_ascii=False), "error" in done),
              (1, "new_input_before_execution", False, True, False))


def fenced(ctx, r):
    before, said, hand = known(r), len(r.sent), Hand(r)
    old = str(r._said("先做旧的")["message_id"])
    hand.ask()
    late = hand.reply
    new = str(r._said("改成新的")["message_id"])
    r.d.until(lambda: r.d.rows("SELECT 1 FROM executions x JOIN events e ON e.id=x.source "
                               "WHERE e.source_key=? AND x.cancelled", old))
    late.put((answer("chat", r.calls, "", note("stale", "stale")), 0))
    hand.ask()
    hand.tell(call=send("按新消息处理", "deliver"))
    last = hand.ask()
    hand.tell("done")
    hand.over(new)
    fence = "what is said before anything was admitted ends the first turn, whose answer is never carried out"
    ctx.equal(fence, (len(hand.bodies), new_works(r, before), "stale" in results(last), r.sent[said:], r.d.rows(
        "SELECT x.state,x.cancelled FROM executions x JOIN events e ON e.id=x.source WHERE e.source_key=?", old),
        r.d.rows("SELECT count(*) FROM model_tool_intents WHERE call_id='stale'")),
              (3, [], False, [(None, "按新消息处理")], [("held", 1)], [(0,)]))
    ctx.witness(FILE + "test_input_before_admission_keeps_the_version_fence", fence)


def resumed(ctx, r):
    before, seen, more = known(r), {}, "继续刚才那个，改用 Documents 目录"
    r.turn("把报告放到电脑里", script(note("half", "half"), (
        "manage_task", {"action": "fail", "text": "Mac 写入失败"}, "stop"), "never asked"))
    (work, _, failed, *_), = new_works(r, before)
    ctx.equal("the execution the model gave up is a failed Work", failed, "failed")

    def respond(body, kind):
        told = facts(body)
        if told.get("work_id") == work:
            if "chain" in seen:
                return "完成原工作", None
            seen["chain"], seen["hint"] = json.dumps(body, ensure_ascii=False), told["reply_hint"]
            return "", note("done", "finish")
        if "resume" in results(body):
            seen["receipt"] = results(body)["resume"]
            return "未交回", None
        event = int(re.findall(r"#(\d+)[^>#]*>" + more, json.dumps(body["messages"], ensure_ascii=False))[-1])
        return "", ("manage_task", {"action": "resume", "id": work, "event_id": event}, "resume")
    # Two executions ask the model here: that of the message, and the one the message wakes.
    key, hand, deadline = str(r._said(more)["message_id"]), Hand(r), time.monotonic() + 60
    ended = ("SELECT 1 FROM work_nodes w,executions x JOIN events e ON e.id=x.source WHERE w.id=? "
             "AND w.status='completed' AND e.source_key=? AND x.state='completed'")
    while not r.d.rows(ended, work, key):
        if time.monotonic() > deadline:
            raise AssertionError(f"the resumed Work did not end after {sorted(seen)}")
        try:
            raw, hand.reply = r.model.receive(timeout=0.2)
        except queue.Empty:
            continue
        r.calls += 1
        hand.tell(*respond(json.loads(raw), "main"))
    same = "the message handed to the failed Work resumes that Work and accepts no other"
    ctx.equal(same, ([row[0] for row in new_works(r, before)], seen["receipt"].get("work_id"),
                     seen["receipt"].get("status")), ([work], work, "queued"))
    chain = "its own run reads the message, goes on and completes it"
    ctx.equal(chain, ("改用 Documents 目录" in seen["chain"], new_works(r, before)[0][2]), (True, "completed"))
    ctx.check("a Work a message began is told on its wake that its material is seen by nobody else",
              "工作材料和回执只有你看得到" in seen["hint"] and "对方一个字都看不到" in seen["hint"])
    r.turn("查一下进度", script([("get_tasks", {"id": work}, "lookup"), ("get_tasks", {}, "listing")], "查询完毕"))
    asked = "a turn that only asks about tasks accepts none"
    ctx.equal(asked, [row[0] for row in new_works(r, before)], [work])
    ctx.witness(FILE + "test_private_resume_continues_original_chain_and_queries_admit_nothing", same, chain, asked)


def reminded(ctx, r):
    before, hand = known(r), Hand(r)
    r.turn("五分钟后提醒我", script(note("copied", "copy"), (
        "manage_schedule", {"action": "create", "goal": "提醒本人检查报告", "trigger": {"type": "after", "seconds": 5}},
        "remind"), send("已复制，也设好提醒了", "deliver"), "done"))
    (work, _, state, *_), = new_works(r, before)
    ctx.equal("the turn that made the reminder is a completed Work", state, "completed")
    told = facts(hand.ask())["recent_execution"]
    sees = "a reminder's run is told the last execution of its person here, with what its calls were"
    ctx.equal(sees, (told["work_id"], tools(told["recent_steps"])),
              (work, {"set_short_note", "manage_schedule", "send"}))
    key = str(r._said("现在进度如何")["message_id"])
    r.d.until(lambda: r.d.rows("SELECT 1 FROM main_inputs i JOIN events e ON e.id=i.event WHERE e.source_key=?", key))
    hand.tell(call=send("提醒：检查报告", "remind-send"))
    hand.ask()
    hand.tell("automation done")
    first = json.dumps(hand.ask(), ensure_ascii=False)
    hand.tell(call=send("收到，提醒已发", "reply"))
    hand.ask()
    hand.tell("ok")
    hand.over(key)
    run, = r.d.rows("SELECT execution,status FROM schedule_occurrences ORDER BY rowid DESC LIMIT 1")
    order = [row[0] == run[0] for row in r.d.rows(
        "SELECT a.execution FROM model_requests m JOIN activations a ON a.id=m.activation "
        "ORDER BY m.rowid DESC LIMIT 4")]
    waits = "what its person says meanwhile waits for both of its requests, and is answered after them"
    ctx.equal(waits, (run[1], order[::-1], "现在进度如何" in first), ("succeeded", [True, True, False, False], True))
    ctx.witness(FILE + "test_automation_sees_previous_private_execution_and_user_message_queues", sees, waits)


def trace(r, execution):
    """What an operator who may read content sees of a turn."""
    return r.d.svc.command("operator", "control", "read", "trace.read", json.dumps(
        {"kind": "turn", "identity": execution, "content": True}))["items"]


def bound(ctx, r):
    """The answer holds a live code until the gateway has it, and nothing holds it after that."""
    kept = ("SELECT payload||coalesce(result,'') FROM operations UNION ALL SELECT params FROM social_parts "
            "UNION ALL SELECT args||coalesce(result,'') FROM host_calls")
    before, first = len(r.sent), r.d.rows("SELECT coalesce(max(event),0) FROM memory_command_events")[0][0]
    asked = r.d.packet("/ai link")
    with r.lock:  # The gateway has the message, and its answer is held back.
        r.peer.send(asked)
        r.d.until(lambda: len(r.sent) > before)
        turn, = r.d.rows("SELECT execution FROM memory_command_events WHERE event>? AND reply_state IS NULL", first)[0]
        under_way = str(trace(r, turn))
    said = r.sent[before][1]
    code = re.fullmatch(r"绑定码：([\w-]{16,})（10 分钟内有效，使用一次后失效）。", said)
    ctx.check("/ai link gives its sender a code", code)
    r.d.until(lambda: r.d.rows("SELECT 1 FROM social_outbound WHERE body LIKE '%绑定码：%'"))
    readable = r.d.rows("SELECT body FROM social_outbound UNION ALL SELECT envelope FROM events")
    r.d.until(lambda: r.d.rows("SELECT 1 FROM memory_command_events WHERE execution=? AND reply_state='confirmed'",
                               turn))
    ctx.check("once it is sent, the code is in nothing that is kept of the send",
              not any(code[1] in str(text) for text, in r.d.rows(kept)))
    ctx.check("a trace never shows the code, neither while the send is under way nor after it",
              all("绑定码：[内容已隐藏]" in text and code[1] not in text for text in (under_way, str(trace(r, turn)))))
    told = r.turn("刚才的绑定码是什么", script(("read_chat", {"query": "绑定码"}, "find-code"), "NO_REPLY"))
    ctx.check("the code is in no message that is kept, and Main cannot read it",
              not any(code[1] in str(text) for text, in readable) and code[1] not in str([f["body"] for f in told]))


def hinted(ctx, r):
    """A final text reaches nobody, and the request says so before it says what was asked. The trace of the turn tells
    whether there was one, and not what it said."""
    before, said, told, ends = known(r), len(r.sent), [], {}
    cases = {"internal": "仅供内部使用的结果", "no_reply": "NO_REPLY", "empty": ""}
    for case, final in cases.items():
        body = r.turn("在吗？", script(final))[0]["body"]
        hint, text = facts(body)["reply_hint"], "\n".join(str(m["content"]) for m in body["messages"])
        told.append(all(word in hint for word in ("send", "最终正文", "text")) and text.index(hint) < text.rindex("在吗？"))
        turn, = r.d.rows("SELECT x.id FROM executions x JOIN events e ON e.id=x.source WHERE e.source_key=?", r.said)[0]
        end, = [item["payload"] for item in trace(r, turn) if item["kind"] == "turn_end"]
        ends[case] = end["data"]["result"], bool(final) and final in json.dumps(end, ensure_ascii=False)
    private = "a private request is told before the message that its final text reaches nobody, and none is sent"
    ctx.equal(private, (told, r.sent[said:], new_works(r, before)), ([True] * 3, [], []))
    for case, found in ends.items():
        ended = f"the end of a turn is traced once with its counts, never with its final text: {case}"
        ctx.equal(ended, found, ({"tool_calls_used": 0, "model_requests": 1, "messages_sent": 0,
                                  "has_final_text": case == "internal", "response_status": "completed",
                                  "suppress_delivery": False, "work_state": None, "work_id": None, "outcome": None,
                                  "native_tool_event_count": 0, "citation_count": 0}, False))
        ctx.witness(FILE + f"test_private_reply_hint_keeps_internal_text_private[{case}]", private, ended)


def scenes(ctx):
    r = Rounds(ctx, "chat", "continuity")
    with r.running():
        for scene in (fenced, batch, looked_back, passing, interjected, corrected_in_a_group, resumed, incident,
                      incident_in_a_group, reminded, bound, hinted):
            scene(ctx, r)
    return r
