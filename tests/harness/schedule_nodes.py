"""What upstream's automation tests ask of a schedule, asked of the real owner in a store of its own.

A model turn is a loopback request this file answers, a QQ delivery is a frame on the loopback OneBot peer. Where
upstream moves a fake clock to the due time, the schedule here is due in a second or is told to run now.
"""
import json
import os
import queue
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

from tests.harness import outcome
from tests.harness.service import Service, previous_schema
from tests.peers.onebot.peer import Peer

SELF = "calendar-nodes"
KEY = "reply.hard_max_messages"
FAR = {"type": "after", "seconds": 360000}
HOURLY = {"type": "interval", "seconds": 3600}
SOON = {"type": "after", "seconds": 1}
PERMISSION = "tests/integration/test_schedule_read_permission.py::"
CONTEXT = "tests/integration/test_automation_activation_context.py::"
STORE = "tests/integration/test_automation_definition_store.py::"
LIFECYCLE = "tests/integration/test_automation_lifecycle.py::"
SOURCE = "tests/integration/test_automation_person_source.py::"
TOOLS = "tests/integration/test_consolidated_automation_tools.py::"
REFUSED = ({"error": {"message": "the request is refused", "type": "invalid_request_error"}}, 0, 400)
INTEGRITY = "tests/unit/test_automation_instruction_integrity.py::"
MANAGE = "tests/integration/test_yuki_manage_schedule_e2e.py::"


def schedule(action, **args):
    return "manage_schedule", {"action": action, **args}


def look(**args):
    return "get_schedules", args


def yuki(command):
    return "yuki", {"command": command}


def task(action, **args):
    return "manage_task", {"action": action, **args}


def blocks(body):
    """Every runtime context of a request, as upstream's runtime_blocks reads them."""
    return [json.loads(m["content"].split("<runtime_context>\n", 1)[1].split("\n</runtime_context>", 1)[0])
            for m in body["messages"] if isinstance(m.get("content"), str) and "<runtime_context>\n" in m["content"]]


def origins(body, target):
    items = [item for block in blocks(body) for item in block.get("materials", [block])]
    return [item for item in items if item.get("origin") == "scheduled_automation" and item["schedule_id"] == target]


def instant(text):
    return round(datetime.fromisoformat(text).timestamp() * 1000)


def calendar(ctx, helpers, model, name="schedule-nodes"):
    """CORE-018's scene over a store of its own, with the turns, the runs and the requests kept apart."""
    answer, result = helpers["answer"], helpers["result"]

    class Calendar(helpers["Scene"]):
        def __init__(self):
            self.ctx, self.model = ctx, model
            self.svc = Service(ctx, ctx.working / name)
            previous_schema(ctx, self.svc.data, 17)
            (self.svc.data / "SOUL.md").write_text("Yuki", encoding="utf-8")
            self.svc.command("migrate")
            self.a, self.b, self.c, self.d = [f"00000000-0000-4000-8000-{n:012x}" for n in (18, 118, 218, 318)]
            self.seq = self.number = 0
            self.held, self.handles = [], {}
            self.env = {**os.environ, "YUKI_SCHEDULE_PEER": "offline-schedule-fixture"}
            with self.svc.running():
                for actor, native in ((self.a, "200"), (self.b, "201"), (self.c, "202"), (self.d, "203")):
                    self.op("person", "create", actor)
                    self.handles[actor] = self.op("account", "open", "qq", "schedule", native, 1,
                                                  "--person", actor, "--start", 1)
                self.op("person", "set-admin", self.b, "true")
                self.bot = self.op("account", "open", "qq", "schedule", "100", 1, "--start", 1)
            with (self.svc.data / "yuki.toml").open("a", encoding="utf-8") as file:
                file.write(f'\n[main]\nendpoint="{model.url}"\nmodel="schedule-fixture"\nname="Yuki"\nmerge_ms=1\n'
                           'root_slots=12\nmax_input_units=1600000\nmax_output=512\nresult_page_budget=32000\n'
                           '[qq]\nnamespace="schedule"\ndesignated_ingress="100"\n[qq.groups]\n"700"="paused"\n'
                           f'[[qq.bots]]\nself_id="100"\nstage="{self.bot["assignment"]}"\n'
                           'token_env="YUKI_SCHEDULE_PEER"\n')

        def take(self, wanted):
            """The request this step waits for. One that another lane made meanwhile is kept for its own step."""
            for at, (body, _) in enumerate(self.held):
                if wanted(body):
                    return self.held.pop(at)
            end = time.monotonic() + 18
            while time.monotonic() < end:
                try:
                    raw, q = model.receive(timeout=max(0.1, end - time.monotonic()))
                except queue.Empty:
                    break
                body = json.loads(raw)
                if wanted(body):
                    return body, q
                self.held.append((body, q))
            self.diagnostic()
            raise AssertionError("the request this step waits for did not come")

        def due(self, goal):
            return self.take(lambda body: str(body["messages"][-1].get("content")).endswith(goal))

        def step(self, q, *calls):
            """One response of tool calls, and the request that brings their results."""
            batch = []
            for name, args in calls:
                self.number += 1
                batch.append((f"node-call-{self.number}", name, args))
            answer(q, calls=batch)
            last = batch[-1][0]
            body, q = self.take(lambda b: any(m.get("tool_call_id") == last for m in b["messages"]))
            return [result(body, key) for key, _, _ in batch], body, q

        def rounds(self, q, *steps):
            """Each step's results. A step that needs an earlier result is a function of them."""
            out = []
            for calls in steps:
                found, _, q = self.step(q, *(calls(out) if callable(calls) else calls))
                out.append(found)
            answer(q)
            return out

        def said(self, actor):
            """A new message of actor's and the request it made."""
            self.number += 1
            text = f"node-turn-{self.number}."
            event = self.human(text, actor)
            _, q = self.take(lambda body: text in json.dumps(body["messages"]))
            return event, q

        def turn(self, actor, *steps):
            if actor == SELF:
                self.number += 1
                text = f"node-turn-{self.number}."
                run = self.op("main", "trigger", SELF, text, json.dumps({"text": text}))["execution"]
                _, q = self.take(lambda body: text in json.dumps(body["messages"]))
                out = self.rounds(q, *steps)
                self.until(lambda: self.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", run))
                return out
            event, q = self.said(actor)
            out = self.rounds(q, *steps)
            self.finished(event)
            return out

        def one(self, actor, call):
            return self.turn(actor, [call])[0][0]

        def create(self, actor, goal, trigger, **args):
            made = self.one(actor, schedule("create", goal=goal, trigger=trigger, **args))
            ctx.equal("a created schedule is confirmed as persisted", made.get("confirmation"), "persisted")
            return made

        def plan(self, target):
            """status, next_due, version, run_count, max_runs"""
            return self.rows("SELECT status,next_due,version,run_count,max_runs FROM schedules WHERE id=?", target)[0]

        def runs(self, target):
            """id, status, version, planned instant, execution, Work"""
            return self.rows("SELECT id,status,version,planned_utc,execution,work FROM schedule_occurrences "
                             "WHERE schedule=? ORDER BY id", target)

        def settled(self, target, status, count=1):
            return self.until(lambda: (lambda runs: len(runs) == count and runs[-1][1] == status and runs[-1])(
                self.runs(target)))

        def sends(self, run):
            return self.rows("SELECT count(*) FROM social_outbound WHERE namespace=?", run)[0][0]

        def paid(self, run):
            return self.rows("SELECT count(*) FROM model_requests r JOIN activations a ON a.id=r.activation "
                             "WHERE a.execution=?", run)[0][0]

        def listed(self, actor, target):
            """The schedule's own row of the directory everybody may read."""
            before = self.rows("SELECT count(*) FROM schedules WHERE id<?", target)[0][0]
            page = self.one(actor, look(limit=1, cursor=str(before)))
            return page["schedules"]

        def waiting(self, goal, seconds):
            """A run that starts a Work and waits: its schedule's version stays, its Work goes on later."""
            _, q = self.due(goal)
            (started,), _, q = self.step(q, task("start", goal="Work of " + goal))
            self.number += 1
            answer(q, calls=[(f"node-call-{self.number}", "wait", {"for": [{"seconds": seconds}]})])
            work = started["work_id"]
            self.until(lambda: self.rows("SELECT 1 FROM work_waits WHERE work=? AND state!='proposed'", work))
            return work

        def woken(self, work):
            return self.take(lambda body: work in json.dumps(body["messages"]))[1]

        def finish(self, q):
            self.number += 1
            answer(q, calls=[(f"node-call-{self.number}", *task("finish", result="original Work done"))])

        def outgoing(self, peer):
            """The next message on the wire, before anything answers it."""
            while True:
                call = peer.receive()
                if call["action"].startswith("send_"):
                    return call
                peer.send({"echo": call.get("echo"), "status": "ok", "retcode": 0, "data": {}})

        def group(self, peer):
            """Open the group SELF speaks in, as its administrator does."""
            peer.send({"self_id": 100, "user_id": 201, "message_type": "group", "post_type": "message",
                       "group_id": 700, "time": 100, "message_id": 4931,
                       "message": "/ai admin group current enable"})
            probe = peer.receive()
            ctx.equal("the group's membership is asked for", probe["action"], "get_group_member_info")
            peer.send({"echo": probe["echo"], "status": "ok", "retcode": 0,
                       "data": {"group_id": 700, "user_id": 100}})
            self.deliver(peer, "send_group_msg", 5000)
            entry = self.op("entry", "group", json.dumps(["qq", "schedule", "700"], separators=(",", ":")))["entry"]
            self.op("main", "register", "self", SELF, entry)

    return Calendar()


def refused(result, code):
    return outcome.state(result) == "failed" and result["error"] == code


def activation(ctx, s, peer):
    """What a due run is told of the schedule it came from, for a person and for Yuki herself."""
    for kind, actor, action, locator in (("person", s.a, "send_private_msg", 5101), ("self", SELF, "send_group_msg", 5102)):
        goal = f"一个小时后提醒原创建者背单词。现在到期时发送：该背单词了（{kind}）。"
        trigger = {"type": "after", "seconds": 5}
        (made,), (renamed,) = s.turn(
            actor, [schedule("create", goal=goal, trigger=trigger)],
            lambda out: [schedule("update", id=out[0][0]["id"], goal=goal, trigger=trigger, name="只修改显示名")])
        target = made["id"]
        created, entry = s.rows("SELECT created,entry FROM schedules WHERE id=?", target)[0]
        ctx.equal(f"renaming the {kind}'s schedule moves neither its due time nor the time it was made",
                  [renamed["next_due_utc_ms"], renamed["name"], made["next_due_utc_ms"] - created],
                  [made["next_due_utc_ms"], "只修改显示名", 5000])
        count = s.rows("SELECT count(*) FROM schedules")
        first, q = s.due(goal)
        found, = origins(first, target)
        run, = s.runs(target)
        ctx.equal(f"the {kind}'s run is told its schedule, its own run, its creator and its scene",
                  [found["schedule_id"], found["occurrence"], found["creator"], found["source"], "goal" in found],
                  [target, run[0], {"kind": kind, "person_id": s.a if kind == "person" else None},
                   {"conversation_id": entry, "platform": "qq"}, False])
        ctx.equal(f"the {kind}'s run is told when the schedule was made and when it was planned",
                  [instant(found["created_at"]), instant(found["scheduled_for"])], [created, made["next_due_utc_ms"]])
        wall, day = found["current_time"].split(" 星期")
        shown = datetime.strptime(wall, "%Y-%m-%d %H:%M:%S")
        now = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)
        ctx.check(f"the {kind}'s run is told the wall clock of UTC+8 and that the planned time has come",
                  abs(now - shown) < timedelta(seconds=60) and day == "一二三四五六日"[shown.weekday()] + " (UTC+8)"
                  and "已经到期" in found["instruction"] and "相对时间属于原安排" in found["instruction"])
        ctx.check(f"the {kind}'s original request ends the due request", first["messages"][-1]["content"].endswith(goal))
        s.number += 1
        key = f"node-call-{s.number}"
        s.reply(q, calls=[(key, "send", {"text": "该背单词了。"})])
        s.deliver(peer, action, locator)
        second, q = s.take(lambda body: any(m.get("tool_call_id") == key for m in body["messages"]))
        ctx.check(f"the {kind}'s next request keeps the same context and the same beginning",
                  blocks(second) == blocks(first)
                  and second["messages"][:len(first["messages"])] == first["messages"])
        s.reply(q, "内部执行完成")
        run = s.settled(target, "succeeded")
        ctx.equal(f"the {kind}'s run sent one message and made no other schedule",
                  [s.sends(run[4]), s.rows("SELECT count(*) FROM schedules")], [1, count])
        ctx.witness(CONTEXT + "test_due_relative_request_has_original_occurrence_and_frozen_activation_time"
                    f"[{kind}]",
                    f"renaming the {kind}'s schedule moves neither its due time nor the time it was made",
                    f"the {kind}'s run is told its schedule, its own run, its creator and its scene",
                    f"the {kind}'s run is told when the schedule was made and when it was planned",
                    f"the {kind}'s run is told the wall clock of UTC+8 and that the planned time has come",
                    f"the {kind}'s original request ends the due request",
                    f"the {kind}'s next request keeps the same context and the same beginning",
                    f"the {kind}'s run sent one message and made no other schedule")


def quiet(ctx, s, peer):
    """Runs that say nothing, a run that makes another schedule, and Yuki's own runs."""
    made = s.create(s.a, "静默处理原定目标", SOON)
    _, q = s.due("静默处理原定目标")
    s.reply(q, "NO_REPLY")
    run = s.settled(made["id"], "succeeded")
    ctx.equal("a due run that only ends internally succeeds with one request and no message",
              [s.paid(run[4]), s.sends(run[4])], [1, 0])
    ctx.witness(CONTEXT + "test_due_internal_final_stays_internal_without_a_completion_send_gate[person]",
                "a due run that only ends internally succeeds with one request and no message")

    made = s.create(s.a, "安排明天的独立检查，内部结束", SOON)
    count = s.rows("SELECT count(*) FROM schedules")[0][0]
    _, q = s.due("安排明天的独立检查，内部结束")
    (follow,), = s.rounds(q, [schedule("create", goal="明天检查新的资料", trigger={"type": "after", "seconds": 86400})])
    run = s.settled(made["id"], "succeeded")
    ctx.equal("a due run saves a schedule of its own, and sends nothing",
              [follow["confirmation"], s.rows("SELECT count(*) FROM schedules")[0][0], s.sends(run[4])],
              ["persisted", count + 1, 0])
    ctx.witness(CONTEXT + "test_due_agent_can_create_an_independent_followup",
                "a due run saves a schedule of its own, and sends nothing")

    for mode in ("silent", "send"):
        goal = f"每天整理自己的工作（{mode}）"
        made = s.create(SELF, goal, SOON)
        _, q = s.due(goal)
        if mode == "send":
            s.number += 1
            key = f"node-call-{s.number}"
            s.reply(q, calls=[(key, "send", {"text": "整理好了。"})])
            s.deliver(peer, "send_group_msg", 5201)
            _, q = s.take(lambda body: any(m.get("tool_call_id") == key for m in body["messages"]))
        s.reply(q, "整理完成")
        run = s.settled(made["id"], "succeeded")
        ctx.equal(f"Yuki's own {mode} run has no person, no message behind it and no Work",
                  [s.rows("SELECT o.owner,x.original_actor,x.source,x.work_id FROM schedule_occurrences o "
                          "JOIN executions x ON x.id=o.execution WHERE o.id=?", run[0]),
                   s.rows("SELECT count(*) FROM work_runs WHERE execution=?", run[4])],
                  [[(SELF, None, None, None)], [(0,)]])
        ctx.equal(f"Yuki's own {mode} run sends what it was asked to send and nothing more",
                  s.sends(run[4]), int(mode == "send"))
        before = s.paid(run[4])
        time.sleep(1.2)
        ctx.equal(f"Yuki's own {mode} run is neither repeated nor paid again",
                  [s.runs(made["id"]), s.paid(run[4])], [[run], before])
        ctx.witness("tests/integration/test_self_automation_delivery.py::"
                    f"test_self_schedule_uses_real_actor_without_preaccepted_work[{mode}]",
                    f"Yuki's own {mode} run has no person, no message behind it and no Work",
                    f"Yuki's own {mode} run sends what it was asked to send and nothing more",
                    f"Yuki's own {mode} run is neither repeated nor paid again")


def zones(ctx, s):
    """A rule keeps the zone it names, in the run too; long and repeated declarations keep their calendar."""
    for kind, actor in (("person", s.a), ("self", SELF)):
        goal = f"按纽约时间读取安排（{kind}）"
        made = s.create(actor, goal, FAR)
        target = made["id"]
        old = s.rows("SELECT * FROM schedule_versions WHERE schedule=? AND version=1", target)
        daily = {"type": "daily", "hour": 9, "minute": 0, "timezone": "America/New_York"}
        (current,), _ = s.turn(actor, [schedule("update", id=target, goal=goal, trigger=daily)],
                               [schedule("run_now", id=target)])
        first, q = s.due(goal)
        names = {tool["function"]["name"] for tool in first["tools"]}
        (seen,), = s.rounds(q, [look(id=target)])
        run = s.settled(target, "succeeded")
        ctx.equal(f"the {kind}'s schedule and the run that reads it keep the zone the rule names",
                  [current["timezone"], seen["timezone"],
                   datetime.fromisoformat(seen["next_run_at"]).utcoffset() in (timedelta(hours=-5), timedelta(hours=-4))],
                  ["America/New_York", "America/New_York", True])
        ctx.check(f"the {kind}'s run reads schedules and has no clock tools",
                  "get_schedules" in names
                  and not {"time_get_current", "time_get_timezone", "time_set_timezone"} & names)
        ctx.equal(f"the {kind}'s run is of the new version, the first version stays, nothing is sent",
                  [run[2], s.rows("SELECT * FROM schedule_versions WHERE schedule=? AND version=1", target),
                   s.sends(run[4])], [current["version"], old, 0])
        s.one(actor, schedule("cancel", id=target))
        ctx.witness(LIFECYCLE + f"test_common_main_clock_keeps_explicit_task_timezone_and_original_version[{kind}]",
                    f"the {kind}'s schedule and the run that reads it keep the zone the rule names",
                    f"the {kind}'s run reads schedules and has no clock tools",
                    f"the {kind}'s run is of the new version, the first version stays, nothing is sent")

    years = 2 * 365 * 86400
    rules = [{"type": "after", "seconds": years}, {"type": "interval", "seconds": years},
             {"type": "weekly", "hour": 9, "minute": 0, "weekdays": [7] * 8, "timezone": "UTC"},
             {"type": "once", "local_datetime": "2099-10-11T16:00:00.750000+08:00"}]
    made, = s.turn(s.a, [schedule("create", goal="核对日历", trigger=rule) for rule in rules])
    for at, (rule, row) in enumerate(zip(rules[:3], made)):
        created, due = s.rows("SELECT created,next_due FROM schedules WHERE id=?", row["id"])[0]
        if "seconds" in rule:
            expected = created + rule["seconds"] * 1000
        else:
            moment = datetime.fromtimestamp(created / 1000, timezone.utc)
            slot = (moment + timedelta(days=6 - moment.weekday())).replace(hour=9, minute=0, second=0, microsecond=0)
            expected = round((slot if slot > moment else slot + timedelta(days=7)).timestamp() * 1000)
        name = f"the {rule['type']} rule of declaration {at} is due by its own calendar"
        ctx.equal(name, [due, row["next_due_utc_ms"]], [expected, expected])
        ctx.witness(INTEGRITY + "test_declared_long_schedule_and_repeated_weekday_use_original_calendar"
                    f"[declaration{at}]", name)
    ctx.equal("a one-time rule keeps the fraction of its second", made[3]["next_due_utc_ms"],
              round(datetime(2099, 10, 11, 8, 0, 0, 750000, tzinfo=timezone.utc).timestamp() * 1000))
    ctx.witness(INTEGRITY + "test_once_offset_preserves_subsecond_instant",
                "a one-time rule keeps the fraction of its second")

    goal = "完整目标：" + "待处理资料" * 600
    goal += "\n占位资料，不要输出：" + "A" * 5600
    goal += "\nTAIL_MARKER=YUKI_AUTO_TAIL_OK_731\n" + "\n".join(f"条件 {i}" for i in range(13))
    trigger = {"type": "after", "seconds": 5}
    (row,), (renamed,) = s.turn(
        s.a, [schedule("create", goal=goal, trigger=trigger)],
        lambda out: [schedule("update", id=out[0][0]["id"], goal=goal, trigger=trigger, name="完整任务" * 40)])
    body, q = s.due(goal)
    asked = [m["content"] for m in body["messages"]
             if m["role"] == "user" and isinstance(m["content"], str) and goal in m["content"]]
    s.reply(q, "内部任务结束")
    run = s.settled(row["id"], "succeeded")
    time.sleep(1.2)
    ctx.equal("a long request reaches its run whole, once, and last",
              [len(asked), asked[0].endswith(goal), asked[0].count(goal)], [1, True, 1])
    ctx.equal("a long request is stored whole under the version that ran, at the time first planned",
              [s.rows("SELECT goal FROM schedule_versions WHERE schedule=? AND version=?", row["id"], run[2]),
               run[2], run[3]], [[(goal,)], renamed["version"], row["next_due_utc_ms"]])
    ctx.equal("a long request runs once, with one request, no Work and no message",
              [s.runs(row["id"]), s.paid(run[4]), s.sends(run[4]),
               s.rows("SELECT count(*) FROM work_runs WHERE execution=?", run[4])], [[run], 1, 0, [(0,)]])
    ctx.witness(INTEGRITY + "test_long_task_persists_and_reaches_original_main_agent",
                "a long request reaches its run whole, once, and last",
                "a long request is stored whole under the version that ran, at the time first planned",
                "a long request runs once, with one request, no Work and no message")


def edits(ctx, s):
    """An edit beside a running or a competing one keeps the slot, the first version and what it leaves out."""
    goal = "原完整目标"
    moment = datetime.now(timezone(timedelta(hours=8))) + timedelta(seconds=5)
    once = {"type": "once", "local_datetime": moment.isoformat()}
    made = s.create(s.a, goal, once, name="旧显示名")
    target = made["id"]
    entry = s.rows("SELECT entry FROM schedules WHERE id=?", target)
    old = s.rows("SELECT * FROM schedule_versions WHERE schedule=? AND version=1", target)
    _, held = s.due(goal)
    (first,), (cleared,) = s.turn(
        s.b, [schedule("update", id=target, goal="后来的完整要求", trigger=once, max_runs=7)],
        [schedule("update", id=target, goal="完整要求", trigger=once, name=None, max_runs=None)])
    ctx.equal("a new goal for a schedule already running past its time keeps its slot and its label",
              [first["next_due_utc_ms"], first["name"], first["max_runs"]], [made["next_due_utc_ms"], "旧显示名", 7])
    ctx.equal("the run keeps the version, the text and the scene it began with",
              [s.runs(target)[0][2], s.rows("SELECT * FROM schedule_versions WHERE schedule=? AND version=1", target),
               s.rows("SELECT entry FROM schedules WHERE id=?", target), first["version"] != 1], [1, old, entry, True])
    row, = s.listed(s.c, target)
    ctx.equal("a cleared label shows the number, a cleared cap is gone, the slot stays",
              [row["name"], s.plan(target)[4], cleared["next_due_utc_ms"]],
              [f"自动化 #{target}", None, made["next_due_utc_ms"]])
    s.reply(held, "完成")
    s.settled(target, "succeeded")
    ctx.witness(STORE + "test_overdue_once_goal_edit_keeps_slot_and_original_version",
                "a new goal for a schedule already running past its time keeps its slot and its label",
                "the run keeps the version, the text and the scene it began with",
                "a cleared label shows the number, a cleared cap is gone, the slot stays")

    target = s.create(s.a, "并发编辑前的目标", FAR, name="原名称")["id"]
    old = s.rows("SELECT * FROM schedule_versions WHERE schedule=? AND version=1", target)
    event, q = s.said(s.a)
    s.one(s.b, schedule("update", id=target, goal="另一个获准编辑", name="并发的新名称",
                        trigger={"type": "interval", "seconds": 30}, max_runs=9))
    asked = time.time() * 1000
    (kept,), = s.rounds(q, [schedule("update", id=target, goal="本次完整新目标", trigger={"type": "after", "seconds": 60})])
    answered = time.time() * 1000
    s.finished(event)
    ctx.equal("an edit over another edit takes its own goal and keeps the label and cap it leaves out",
              [kept["goal"], kept["name"], kept["max_runs"]], ["本次完整新目标", "并发的新名称", 9])
    ctx.check("an edit over another edit is due by its own rule",
              asked - 1000 <= kept["next_due_utc_ms"] - 60000 <= answered + 1000)
    versions = s.rows("SELECT * FROM schedule_versions WHERE schedule=? ORDER BY version", target)
    ctx.check("the version accepted before both edits stays as it was", versions[0] == old[0] and len(versions) == 3)
    s.one(s.a, schedule("cancel", id=target))
    ctx.witness(STORE + "test_edit_reprepares_on_actual_version_change_and_keeps_omitted_fields",
                "an edit over another edit takes its own goal and keeps the label and cap it leaves out",
                "an edit over another edit is due by its own rule",
                "the version accepted before both edits stays as it was")


def readers(ctx, s):
    """Who may read and change a schedule, what a refusal says, and what the history of a run keeps."""
    goal = "ORIGINAL_REQUEST"
    target = s.create(s.a, goal, HOURLY)["id"]
    s.one(s.a, schedule("run_now", id=target))
    _, q = s.due(goal)
    s.reply(q, "完成")
    run = s.settled(target, "succeeded")
    facts = lambda: (s.plan(target), s.runs(target))
    before = facts()
    ctx.check("everyone sees the schedule in the directory, without its request",
              all([row["id"] for row in page] == [target] and goal not in json.dumps(page)
                  for page in [s.listed(who, target) for who in (s.a, s.b, s.c)]))
    reads, writes = s.turn(
        s.c, [look(id=target), look(id=target, history=True)],
        [*(schedule(name, id=target) for name in ("pause", "resume", "cancel", "run_now")),
         schedule("update", id=target, goal="OUTSIDER_GOAL", trigger={"type": "after", "seconds": 600})])
    text = [json.dumps(item, ensure_ascii=False) for item in reads]
    ctx.check("another member's reads are refused as reads, and say what is still open",
              all(refused(item, "permission_denied") for item in reads)
              and all("修改" not in t and "摘要" in t and "创建者" in t and goal not in t for t in text))
    ctx.check("another member's changes are refused, and say that nothing changed",
              all(refused(item, "permission_denied") and "未改动" in item["message"]
                  and goal not in json.dumps(item) for item in writes))
    ctx.equal("another member's calls changed nothing", facts(), before)
    allowed = []
    for who in (s.a, s.b):
        (detail, history), changed = s.turn(who, [look(id=target), look(id=target, history=True)],
                                            [schedule("pause", id=target), schedule("resume", id=target)])
        allowed.append([detail["goal"], len(history["runs"]), [item["changed"] for item in changed]])
    ctx.equal("its creator and an administrator read it whole, pause it and resume it", allowed,
              [[goal, 1, [True, True]]] * 2)
    ctx.equal("reading and refusing sent nothing", s.sends(run[4]), 0)
    ctx.witness(PERMISSION + "test_schedule_reads_and_writes_by_creator_member_and_superuser",
                "everyone sees the schedule in the directory, without its request",
                "another member's reads are refused as reads, and say what is still open",
                "another member's changes are refused, and say that nothing changed",
                "another member's calls changed nothing",
                "its creator and an administrator read it whole, pause it and resume it",
                "reading and refusing sent nothing")
    _, (current, history) = s.turn(
        s.a, [schedule("update", id=target, goal="NEW_FUTURE_REQUEST", trigger=HOURLY)],
        [look(id=target), look(id=target, history=True)])
    past = history["runs"][0]
    ctx.equal("after a new goal the history still shows the version, the goal and the rule that ran",
              [current["goal"], past["version"], past["definition"], past["trigger"]],
              ["NEW_FUTURE_REQUEST", run[2], goal, HOURLY])
    ctx.witness(TOOLS + "test_history_reads_original_run_definition_after_future_goal_update",
                "after a new goal the history still shows the version, the goal and the rule that ran")
    missing = s.one(s.a, look(id=999999))
    ctx.check("a schedule that does not exist is told apart from another person's",
              refused(missing, "invalid_arguments") and "不存在" in missing["message"])
    unnamed = s.create(s.a, "PRIVATE_LABEL_GOAL", FAR)["id"]
    shown = s.one(s.a, yuki("automation list"))["output"]
    ctx.check("the chat list shows an unnamed schedule by its number, never by its request",
              f"自动化 #{unnamed}" in shown and "PRIVATE_LABEL_GOAL" not in shown)
    s.one(s.a, schedule("cancel", id=target))


def deliveries(ctx, s, peer):
    """The history tells the receipt of a message apart from how the run ended."""
    acks = {"succeeded": {"status": "ok", "retcode": 0, "data": {"message_id": 5301}},
            "failed": {"status": "failed", "retcode": 100, "data": None},
            "uncertain": {"status": "ok", "retcode": 0, "data": {}},
            "executing": {"status": "ok", "retcode": 0, "data": {"message_id": 5302}}}
    for state, ack in acks.items():
        goal = f"发送一次结果（{state}）"
        target = s.create(s.a, goal, SOON)["id"]
        _, q = s.due(goal)
        s.number += 1
        key = f"node-call-{s.number}"
        s.reply(q, calls=[(key, "send", {"text": "结果在这里"})])
        call = s.outgoing(peer)
        if state == "executing":
            # Nobody has answered the send yet: an administrator reads the history meanwhile.
            seen, status = s.one(s.b, look(id=target, history=True)), s.runs(target)[0][1]
        peer.send({"echo": call["echo"], **ack})
        _, q = s.take(lambda body: any(m.get("tool_call_id") == key for m in body["messages"]))
        s.reply(q, "已处理")
        s.settled(target, "succeeded")
        if state != "executing":
            seen, status = s.one(s.a, look(id=target, history=True)), s.runs(target)[0][1]
        run = seen["runs"][0]
        name = f"the history of a run whose message is {state} counts that message and keeps the run's own status"
        ctx.equal(name, [run["status"], *(run["delivery"][part] for part in
                                          ("confirmed_parts", "failed_parts", "unconfirmed_parts"))],
                  [status, int(state == "succeeded"), int(state == "failed"), int(state in ("uncertain", "executing"))])
        ctx.witness("tests/integration/test_automation_delivery_history.py::"
                    f"test_history_uses_original_send_receipt_without_changing_lifecycle[{state}]", name)


def accepted(ctx, s):
    """A Work a run accepted goes on when its schedule is paused or cancelled, and the schedule keeps its future."""
    for action, trigger in (("pause", SOON), ("cancel", SOON), ("pause", HOURLY)):
        kind = f"{action} of a {'one-time' if trigger is SOON else 'recurring'} schedule"
        goal = f"接受后继续（{kind}）"
        target = s.create(s.a, goal, trigger)["id"]
        if trigger is HOURLY:
            s.one(s.a, schedule("run_now", id=target))
        work = s.waiting(goal, 1)
        again, q = s.take(lambda body: work in json.dumps(body["messages"]))
        found, = origins(again, target)
        run, = s.runs(target)
        ctx.equal(f"{kind}: the woken Work is told the run it came from",
                  [found["occurrence"], found["definition_version"], instant(found["scheduled_for"])],
                  [run[0], run[2], run[3]])
        original = s.rows("SELECT * FROM work_nodes WHERE id=?", work)
        done = s.one(s.a, schedule(action, id=target))
        name = f"{kind}: the accepted Work is not touched"
        ctx.equal(name, [done["changed"], s.rows("SELECT * FROM work_nodes WHERE id=?", work)], [True, original])
        s.finish(q)
        run = s.settled(target, "succeeded")
        status, due, _, count, _ = s.plan(target)
        ctx.equal(f"{kind}: the Work completes its own run",
                  [s.rows("SELECT status FROM work_nodes WHERE id=?", work), run[5], count, s.sends(run[4])],
                  [[("completed",)], work, 1, 0])
        ends = f"{kind}: what is left of the schedule"
        if trigger is SOON:
            ctx.equal(ends, [status, due], ["completed" if action == "pause" else "cancelled", None])
            ctx.witness(LIFECYCLE + f"test_schedule_management_preserves_already_accepted_work[{action}]",
                        name, f"{kind}: the Work completes its own run", ends)
        else:
            ctx.check(ends, status == "paused" and due > run[3])
        if action == "cancel":
            continue
        resumed = s.one(s.a, schedule("resume", id=target))
        time.sleep(1.2)
        after = f"{kind}: resuming neither moves the next time nor runs again"
        ctx.equal(after, [resumed["changed"], s.plan(target)[:2], s.runs(target), len(s.held)],
                  [trigger is HOURLY, ("active", due) if trigger is HOURLY else ("completed", None), [run], 0])
        ctx.witness(LIFECYCLE + "test_occurrence_finished_while_paused_keeps_real_remaining_schedule"
                    f"[{'trigger1' if trigger is HOURLY else 'None'}]",
                    name, f"{kind}: the Work completes its own run", ends, after)
        if trigger is HOURLY:
            s.one(s.a, schedule("cancel", id=target))

    goal = "被取消的一次"
    target = s.create(s.a, goal, HOURLY)["id"]
    s.one(s.a, schedule("run_now", id=target))
    _, q = s.due(goal)
    (started,), _, q = s.step(q, task("start", goal="会被取消的工作"))
    s.number += 1
    s.reply(q, calls=[(f"node-call-{s.number}", *task("cancel", id=started["work_id"], text="不再需要"))])
    run = s.settled(target, "cancelled")
    status, due, _, count, _ = s.plan(target)
    ctx.check("a cancelled run is counted and leaves the next one planned",
              status == "active" and count == 1 and due > run[3])
    s.one(s.a, schedule("cancel", id=target))
    ctx.witness(LIFECYCLE + "test_cancelled_occurrence_does_not_cancel_next_recurring_arrangement",
                "a cancelled run is counted and leaves the next one planned")


def goal_once(ctx, s):
    """A Work that goes on is told its goal once, as it is now, and nothing of what its schedule was changed to."""
    goal, current, later = "原来安排的完整目标", "已经核实原资料；继续更新后的工作目标", "下次安排的新要求"
    target = s.create(s.a, goal, HOURLY)["id"]
    s.one(s.a, schedule("run_now", id=target))
    _, q = s.due(goal)
    (started, _), _, q = s.step(q, task("start", goal="最初接纳的目标"), task("update", goal=current))
    work = started["work_id"]
    s.number += 1
    s.reply(q, calls=[(f"node-call-{s.number}", "wait", {"for": [{"seconds": 3}]})])
    s.until(lambda: s.rows("SELECT 1 FROM work_waits WHERE work=? AND state!='proposed'", work))
    planned, = s.runs(target)
    s.one(s.a, schedule("update", id=target, goal=later, trigger=HOURLY))
    body, q = s.take(lambda body: work in json.dumps(body["messages"]))
    item, = origins(body, target)
    held = [part for block in blocks(body) for part in block.get("materials", [block]) if part.get("work_id") == work]
    host = [m["content"] for m in body["messages"] if "<runtime_context>" in str(m.get("content"))
            or str(m.get("content")).startswith("继续原 Work")]
    ctx.equal("a Work that goes on is told its goal once, as it is now, with the run it came from",
              [[part["goal"] for part in held], "\n".join(host).count(current), item["occurrence"], item["schedule_id"]],
              [[current], 1, planned[0], target])
    ctx.check("what the schedule was changed to meanwhile is not told to it", not any(later in text for text in host))
    s.finish(q)
    done = s.settled(target, "succeeded")
    ctx.equal("it ends its original run, each request paid once, and sends nothing",
              [done[0], done[2], done[5], s.sends(planned[4]),
               s.rows("SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation "
                      "JOIN work_runs r ON r.execution=a.execution WHERE r.work=?", work)],
              [planned[0], planned[2], work, 0, [(3,)]])
    s.one(s.a, schedule("cancel", id=target))
    ctx.witness(CONTEXT + "test_resumed_work_has_one_current_goal_and_keeps_original_occurrence",
                "a Work that goes on is told its goal once, as it is now, with the run it came from",
                "what the schedule was changed to meanwhile is not told to it",
                "it ends its original run, each request paid once, and sends nothing")


ENDS = {"succeeded": "完成一次", "failed": "遇到已知错误的一次", "uncertain": "结果不明的一次"}


def endings(ctx, s):
    """How a run ended is kept as it was. Whatever it was, it used up the one run it had, and nothing runs again."""
    made = {status: s.create(s.a, goal, HOURLY, max_runs=1)["id"] for status, goal in ENDS.items()}
    going = {status: s.create(s.a, f"{ENDS[status]}，以后照旧", HOURLY)["id"] for status in ("failed", "uncertain")}
    for status in ("succeeded", "failed"):
        s.one(s.a, schedule("run_now", id=made[status]))
        _, q = s.due(ENDS[status])
        _, _, q = s.step(q, look(limit=1), look(id=made[status]), look(limit=2))
        q.put(REFUSED) if status == "failed" else s.reply(q, "x" * 20000)
        s.settled(made[status], status)
    s.one(s.a, schedule("run_now", id=going["failed"]))
    _, q = s.due(f"{ENDS['failed']}，以后照旧")
    q.put(REFUSED)
    run = s.settled(going["failed"], "failed")
    state, due, _, count, _ = s.plan(going["failed"])
    ctx.check("an error fails its run alone: the schedule goes on at its next time",
              state == "active" and count == 1 and due > run[3])
    return made, going


def lost(ctx, s, made, going):
    """The owner is killed while the request of two runs is out. What they did is not known, and not done again."""
    s.one(s.a, schedule("run_now", id=made["uncertain"]))
    _, q = s.due(ENDS["uncertain"])
    _, _, q = s.step(q, look(limit=1), look(id=made["uncertain"]), look(limit=2))
    s.one(s.a, schedule("run_now", id=going["uncertain"]))
    _, second = s.due(f"{ENDS['uncertain']}，以后照旧")
    return q, second


def recovered(ctx, s, made, going):
    ends = {status: s.settled(target, status) for status, target in made.items()}
    late = s.settled(going["uncertain"], "uncertain")
    state, due, _, count, _ = s.plan(going["uncertain"])
    time.sleep(1.5)
    ctx.equal("a run cut off by a lost process is uncertain once, was paid once and is not made again",
              [s.runs(going["uncertain"]), s.paid(late[4]), s.sends(late[4]), count, state, due > late[3],
               any(ENDS["uncertain"] in json.dumps(body["messages"][-1], ensure_ascii=False) for body, _ in s.held)],
              [[late], 1, 0, 1, "active", True, False])
    ctx.witness(LIFECYCLE + "test_unowned_interrupted_occurrence_records_unknown_once_without_model_replay",
                "a run cut off by a lost process is uncertain once, was paid once and is not made again")
    for status, target in made.items():
        run = ends[status]
        again = s.one(s.a, schedule("run_now", id=target))
        name = f"a run that ended {status} used up the only one: the schedule is completed and runs no more"
        ctx.equal(name, [again["changed"], s.plan(target)[0], s.plan(target)[1], s.plan(target)[3], s.runs(target),
                         s.paid(run[4]), s.rows("SELECT coalesce(sum(charged),0) FROM tool_charges WHERE execution=?", run[4]),
                         s.sends(run[4])],
                  [False, "completed", None, 1, [run], 2, [(3,)], 0])
        ctx.witness(LIFECYCLE + f"test_terminal_occurrence_consumes_explicit_max_runs_once[{status}]", name)


def people(ctx, s):
    """A run needs its own creator to be enabled; the person they were merged into does not stand in."""
    goal = "停用期间不执行"
    target = s.create(s.c, goal, FAR, max_runs=1)["id"]
    s.op("person", "set-enabled", s.c, "false")
    s.one(s.b, schedule("run_now", id=target))
    run = s.settled(target, "blocked")
    ctx.equal("a blocked run buys nothing and does not use up the only run",
              [s.paid(run[4]), s.plan(target)[0], s.plan(target)[3]], [0, "blocked", 0])
    s.op("person", "set-enabled", s.c, "true")
    resumed = s.one(s.c, schedule("resume", id=target))
    _, q = s.due(goal)
    s.reply(q, "完成")
    again = s.settled(target, "succeeded", 2)
    status, due, _, count, _ = s.plan(target)
    ctx.equal("once resumed the schedule runs its one time and is completed",
              [resumed["changed"], again[0] != run[0], s.paid(again[4]), status, count, due],
              [True, True, 1, "completed", 1, None])
    ctx.witness(LIFECYCLE + "test_blocked_occurrence_does_not_consume_max_runs",
                "a blocked run buys nothing and does not use up the only run",
                "once resumed the schedule runs its one time and is completed")

    before, edited = [row["id"] for row in s.turn(
        s.d, [schedule("create", goal="合并前的安排", trigger=FAR), schedule("create", goal="停用后修改", trigger=FAR)])[0]]
    s.op("person", "merge", s.d, s.c)
    newer = s.create(s.d, "合并后的安排", FAR, name="original actor after merge")["id"]
    owner = lambda target: s.rows("SELECT owner FROM schedules WHERE id=?", target)[0][0]
    ctx.equal("a merged person's new schedule is still their own", owner(newer), s.d)
    s.op("person", "set-enabled", s.d, "false")
    (own, update), _ = s.turn(
        s.c, [schedule("create", goal="合并目标自己的安排", trigger=FAR),
              schedule("update", id=edited, goal="updated business material", trigger=FAR)],
        lambda out: [schedule("run_now", id=target) for target in (before, newer, edited, out[0][0]["id"])])
    _, q = s.due("合并目标自己的安排")
    s.reply(q, "完成")
    done = s.settled(own["id"], "succeeded")
    stopped = {target: s.settled(target, "blocked") for target in (before, newer, edited)}
    ctx.equal("the disabled person's runs are blocked unpaid while the merged person's own run succeeds",
              [[s.paid(stopped[target][4]) for target in (before, newer)], s.paid(done[4])], [[0, 0], 1])
    ctx.equal("the merged person may edit the disabled person's schedule, which stays theirs and stays blocked",
              [update["goal"], owner(edited), update["owner"], s.paid(stopped[edited][4])],
              ["updated business material", s.d, s.d, 0])
    ctx.witness(SOURCE + "test_after_merge_creation_keeps_raw_actor_and_does_not_borrow_root",
                "a merged person's new schedule is still their own",
                "the disabled person's runs are blocked unpaid while the merged person's own run succeeds")
    ctx.witness(SOURCE + "test_live_family_member_can_edit_disabled_source_without_reassigning_execution",
                "the merged person may edit the disabled person's schedule, which stays theirs and stays blocked")


def commands(ctx, s):
    """Yuki's management commands in a due run: the creator's rights as they are now, and nothing that needs
    the person's own message."""
    def value():
        return s.one(s.b, yuki(f"config get {KEY}"))["output"]

    before = value()
    s.create(s.b, "一会儿把每次最多发几条改成 7", SOON)
    _, q = s.due("一会儿把每次最多发几条改成 7")
    s.op("person", "set-admin", s.b, "false")
    (denied, opened), = s.rounds(q, [yuki(f"config set {KEY} 7"), yuki("model show")])
    s.op("person", "set-admin", s.b, "true")
    ctx.check("a creator who is no longer an administrator changes nothing global, and may still read",
              refused(denied, "superuser_required") and "main" in json.dumps(opened) and value() == before)
    ctx.witness(MANAGE + "test_the_creators_authority_is_the_current_one",
                "a creator who is no longer an administrator changes nothing global, and may still read")

    s.create(s.c, "一会儿把每次最多发几条改成 7（成员）", SOON)
    _, q = s.due("一会儿把每次最多发几条改成 7（成员）")
    (denied, opened), = s.rounds(q, [yuki(f"config set {KEY} 7"), yuki(f"config get {KEY}")])
    ctx.check("a member's schedule changes nothing global, and reads the value as it is",
              refused(denied, "superuser_required") and "10" in opened["output"] and value() == before)
    ctx.witness(MANAGE + "test_a_members_schedule_changes_nothing_global",
                "a member's schedule changes nothing global, and reads the value as it is")

    lines = ["work resume unknown", "plugin retry 7", "person create 示例", "operation retry dream:unknown",
             "operation cancel dream:unknown", "memory add 记住一条", "preference set language english",
             "memory merge 1 2", "memory embedding purge-old", "memory self-reflection run",
             "memory dream cancel unknown", "secret delete TEST_TOKEN", "skill edit 周报 1\n内容", "skill delete 周报",
             "session new", "session compact", "session stop", "automation cancel 2", "automation run 2",
             "delegation stop unknown", "environment snapshot", "environment restore unknown"]
    s.create(s.b, "一会儿看看状态", SOON)
    _, q = s.due("一会儿看看状态")
    (status,), results = s.rounds(q, [yuki("status")], [yuki(line) for line in lines])
    ctx.check("a due run reads the status and the running version", "版本" in status["output"])
    ctx.equal("a due run is refused every command that needs the person's own message",
              [line for line, item in zip(lines, results, strict=True) if not refused(item, "own_message_required")], [])
    ctx.equal("a refused command asks nobody to confirm it", s.rows("SELECT count(*) FROM chat_commands WHERE state='asked'"),
              [(0,)])
    text = s.one(s.b, yuki("help work cancel"))["output"]
    ctx.check("the help of such a command says that a schedule cannot run it",
              "本人" in text and "定时" in text and "确认后" not in text)
    ctx.witness(MANAGE + "test_automatic_effects_use_the_same_source_rule_across_domains",
                "a due run reads the status and the running version",
                "a due run is refused every command that needs the person's own message",
                "a refused command asks nobody to confirm it",
                "the help of such a command says that a schedule cannot run it")


def directory(ctx, s):
    """More schedules than one page holds: every one is listed, no request is."""
    goals = [f"PRIVATE_GOAL_{at}" for at in range(104)]
    made = s.turn(s.c, *([schedule("create", goal=goal, trigger=FAR) for goal in goals[at:at + 26]]
                         for at in range(0, 104, 26)))
    last = made[-1][-1]["id"]
    total = s.rows("SELECT count(*) FROM schedules")[0][0]
    (page, tail, denied), = s.turn(s.a, [look(limit=102), look(limit=102, cursor="102"), look(id=last)])
    ctx.equal("a page of 102 schedules names the next one, which holds the rest",
              [len(page["schedules"]), page["next_cursor"], len(tail["schedules"]), tail.get("next_cursor")],
              [102, "102", total - 102, None])
    detail = s.one(s.c, look(id=last))
    ctx.check("the pages hold no request; its creator reads it and another person does not",
              "PRIVATE_GOAL" not in json.dumps([page, tail]) and detail["goal"].startswith("PRIVATE_GOAL")
              and refused(denied, "permission_denied"))
    ctx.witness(TOOLS + "test_global_list_over_100_remains_paged_but_full_goal_is_owner_only",
                "a page of 102 schedules names the next one, which holds the rest",
                "the pages hold no request; its creator reads it and another person does not")


def lifecycle(ctx, s, target):
    """The two tools over one schedule. No task may start in this boot, so a run asked for stays asked for."""
    original = s.plan(target)
    listed = s.listed(s.a, target)
    (updated,), (detail,), (paused,) = s.turn(
        s.a, [schedule("update", id=target, goal="同一安排", trigger=HOURLY, name="same owned schedule, new version")],
        [look(id=target)], [schedule("pause", id=target)])
    states = [s.plan(target)[0]]
    s.one(s.a, schedule("resume", id=target))
    states.append(s.plan(target)[0])
    (queued,), (history,) = s.turn(s.a, [schedule("run_now", id=target)], [look(id=target, history=True)])
    ctx.equal("one schedule keeps its number and its owner through a new version, a pause and a resume",
              [[row["id"] for row in listed], updated["id"], detail["id"], updated["version"] != original[2],
               s.rows("SELECT owner FROM schedules WHERE id=?", target), paused["changed"], states],
              [[target], target, target, True, [(s.a,)], True, ["paused", "active"]])
    ctx.equal("a run asked for is queued and is no run yet", [queued["status"], history], ["queued", {"runs": []}])
    (first,), (second,) = s.turn(s.a, [schedule("cancel", id=target)], [schedule("cancel", id=target)])
    row, = s.listed(s.a, target)
    ctx.equal("a schedule cancelled twice is cancelled, stays listed and never ran",
              [first["changed"], outcome.state(second), row["status"], s.runs(target)],
              [True, "confirmed", "cancelled", []])
    late = s.one(s.a, schedule("update", id=target, goal="太晚了", trigger=HOURLY))
    ctx.check("an ended schedule says that it cannot be changed",
              refused(late, "invalid_arguments") and "已经结束" in late["message"])
    # Upstream's tool service answers invalid_arguments; its kernel, like this one, refuses before the service.
    bad = [look(view="create"), look(view="get", id=target), look(automation_id=target),
           look(id=target, history=True, status="all"), look(match_task={})]
    answers = s.turn(s.a, bad)[0]
    ctx.equal("a field the query does not have is refused, never ignored",
              [item.get("error") for item in answers], ["tool_input_validation_failed"] * len(bad))
    # What the model reads is the kernel's code in both (upstream validate_call_result runs before the tool service).
    ctx.witness(TOOLS + "test_query_and_manage_use_original_task_version_owner_and_receipts",
                "one schedule keeps its number and its owner through a new version, a pause and a resume",
                "a run asked for is queued and is no run yet",
                "a schedule cancelled twice is cancelled, stays listed and never ran",
                "a field the query does not have is refused, never ignored")
    for at in range(4):
        ctx.witness("tests/unit/test_automation_tool_parameters.py::"
                    f"test_query_no_longer_silently_ignores_inactive_fields[arguments{at}]",
                    "a field the query does not have is refused, never ignored")


def caps(ctx, s, idle, busy):
    """A cap below what already ran ends the future and leaves the run in progress alone."""
    lowered = s.one(s.a, schedule("update", id=idle, goal="已经运行三次（空闲）", trigger=HOURLY, max_runs=2))
    ctx.equal("a cap below the count completes an idle schedule at once",
              [lowered["run_count"], lowered["status"], lowered.get("next_due_utc_ms")], [3, "completed", None])
    s.one(s.a, schedule("run_now", id=busy))
    _, q = s.due("已经运行三次（运行中）")
    during = s.one(s.b, schedule("update", id=busy, goal="已经运行三次（运行中）", trigger=HOURLY, max_runs=2))
    states = [run[1] for run in s.runs(busy)]
    s.reply(q, "完成")
    s.settled(busy, "succeeded")
    status, due, _, count, _ = s.plan(busy)
    ctx.equal("a cap below the count waits for the run in progress, then completes the schedule",
              [during["run_count"], during["status"], states, status, count, due],
              [3, "active", ["running"], "completed", 4, None])
    for running, name in ((False, "a cap below the count completes an idle schedule at once"),
                          (True, "a cap below the count waits for the run in progress, then completes the schedule")):
        ctx.witness(STORE + "test_lowered_occurrence_cap_finishes_future_without_cancelling_accepted_run"
                    f"[{running}]", name)


class Lost(Exception):
    """Leaving the owner's context with an error kills it, as a lost process is."""


def run(ctx, helpers, model):
    s = calendar(ctx, helpers, model)
    s.reply = helpers["answer"]
    with s.svc.running(environment=s.env), closing(
            Peer(s.svc.address, "100", s.env["YUKI_SCHEDULE_PEER"])) as peer:
        s.group(peer)
        activation(ctx, s, peer)
        quiet(ctx, s, peer)
        zones(ctx, s)
        edits(ctx, s)
        readers(ctx, s)
        deliveries(ctx, s, peer)
        accepted(ctx, s)
        commands(ctx, s)
        people(ctx, s)
        directory(ctx, s)
        idle = s.create(s.a, "已经运行三次（空闲）", HOURLY)["id"]
        busy = s.create(s.a, "已经运行三次（运行中）", HOURLY)["id"]
        managed = s.create(s.a, "同一安排", HOURLY)["id"]
        first = "原始完整目标"
        waiting = s.create(s.a, first, HOURLY, max_runs=2)["id"]
        s.one(s.a, schedule("run_now", id=waiting))
        # Long enough that the owner stops before the wait ends.
        work = s.waiting(first, 5)
    with closing(sqlite3.connect(s.svc.data / "core.sqlite")) as db, db:
        db.execute("UPDATE schedules SET run_count=3 WHERE id IN(?,?)", (idle, busy))
    planned = s.runs(waiting)[0]
    with s.svc.running(environment={**s.env, "AUTOMATION_ENABLED": "false"}):
        # A switched-off future is no gate on a Work already accepted.
        q = s.woken(work)
        changed = s.one(s.a, schedule("update", id=waiting, goal="未来新目标", trigger=HOURLY))
        ctx.equal("a new goal beside a waiting run changes neither its version, its text nor the planned time",
                  [changed["next_due_utc_ms"], changed["version"], s.runs(waiting)[0][2],
                   s.rows("SELECT goal FROM schedule_versions WHERE schedule=? AND version=1", waiting)],
                  [planned[3], 2, 1, [(first,)]])
        ctx.equal("a waiting run stays the only one", s.runs(waiting), [planned[:5] + (work,)])
        s.finish(q)
        done = s.settled(waiting, "succeeded")
        status, due, _, count, _ = s.plan(waiting)
        ctx.check("the waiting Work ends its own run with schedules switched off",
                  done[0] == planned[0] and done[2] == 1 and count == 1 and due > planned[3] and status == "active")
        lifecycle(ctx, s, managed)
    with s.svc.running(environment=s.env):
        s.one(s.a, schedule("run_now", id=waiting))
        _, q = s.due("未来新目标")
        s.reply(q, "未来新目标完成")
        again = s.settled(waiting, "succeeded", 2)
        ctx.equal("the next run has the new version and an instant of its own, and is the last one allowed",
                  [again[2], again[3] != planned[3], s.plan(waiting)[0], s.plan(waiting)[3],
                   s.sends(planned[4]) + s.sends(again[4])], [2, True, "completed", 2, 0])
        ctx.witness(LIFECYCLE + "test_waiting_occurrence_keeps_original_version_and_current_work_recovery",
                    "a new goal beside a waiting run changes neither its version, its text nor the planned time",
                    "a waiting run stays the only one",
                    "the waiting Work ends its own run with schedules switched off",
                    "the next run has the new version and an instant of its own, and is the last one allowed")
        caps(ctx, s, idle, busy)
        goal_once(ctx, s)
        made, going = endings(ctx, s)
    try:
        with s.svc.running(environment=s.env):
            out = lost(ctx, s, made, going)
            raise Lost
    except Lost:
        for q in out:
            q.put(None)
    with s.svc.running(environment=s.env):
        recovered(ctx, s, made, going)
