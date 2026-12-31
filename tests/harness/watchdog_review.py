"""What the review of the watchdog asked for, in the store its scenes leave behind: whose task a notice names, which
requests of a device it lists, what a process that died had sent, and a person who is reached in the App.

Upstream has no test of its own for most of these; the stuck delegations and the cut connections are its own."""
import json
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing
from urllib.request import Request, urlopen

from tests.harness.watchdog_nodes import INCIDENT, REFUSED, issues
from tests.peers.onebot.peer import Peer


def post(w, path, body, token=None):
    headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
    request = Request("http://" + w.s.svc.address + path, headers=headers,
                      data=json.dumps({"request_id": str(uuid.uuid4()), **body}).encode())
    with urlopen(request, timeout=10) as response:
        said = json.load(response)
    return said.get("data", said)


def fresh(w, at):
    """A schedule's failure that is over and comes back: a new problem."""
    key = w.fault(at, on=False)
    w.s.until(lambda: key not in w.keys(w.s.b))
    return w.fault(at)


def upgraded(ctx):
    """The ledger an upgrade makes of the old reports, by the migrations themselves over a small store."""
    files = {int(file.stem.split("_")[0]): file for file in (ctx.root / "migrations").glob("[0-9]*_*.sql")}
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        def reach(*versions):
            for version in versions:
                db.executescript(files[version].read_text(encoding="utf-8"))

        def put(table, **row):
            db.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))

        reach(*(version for version in sorted(files) if version < 236))
        # The rows below name only what the migration reads.
        db.executescript("PRAGMA foreign_keys=OFF; PRAGMA ignore_check_constraints=ON;")
        for person in ("admin", "former", "asked", "gone"):
            put("persons", id=person, name=person, admin=person == "admin")
        for number, work in enumerate(("again", "once", "erased"), 1):
            put("executions", id="own-" + work, source=number, original_actor="asked", state="completed")
            put("work_nodes", id=work, root=work, owner_execution="own-" + work, principal="asked", entry="e", budget="b",
                profile="{}", goal="g", status="active", updated=1)
        for run, work in (("first", "again"), ("second", "again"), ("only", "once"), ("last", "erased")):
            put("executions", id=run, origin="run-" + run, state="held")
            put("work_runs", execution=run, work=work, occurrence=run, kind="resume")
        reports = [("first", "admin"), ("only", "admin"), ("only", "former"), ("only", "asked"), ("only", "gone"),
                   ("last", "admin")]
        for number, (failure, person) in enumerate(reports):
            put("main_origins", ref=f"proactive:{number}", kind="self", conversation="e")
            put("watchdog_reports", origin=f"proactive:{number}", failure=failure, recipient=person, route_revision="r",
                category="runner_failed")
        put("invalidated_sources", source=3, subject="asked", watermark=2)
        put("person_forgets", watermark=1, requested="gone", members="[]")
        put("forgotten_people", person="gone", watermark=1)
        reach(236, 237)
        ctx.equal("an upgrade counts as told only the failure a Work still stands at, and keeps nothing of a forgotten person",
                  [db.execute("SELECT person,kind FROM proactive_turns ORDER BY id").fetchall(),
                   db.execute("SELECT person,issue_key FROM watchdog_issues ORDER BY person").fetchall()],
                  [[("admin", "watchdog"), ("admin", "watchdog"), ("former", "watchdog"), ("asked", "own_tasks"),
                    ("admin", "watchdog")],
                   [("admin", "work_failed:once:1"), ("asked", "own_work_failed:once:1"), ("former", "work_failed:once:1")]])
        for run, status in (("a", "completed"), ("b", "failed")):
            put("maintenance_dream_runs", plugin="p", revision="r", scope="s", run=run)
            db.execute("UPDATE maintenance_dream_runs SET status=? WHERE run=?", (status, run))
        reach(238)
        put("maintenance_dream_runs", plugin="p", revision="r", scope="s", run="c")
        db.execute("UPDATE maintenance_dream_runs SET status='failed' WHERE run='c'")
        ctx.equal("every Dream that ended says when, also one that failed",
                  db.execute("SELECT run,finished_at IS NULL,published_at IS NULL FROM maintenance_dream_runs "
                             "ORDER BY finished_at,rowid").fetchall(), [("a", 0, 0), ("b", 0, 1), ("c", 0, 1)])


def whose(ctx, w):
    """A row that names somebody else's task, as an upgrade may have left it, tells nothing of it."""
    s, work = w.s, w.second[0]
    before = w.turns(s.c, "own_tasks")
    w.edit(("INSERT OR REPLACE INTO watchdog_issues(person,issue_key,opened,facts,turn) SELECT ?1,'own_work_failed:'||work||':'||"
            "revision,1,json_object('work_id',work,'revision',revision),(SELECT id FROM proactive_turns WHERE person=?1 "
            "AND kind='own_tasks') FROM personal_work_revisions WHERE work=?2", s.c, work))
    w.route(s.c)
    s.until(lambda: w.turns(s.c, "own_tasks")[-1][0] != "pending")
    ctx.equal("a notice names no task but the person's own",
              [before, w.turns(s.c, "own_tasks"), w.quiet(1.3)],
              [[("pending", "route_none", 0)], [("finished", "cleared_before_start", 0)], True])
    w.route(s.c, False)


def requests(ctx, w):
    """Delegated runs that are stuck, each in its own way; what one asks its parent is listed by the ID stored here, and
    what only its terminal answers is not."""
    s, later = w.s, round(time.time() * 1000) + 3600000
    asking, unknown, refused, silent, young = (str(uuid.uuid4()) for _ in range(5))

    def record(work, state, at, control=None):
        out = [("INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,goal,status,updated) "
                "SELECT ?1,?1,owner_execution,principal,entry,budget,profile,'SECRET','active',?2 FROM work_nodes WHERE id=?3",
                work, at, w.mine[0]),
               ("INSERT INTO work_delegations(work,plugin,device,agent,relationship,scope,notify_turn_end,turn,state,created) "
                "VALUES(?,'agents',?,'claude','delegate','{}',0,'t',?,?)", work, str(uuid.uuid4()), state, at)]
        if control:
            out.append(("INSERT INTO work_native_controls(key,work,execution,turn,revision,intent,body,state,created) "
                        "SELECT 'op-'||?1,?1,owner_execution,'t','r','prompt','{\"text\":\"SECRET\"}',?2,?3 FROM work_nodes "
                        "WHERE id=?1", work, control, at))
        return out

    ask = ("INSERT INTO work_delegation_requests(work,turn,permission,kind,tool,answer_at,received,answer_state) "
           "VALUES(?,'t',?,'permission','Bash',?,1,'open')")
    w.edit(*record(asking, "waiting_parent", 1), (ask, asking, "rm -rf SECRET", "yuki_or_user"),
           (ask, asking, "SECRET terminal", "native_terminal"), *record(unknown, "running", 1, "unknown"),
           *record(refused, "running", 1, "refused"), *record(silent, "running", 1, "sent"),
           *record(young, "running", later, "unknown"))
    stored, = s.rows("SELECT id FROM agent_permission_ids WHERE work=? AND permission='rm -rf SECRET'", asking)[0]
    count = len(w.sent)
    block, _, q = w.notice()
    facts = issues(block)
    said, asked = json.dumps(block, ensure_ascii=False), facts[f"delegation_waiting_parent:{asking}"]
    ctx.equal("a waiting run's request is told by its stored ID, and one for its own terminal is not told",
              [[(item["permission_id"], item["kind"], item["tool"]) for item in asked["requests"]], asked["request_count"],
               "SECRET" in said], [[(str(stored), "permission", "Bash")], 1, False])
    w.tell(q, "几个委派卡住了", w.wire)
    stuck = "a control nobody confirmed, a run whose start was refused and a silent one are told at once, a young one is not"
    ctx.equal(stuck, [{f"operation_unconfirmed:op-{unknown}", f"delegation_orphaned:{refused}",
                       f"delegation_silent:{silent}:offline"} <= w.keys(s.b),
                      {f"operation_unconfirmed:op-{unknown}", f"delegation_orphaned:{refused}",
                       f"delegation_silent:{silent}:offline"} <= set(facts),
                      [key for key in w.keys(s.b) if young in key], len(w.sent) - count, "SECRET" in said],
              [True, True, [], 1, False])
    ctx.witness(INCIDENT + "test_delegation_stuck_shapes_are_detected", stuck)
    for work in (asking, unknown, refused, silent, young):
        w.edit(("UPDATE work_delegations SET state='cancelled' WHERE work=?", work),
               ("UPDATE work_native_controls SET state='settled' WHERE work=?", work),
               ("UPDATE work_nodes SET status='cancelled' WHERE id=?", work))


def gone(ctx, w):
    """The route is one Bot's; when that Bot is no longer Yuki's, no other one stands in for it."""
    s = w.s
    other = s.op("account", "open", "qq", "schedule", "101", 1, "--start", 1)["assignment"]
    place = str(uuid.uuid4())
    w.edit(("INSERT INTO entries(id,scope,actor_stage,bot_stage) SELECT ?,'private',actor_stage,? FROM entries WHERE id=?",
            place, other, w.entries[s.b]),
           ("UPDATE proactive_routes SET entry=?,enabled=1 WHERE person=?", place, s.b),
           ("UPDATE assignments SET status='ended',ended_at=2 WHERE id=?", other))
    count = len(w.sent)
    key = fresh(w, 3)
    w.last(s.b, "pending", "route_presence_unavailable", 0)
    waits = "a notice whose Bot is gone waits and costs no request, though the person is reachable by another"
    ctx.equal(waits, [w.quiet(), len(w.sent) - count], [True, 0])
    ctx.witness(INCIDENT + "test_a_route_whose_presence_is_gone_is_not_rerouted", waits)
    w.route(s.b)
    block, _, q = w.notice()
    ctx.check("it is told once the route is the Bot's that is there", key in issues(block))
    w.tell(q, "提醒 " + key, w.wire)


def cut(ctx, w):
    """The connection breaks while a message is on its way: nobody knows whether it arrived, and it is not sent again."""
    s = w.s

    def sends(q, text, arrive):
        """The calls that reach the platform; the last one is never answered."""
        s.number += 1
        call = f"node-call-{s.number}"
        w.answer(q, calls=[(call, "send", {"text": text})])
        for _ in range(arrive):
            w.locator += 1
            s.deliver(w.wire, "send_private_msg", w.locator)
        s.outgoing(w.wire)
        w.wire.close()
        w.wire = w.peer().__enter__()
        return s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))[1]

    def ended():
        w.over(s.b)
        return s.rows("SELECT id,state,reason,attempts,result FROM proactive_turns WHERE person=? "
                      "ORDER BY rowid DESC LIMIT 1", s.b)[0]

    fresh(w, 4)
    q = sends(w.notice()[2], "notice", 0)
    q.put(REFUSED)
    _, *turn, _ = ended()
    once = "a send whose fate is unknown is not sent again, though the model failed after it"
    ctx.equal(once, [turn, w.quiet(3.3)], [["unknown", "delivery_unknown", 1], True])
    ctx.witness(INCIDENT + "test_unknown_send_then_model_failure_is_not_resent", once)

    for whole, at in ((False, 5), (True, 6)):
        after = " after a whole one" if whole else ""
        fresh(w, at)
        _, _, q = w.notice()
        if whole:
            s.number += 1
            call = f"node-call-{s.number}"
            w.answer(q, calls=[(call, "send", {"text": "FULL"})])
            w.locator += 1
            s.deliver(w.wire, "send_private_msg", w.locator)
            _, q = s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))
        w.answer(sends(q, "FIRST\nLOSE\nLAST", 1), "说完了")
        turn, state, reason, _, result = ended()
        deliveries = json.loads(result)["deliveries"]
        name = f"a send cut off half way{after} is settled from its receipts"
        ctx.equal(name, [state, reason, len(deliveries), [[part["status"] for part in item["parts"]] for item in deliveries
                                                          if item["status"] == "partial"]],
                  ["finished" if whole else "unknown", None if whole else "partial_delivery", 1 + whole,
                   [["succeeded", "unknown", "not_sent"]]])
        w.edit(("UPDATE proactive_turns SET state='running',reason=NULL,result=NULL WHERE id=?", turn))
        _, again, _, _, result = ended()
        same = f"settling it again{after} says the same, and nothing more is sent"
        ctx.equal(same, [again, json.loads(result)["deliveries"], w.quiet()], [state, deliveries, True])
        key = fresh(w, at + 2)
        block, _, q = w.notice()
        only = f"the next notice{after} tells the new problem alone, not the one that was cut off"
        ctx.equal(only, set(issues(block)), {key})
        w.tell(q, "提醒 " + key, w.wire)
        ctx.witness(INCIDENT + f"test_split_send_settlement_and_restart[{whole}-unknown]", name, same, only)


def receipts(ctx, w):
    """A send that went out another way than QQ counts by what became of it; a picture asked for alone tells nothing."""
    s = w.s
    turn, run = s.rows("SELECT id,execution FROM proactive_turns WHERE person=? AND reason='no_delivery' ORDER BY rowid "
                       "LIMIT 1", s.b)[0]

    def settled(*changes):
        w.edit(*changes, ("UPDATE proactive_turns SET state='running',reason=NULL WHERE id=?", turn))
        w.over(s.b)
        return s.rows("SELECT state,reason FROM proactive_turns WHERE id=?", turn)[0]

    sent = "UPDATE operations SET state=?,result='{}',payload=? WHERE namespace=? AND operation_id='elsewhere'"
    words = json.dumps({"text": "提醒"}, ensure_ascii=False)
    unknown = settled(("INSERT INTO operations(namespace,operation_id,action,target,payload,state) "
                       "VALUES(?,'elsewhere','external','send',?,'unknown')", run, words))
    arrived = settled((sent, "confirmed", words, run))
    picture = settled(
        (sent, "confirmed", '{"sticker":{"goal":"笑"}}', run),
        ("INSERT INTO social_plans(namespace,operation_id,actor,entry,stage,native_target,scope,window) "
         "SELECT ?1,'elsewhere','a',d.id,d.bot_stage,'201','private',1 FROM entries d WHERE d.id=?2", run, w.entries[s.b]),
        ("INSERT INTO social_images(namespace,operation_id,child,goal,emotion,actor,stage,entry,window,owner,digest,state) "
         "SELECT ?1,'elsewhere','elsewhere','笑','','a',d.bot_stage,d.id,1,'none','none','failed' FROM entries d WHERE d.id=?2",
         run, w.entries[s.b]))
    ctx.equal("a notice is settled by every way its send went out, and a picture alone is no delivery",
              [unknown, arrived, picture],
              [("unknown", "delivery_unknown"), ("finished", None), ("failed", "no_delivery")])


def elsewhere(ctx, w):
    """A person whose place is the App is told there."""
    s = w.s
    code = s.op("personal", "issue", s.b, str(uuid.uuid4()), "chat", name="a pairing code is issued")["code"]
    token = post(w, "/client/v1/pair", {"code": code, "device_label": "watchdog fixture"})["token"]
    event = post(w, "/client/v1/messages", {"text": "从 App 说一句"}, token)["event_id"]
    _, q = s.take(lambda body: "从 App 说一句" in json.dumps(body["messages"], ensure_ascii=False))
    w.answer(q, "好")
    s.finished(event)
    place = s.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
    s.op("main", "proactive-route", s.b, place)
    key = fresh(w, 1)
    block, _, q = w.notice()
    (sent,), _, q = s.step(q, ("send", {"text": "App 里提醒"}))
    w.answer(q, "说完了")
    w.over(s.b)
    run, *turn = s.rows("SELECT execution,state,reason,attempts FROM proactive_turns WHERE person=? ORDER BY rowid DESC LIMIT 1",
                        s.b)[0]
    ctx.equal("a person whose place is the App is told there, once",
              [key in issues(block), sent.get("error"), turn,
               [(entry, json.loads(body)["text"]) for entry, body in
                s.rows("SELECT entry,body FROM social_outbound WHERE namespace=?", run)]],
              [True, None, ["finished", None, 1], [(place, "App 里提醒")]])
    w.route(s.b)


def delivered(w):
    """A notice whose one message has arrived, and whose next request is never answered."""
    s = w.s
    fresh(w, 2)
    _, _, q = w.notice()
    s.number += 1
    call = f"node-call-{s.number}"
    w.answer(q, calls=[(call, "send", {"text": "只说一次"})])
    w.locator += 1
    s.deliver(w.wire, "send_private_msg", w.locator)
    s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))


def run(ctx, w):
    with w.boot(1), w.peer() as w.wire:
        whose(ctx, w)
        requests(ctx, w)
        receipts(ctx, w)
        elsewhere(ctx, w)
        gone(ctx, w)
        try:
            cut(ctx, w)
        finally:
            w.wire.close()
    s = w.s
    env = {**s.env, "WATCHDOG_CHECK_INTERVAL_SECONDS": "1", "WATCHDOG_NO_PROGRESS_SECONDS": "2",
           "WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS": "1"}
    server = subprocess.Popen([*s.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True, env=env)
    try:
        boot = json.loads(server.stdout.readline())
        ctx.equal("the owner that will die is ready", boot["status"], "ready")
        s.svc.address = boot["listen"]
        with closing(Peer(s.svc.address, "100", env["YUKI_SCHEDULE_PEER"])) as w.wire:
            delivered(w)
            server.kill()
    finally:
        server.kill()
        server.wait(timeout=10)
        server.stdout.close()
    asked = "SELECT count(*) FROM model_requests r JOIN activations a ON a.id=r.activation WHERE a.execution=?"
    turn, lost = s.rows("SELECT id,execution FROM proactive_turns WHERE state='running'")[0]
    before = s.rows(asked, lost)
    with w.boot(1), w.peer() as w.wire:
        w.over(s.b)
        ctx.equal("a notice whose process died after it was delivered is settled from its receipt and asks nothing more",
                  [s.rows("SELECT state,reason FROM proactive_turns WHERE id=?", turn), w.quiet(), s.rows(asked, lost),
                   s.rows("SELECT state,cancelled FROM executions WHERE id=?", lost)],
                  [[("finished", "recovered_sent")], True, before, [("held", 1)]])
