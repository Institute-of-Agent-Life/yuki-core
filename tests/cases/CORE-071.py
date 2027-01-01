"""Schedule receipts and the cross-scope failed Work cancellation path on Main."""
import os
import runpy
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tests.harness import abandon_nodes, fallback_notice, schedule_nodes, watchdog_nodes
from tests.peers.onebot.peer import Peer
from tests.peers.chat.recorder import Recorder


def schedules(ctx, s, model):
    def manage(**args):
        return s.tool(model, "manage_schedule", args)

    weekly = {"type": "weekly", "hour": 10, "minute": 5, "weekdays": [1, 7], "timezone": "Asia/Taipei"}
    # Avoid a near calendar boundary by keeping positive calendar examples in CORE-018.
    rule = {"type": "after", "seconds": 3600}
    created = manage(action="create", goal="按时提醒", name="提醒", trigger=rule, max_runs=2)
    target = created["id"]
    ctx.equal("only a saved schedule has a persisted confirmation and no early occurrence",
              [created["confirmation"], created["run_count"], s.rows("SELECT count(*) FROM schedule_occurrences")],
              ["persisted", 0, [(0,)]])
    kept = manage(action="update", id=target, goal="按时提醒我", trigger=rule)
    ctx.equal("update retains omitted options and the original relative due",
              [kept["confirmation"], kept["name"], kept["max_runs"], kept["next_due_utc_ms"]],
              ["persisted", "提醒", 2, created["next_due_utc_ms"]])
    cleared = manage(action="update", id=target, goal="按时提醒我", trigger=rule, name=None, max_runs=None)
    ctx.equal("explicit null clears label and cap in storage",
              [cleared.get("name"), cleared.get("max_runs"), s.rows(
                  "SELECT v.name,s.max_runs FROM schedules s JOIN schedule_versions v ON s.id=v.schedule "
                  "AND s.version=v.version WHERE s.id=?", target)], [None, None, [(None, None)]])
    bad = [{"type": "after", "seconds": 0}, {"type": "interval", "seconds": 0},
           {"type": "once", "local_datetime": "2099-01-01T09:00:00"},
           {"type": "daily", "hour": 24, "minute": 0}, {"type": "daily", "hour": 7, "minute": 60},
           dict(weekly, weekdays=[]), dict(weekly, weekdays=[0]), dict(weekly, weekdays=[8]),
           dict(weekly, seconds=1), {"type": "interval"}, dict(rule, local_datetime="2099-01-01T12:00:00Z")]
    for trigger in bad:
        s.tool(model, "manage_schedule", {"action": "create", "trigger": trigger, "goal": "拒绝越界安排"}, ok=False)
    for partial in ({"goal": "仅给目标"}, {"trigger": rule}):
        s.tool(model, "manage_schedule", {"action": "update", "id": target, **partial}, ok=False)
    ctx.equal("mixed and incomplete triggers do not persist any schedule or version",
              s.rows("SELECT id,version,run_count FROM schedules"), [(target, 3, 0)])
    return {"id": target, "rejected_shapes": len(bad), "revision": 3}


def abandon(ctx, s, model, helpers):
    answer = helpers["answer"]
    event = s.human("启动并记录失败原因", s.a)
    _, q = s.wire(model)
    answer(q, calls=[("start", "manage_task", {"action": "start", "goal": "原人员任务"})])
    wire, q = s.wire(model)
    target = helpers["result"](wire, "start")["work_id"]
    answer(q, calls=[("fail", "manage_task", {"action": "fail", "id": target, "text": "未能完成"})])
    s.until(lambda: s.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", target))
    original = s.rows("SELECT principal,entry,goal FROM work_nodes WHERE id=?", target)
    args = {"action": "cancel", "id": target, "text": "do not copy this model text"}
    s.tool(model, "manage_task", args, actor=s.c, ok=False)
    ctx.equal("an unrelated non-admin cannot abandon the task", s.rows(
        "SELECT status FROM work_nodes WHERE id=?", target), [("failed",)])
    receipt = s.tool(model, "manage_task", args, actor=s.b)
    ctx.equal("current superuser in direct private Main can abandon a failed task",
              receipt["status"], "cancelled")
    ctx.equal("abandonment preserves the source, owner and goal", s.rows(
        "SELECT principal,entry,goal FROM work_nodes WHERE id=?", target), original)
    ctx.equal("only the fixed reason is recorded", s.rows(
        "SELECT reason FROM work_admin_metadata WHERE work=?", target), [("superuser_abandoned",)])
    return {"source": event, "target": target, "status": receipt["status"]}



def watchdog(ctx, s, model, helpers):
    """Only the stopped fixture writer injects the runner interruption."""
    answer = helpers["answer"]
    env = {**os.environ, "YUKI_REPORT_PEER": "offline-report"}
    with (s.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
        cfg.write(f'\n[qq]\nnamespace="schedule"\ndesignated_ingress="100"\n[[qq.bots]]\n'
                  f'self_id="100"\nstage="{s.bot["assignment"]}"\ntoken_env="YUKI_REPORT_PEER"\n')
    with s.svc.running(environment=env):
        event = s.human("准备一次停机恢复报告", s.a)
        _, q = s.wire(model)
        answer(q, calls=[("prepare", "manage_task", {"action": "start", "goal": "恢复测试"})])
        wire, q = s.wire(model)
        target = helpers["result"](wire, "prepare")["work_id"]
        answer(q, calls=[("interrupt", "manage_task", {"action": "fail", "id": target, "text": "测试结束"})])
        s.until(lambda: s.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", target))
        execution, entry = s.rows("SELECT owner_execution,entry FROM work_nodes WHERE id=?", target)[0]
    with closing(sqlite3.connect(s.svc.data / "core.sqlite")) as db, db:
        db.execute("UPDATE work_nodes SET status='active',summary=NULL,terminal_operation=NULL WHERE id=?", (target,))
        db.execute("UPDATE executions SET state='held',cancelled=0 WHERE id=?", (execution,))
        db.execute("UPDATE main_turns SET diagnostic='runner_interrupted' WHERE execution=?", (execution,))
    started = "SELECT count(*) FROM proactive_turns WHERE started IS NOT NULL"
    with s.svc.running(environment={**env, "WATCHDOG_CHECK_INTERVAL_SECONDS": "1"}):
        s.until(lambda: s.rows("SELECT 1 FROM proactive_turns WHERE person=? AND reason='route_none'", s.a))
        ctx.equal("no report candidate without a private grant", s.rows(started), [(0,)])
    with s.svc.running(environment={**env, "WATCHDOG_CHECK_INTERVAL_SECONDS": "0"}):
        s.op("main", "proactive-route", s.a, entry)
        ctx.equal("private grant names only its recipient", s.rows("SELECT person,entry FROM proactive_routes WHERE enabled"),
                  [(s.a, entry)])
        time.sleep(1.15)
        ctx.equal("an explicit zero disables all periodic dispatch", s.rows(started), [(0,)])
    with s.svc.running(environment={**env, "WATCHDOG_CHECK_INTERVAL_SECONDS": "1"}), closing(
            Peer(s.svc.address, "100", env["YUKI_REPORT_PEER"])) as peer:
        wire, q = s.wire(model)
        ctx.check("watchdog starts a private report turn", "stopped_tasks" in str(wire["messages"]) and "恢复测试" in str(wire["messages"]))
        answer(q, calls=[
            ("off-target", "send", {"target": {"person_id": s.b}, "text": "不得转发"}),
            ("write", "manage_schedule", {"action": "create", "goal": "勿执行", "trigger": {"type": "after", "seconds": 3600}}),
            ("cancel", "manage_task", {"action": "cancel", "id": target, "text": "勿取消"})])
        wire, q = s.wire(model)
        ctx.equal("off-target, side effect and Work control each refuse with their own code",
                  [helpers["result"](wire, name)["error"] for name in ("off-target", "write", "cancel")],
                  ["permission_denied", "report_only_source", "work_control_unavailable"])
        answer(q, calls=[("report", "send", {"text": "任务意外中止，请确认是否继续。"})])
        delivery = s.deliver(peer, "send_private_msg", 71001)
        ctx.equal("the report reaches only the original private account", str(delivery["user_id"]), "200")
        wire, q = s.wire(model)
        s.confirmed_send(wire, "report", 71001, "person")
        answer(q)
        s.until(lambda: s.rows("SELECT 1 FROM proactive_turns WHERE person=? AND state='finished'", s.a))
    with s.svc.running(environment={**env, "WATCHDOG_CHECK_INTERVAL_SECONDS": "1"}):
        time.sleep(1.15)
        rows = s.rows("SELECT i.person,x.state,w.status FROM watchdog_issues i JOIN proactive_turns t ON t.id=i.turn "
                      "JOIN executions x ON x.id=t.execution JOIN work_nodes w ON w.id=json_extract(i.facts,'$.work_id')")
        ctx.equal("restart does not duplicate a notification or cancel the task", rows, [(s.a, "completed", "active")])
        s.op("main", "proactive-route", s.a)
        ctx.equal("withdrawn routes do not match any report", s.rows("SELECT count(*) FROM proactive_routes WHERE enabled"), [(0,)])
        ctx.write("proactive-delivery-dedup.json", {"recipient": s.a, "fixture_failure": execution, "states": rows})
        ctx.write("self-and-watchdog.json", {"fixture": "runner_interrupted", "receiver": delivery["user_id"], "reports": len(rows)})


def first(ctx, helpers, model):
    """The case's own scene, over the store CORE-018 begins with."""
    scene = helpers["Scene"](ctx)
    with (scene.svc.data / "yuki.toml").open("a", encoding="utf-8") as file:
        file.write(f'\n[main]\nendpoint="{model.url}"\nmodel="schedule-fixture"\nname="Yuki"\n'
                   'merge_ms=1\nroot_slots=12\nmax_input_units=1600000\nmax_output=512\n')
    with scene.svc.running():
        data = schedules(ctx, scene, model)
    with scene.svc.running():
        ctx.equal("a restart retains the schedule without an early run", scene.rows(
            "SELECT id,version,run_count FROM schedules"), [(data["id"], 3, 0)])
        ctx.write("abandon-seven-facts.json", abandon(ctx, scene, model, helpers))
        ctx.write("scheduled-runs.json", data)
    watchdog(ctx, scene, model, helpers)


def last(ctx, helpers, model):
    """Two short scenes, one after the other."""
    abandon_nodes.run(ctx, helpers, model)
    fallback_notice.run(ctx)


def run(ctx):
    helpers = runpy.run_path(str(ctx.root / "tests/cases/CORE-018.py"))

    def alone(scene):
        with Recorder() as model:
            scene(ctx, helpers, model)

    # Each has a store, an owner and a model peer of its own, so they share nothing but the clock.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for ended in [pool.submit(alone, scene) for scene in
                      (first, schedule_nodes.run, watchdog_nodes.run, last)]:
            ended.result()
