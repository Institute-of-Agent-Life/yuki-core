"""Upstream's scenes of a compaction beside a real delivery, a waiting Work, a crash and a due schedule."""
import json
import re
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager

from tests.harness.compact_rounds import FAR, PUBLIC_CHECKPOINT, Rounds, answer, kinds, oracle, recorded, strings
from tests.harness.continuity_nodes import facts, known, new_works, note, owned, results, script, send

DELIVERY = ("tests/integration/test_compact_delivery_e2e.py::"
            "test_real_ordinary_send_keeps_receipt_and_replaces_public_prefix")
COLD = ("tests/integration/test_compact_cold_public_ingress.py::"
        "test_actual_main_recovers_paid_public_compact_with_new_history")
SCHEDULED = ("tests/integration/test_compact_observation_watermark_e2e.py::"
             "test_next_scheduled_activation_does_not_reobserve_compacted_history")
OLD = ("PUBLIC_OLD_CAN_DROP " + "historical decision. " * 3000).rstrip()
ANSWER = "REAL_DELIVERED_FANOUT " + "independent branch; " * 2400
PRIVATE = "PRIVATE_TOOL_RESULT_MUST_NOT_ENTER_PUBLIC_CHECKPOINT"
HISTORY = "HISTORY_FACT shared earlier discussion; " * 900


def says(body, text):
    return any(text in part for part in strings(body))


def ambient(r, text):
    """Said in the group and to nobody: it is kept, and no turn answers it."""
    packet = r.d.packet(text, r.group)
    with r.lock:
        r.peer.send(packet)
    (event, accepted), = r.d.until(lambda: r.d.event(packet))
    r.ctx.equal("what is said to nobody waits for no answer", accepted, 0)
    return event


def delivered(ctx, r, case):
    """A send makes the turn too long: the history is compacted, and the next request has the send and its receipt."""
    r.group += 1
    r.trigger(FAR)
    ambient(r, OLD)
    trigger = r.turn("PROBE: no reply needed.", r.quiet, r.group)[0]["estimate"] + 8000
    r.trigger(trigger)
    question = "CURRENT_ORDINARY_GOAL: explain fanout once and finish."
    said, call = len(r.sent), send(ANSWER, "compact-real-send")
    second = "SECOND_LEGITIMATE_DELIVERY: followup complete."
    steps = {"batch": [[call, note(PRIVATE, "original-private-write"),
                        ("read_chat", {"view": "unsupported-view"}, "original-failed-read")]],
             "read_then_send": [call, ("read_chat", {"limit": 1}, "actual-followup-read"),
                                send(second, "actual-second-send")]}.get(case.split("-")[1], [call])
    turn = r.turn(question, script(*steps, "NO_REPLY"), r.group)
    first, bought, following = turn[:3]
    once = f"{case}: the send makes the turn too long, and one public compaction makes room before the next request"
    ctx.equal(once, (kinds(turn), first["estimate"] < trigger, says(first["body"], OLD), recorded(turn)),
              (["main", "public_compact"] + ["main"] * len(steps), True, True, True))
    apart = f"{case}: the compaction reads what was said, and neither the send nor what a tool did"
    ctx.equal(apart, (says(bought["body"], OLD), says(bought["body"], ANSWER), says(bought["body"], PRIVATE),
                      [m for m in bought["body"]["messages"] if m["role"] == "tool"]), (True, False, False, []))
    got = results(following["body"])
    receipt = got["compact-real-send"].get("data") or got["compact-real-send"]
    kept = f"{case}: the next request has the send with its receipt, the question, and the checkpoint for the history"
    ctx.equal(kept, (receipt["status"], bool(receipt["operation_id"]), says(following["body"], question),
                     says(following["body"], OLD), says(following["body"], PUBLIC_CHECKPOINT),
                     r.d.rows("SELECT count(*) FROM personal_deliveries WHERE event=?", receipt["event_id"])),
              ("succeeded", True, True, False, True, [(1,)]))
    names = [once, apart, kept]
    if case.endswith("batch"):
        names.append(f"{case}: every call of the batch arrives with its own result")
        ctx.equal(names[-1], (sorted(got), "error" in got["original-private-write"],
                              got["original-failed-read"].get("ok")),
                  (["compact-real-send", "original-failed-read", "original-private-write"], False, False))
    sent = [ANSWER] + [second] * case.endswith("read_then_send")
    if len(sent) == 2:
        names.append(f"{case}: what the turn does after the compaction is carried to its end")
        ctx.equal(names[-1], {"actual-followup-read", "actual-second-send"} <= set(results(turn[-1]["body"])), True)
    names.append(f"{case}: each message is sent once")
    ctx.equal(names[-1], [text.strip() for _, text in r.sent[said:]], [text.strip() for text in sent])
    ctx.witness(f"{DELIVERY}[{case}]", *names)


def beside_a_wait(ctx, r):
    """Ordinary Main keeps its initial activation while private compaction follows the admitted Work."""
    r.group += 1
    r.trigger(FAR)
    before, goal = known(r), "BACKGROUND_ONLY: monitor astronomy updates after the timer."
    r.turn(goal, script(("manage_task", {"action": "start", "goal": goal}, "accept-background"),
                        ("wait", {"for": [{"seconds": 3600}]}, "wait-background")), r.group)
    (waiting, *_), = new_works(r, before)

    def background():
        return (r.d.rows("SELECT status,goal FROM work_nodes WHERE id=?", waiting), owned(r, waiting),
                r.d.rows("SELECT state FROM work_waits WHERE work=?", waiting))
    left = background()
    r.trigger(r.turn("PROBE: no reply needed.", r.quiet, r.group)[0]["estimate"] + 8000)
    question = "CURRENT_ORDINARY_GOAL: explain fanout and then stop."
    summary = f"WRONG_SUMMARY_GOAL: resume background Work {waiting}: {goal}"
    turn = r.turn(question, script(send(ANSWER, "ordinary-original-send"), (
        "read_chat", {"limit": 1, "query": "explain fanout"}, "ordinary-followup-read"), "NO_REPLY"), r.group,
        private=summary)
    layout = "a long send its turn has seen is compacted in private"
    ctx.equal(layout, kinds(turn), ["main", "main", "execution_compact", "main"])
    (ordinary, name, status, admission, source), = [row for row in new_works(r, before) if row[0] != waiting]
    line = turn[2]["body"]["messages"][-1]["content"].rsplit("\n", 1)[-1]
    (event,), = r.d.rows("SELECT id FROM events WHERE source_key=?", r.said)
    focus = "private compaction receives the admitted Work and the ordinary message"
    ctx.equal(focus, json.loads(line[line.index("{"):]),
              {"current_work": {"id": ordinary, "goal": name}, "source_event_id": event})
    context = "every ordinary Main retains its activation and original question across compaction"
    main = [item["body"] for item in turn if item["kind"] == "main"]
    ctx.equal(context, [(state["state"], state["state_scope"], "work_id" in state, says(body, question))
                        for body in main for state in [facts(body)]],
              [("no_active_work", "current_activation", False, True)] * 3)
    binding = "the read admits the turn before compaction and subsequent Main retains that Work"
    ctx.equal(binding, [r.d.rows("SELECT original_work_id FROM model_requests WHERE id=?", item["logical"])
                        for item in turn], [[(None,)], [(None,)], [(ordinary,)], [(ordinary,)]])
    owner = "the ordinary Work owns the two calls and finishes without adopting the summary goal"
    ctx.equal(owner, (name, status, admission, source, [call for call, _, _ in owned(r, ordinary)[1]]),
              ("", "completed", "host", r.said, ["ordinary-original-send", "ordinary-followup-read"]))
    retained = "the request after compaction keeps the summary and the round it has not seen"
    ctx.equal(retained, (says(turn[3]["body"], summary), "ordinary-followup-read" in results(turn[3]["body"])),
              (True, True))
    separate = "the Work that waits is left as it was"
    ctx.equal(separate, background(), left)
    ctx.witness("tests/integration/test_compact_delivery_e2e.py::"
                "test_ordinary_compact_keeps_its_goal_beside_real_waiting_work",
                layout, focus, context, binding, owner, retained, separate)


@contextmanager
def killed(r):
    """The deployment, whose process is killed at the end."""
    @contextmanager
    def running(**changes):
        server = subprocess.Popen([*r.d.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True,
                                  env={**r.d.environment, **changes})
        try:
            boot = json.loads(server.stdout.readline())
            r.ctx.equal("the owner that will be killed is listening", boot["status"], "ready")
            r.d.svc.address = boot["listen"]
            yield r.d.svc
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()
    r.d.running = running
    try:
        with r.running():
            yield
    finally:
        del r.d.running


def write(r, *statement):
    with closing(sqlite3.connect(r.d.svc.data / "core.sqlite", timeout=10)) as db, db:
        db.execute(*statement)


def paid_and_cut(ctx, r, changed):
    """The process ends after a compaction was paid and before it was published. Upstream lets the publication fail and
    asks the same turn again. Here the publication is held by a trigger that never ends, and the restart asks again."""
    r.group += 1
    group, correction, sentinel = r.group, "Fresh public correction.", "fresh activation sentinel"
    with killed(r):
        r.trigger(FAR)
        r.turn("Old public decision.", r.quiet, group)
        write(r, "CREATE TRIGGER fixture_cut BEFORE UPDATE OF state ON compact_jobs WHEN NEW.state='published' BEGIN "
                 "SELECT count(*) FROM sqlite_master a,sqlite_master b,sqlite_master c,sqlite_master d "
                 "WHERE a.name||b.name||c.name||d.name=''; END")
        asked = r.d.packet("/ai compact", group)
        with r.lock:
            r.peer.send(asked)
        raw, reply = r.model.receive()
        ctx.equal("the command asks for a public compaction", oracle("chat", json.loads(raw)), "public_compact")
        ambient(r, correction)
        r.calls += 1
        reply.put((answer("chat", r.calls, PUBLIC_CHECKPOINT), 0))
        job = ("SELECT j.state,p.state IN('response','paired') FROM compact_jobs j JOIN compact_manual m "
               "ON m.execution=j.execution JOIN events e ON e.id=m.event JOIN model_attempts p ON p.logical=j.logical "
               "WHERE e.source_key=?")
        r.d.until(lambda: r.d.rows(job, str(asked["message_id"])) == [("pending", 1)])
    write(r, "DROP TRIGGER fixture_cut")
    spent, said = r.d.rows("SELECT count(*) FROM model_requests"), len(r.sent)
    with r.running("max_input_tokens=180000\n" if changed else ""):
        r.d.until(lambda: len(r.sent) > said)
        case = f"[{changed}]"
        once = f"{case} a paid compaction is published after a restart and not bought again"
        ctx.equal(once, (r.d.rows(job, str(asked["message_id"])), r.sent[said:],
                         r.d.rows("SELECT count(*) FROM model_requests"), r.model.wires.empty()),
                  ([("published", 1)], [(group, "已压缩当前会话的公共上下文。")], spent, True))
        r.turn("Note this.", script(note(sentinel, "fresh-note"), "NO_REPLY"), group)
        turn = r.turn("Continue now.", r.quiet, group)
        body = turn[0]["body"]
        goes = f"{case} the next turn has the checkpoint, what was said since it was paid and what was noted since"
        ctx.equal(goes, (kinds(turn), [says(body, text) for text in (
            PUBLIC_CHECKPOINT, correction, sentinel, "Old public decision.")]), (["main"], [True, True, True, False]))
    ctx.witness(f"{COLD}{case}", once, goes)


def lines(body):
    """The numbers of the messages whose own line the request carries."""
    return [int(event) for message in body["messages"] if message["role"] != "system"
            for event in re.findall(r"(?:^|\n)#(\d+)[>|]", message.get("content") or "")]


def due(r, name, respond):
    """The time of this schedule has come. Answer the model until its run is over."""
    first = r.d.rows("SELECT coalesce(max(rowid),0) FROM model_requests")[0][0]
    (schedule,), = r.d.rows("SELECT s.id FROM schedules s JOIN schedule_versions v ON v.schedule=s.id "
                            "AND v.version=s.version WHERE v.name=?", name)
    write(r, "UPDATE schedules SET next_due=? WHERE id=?", (int(time.time() * 1000), schedule))
    over = "SELECT 1 FROM schedule_occurrences WHERE schedule=? AND status='succeeded'"
    return r.serve(first, lambda: r.d.rows(over, schedule), respond)


def scheduled(ctx, r, case):
    """A schedule's run on a history that is wholly compacted reads none of it again, and what is said while it runs
    once. Upstream moves a fake clock, and here the time of each schedule is moved."""
    r.group += 1
    r.trigger(FAR)
    names = [f"{case}-A", f"{case}-B"]
    made = r.turn("设两个提醒", script(*[("manage_schedule", {
        "action": "create", "name": name, "goal": f"{name}：检查报告", "trigger": {"type": "after", "seconds": 3600}},
        f"create-{name}") for name in names], send("好的，两个提醒都设好了", "deliver"), "NO_REPLY"), r.group)
    r.trigger(made[0]["estimate"] + 12000)
    for _ in range(2):
        last = ambient(r, HISTORY)
    compacted = due(r, names[0], r.quiet)
    published = ("SELECT coverage,state FROM compact_jobs WHERE entry=(SELECT entry_id FROM events WHERE id=?)")
    ctx.equal(f"{case}: a schedule's run compacts all that was said", (kinds(compacted), r.d.rows(published, last)),
              (["public_compact", "main"], [(last, "published")]))
    left, late = iter([note("checked once", "note-1"), note("checked twice", "note-2")]), []

    def respond(body, kind):
        if case == "F2_arrival" and not late:
            late.append(ambient(r, "NEW_GROUP_LINE arrived during the round"))
        call = next(left, None)
        return ("", call) if call else ("NO_REPLY", None)
    run = due(r, names[1], respond)
    seen = [lines(fact["body"]) for fact in run]
    none = f"{case}: the next schedule's run is sent the checkpoint and no message it covers, in any of its requests"
    ctx.equal(none, ([says(fact["body"], PUBLIC_CHECKPOINT) for fact in run],
                     [event for events in seen for event in events if event <= last]), ([True] * 3, []))
    after = r.turn("还有别的吗？", r.quiet, r.group)
    once = f"{case}: nothing more is bought, and the next turn begins at the same checkpoint"
    ctx.equal(once, (kinds(run), r.d.rows(published, last), kinds(after),
                     [event for event in lines(after[0]["body"]) if event <= last]),
              (["main"] * 3, [(last, "published")], ["main"], []))
    names = [none, once]
    if late:
        names.append(f"{case}: what is said while it runs is in its next request once, stays, and is then history")
        ctx.equal(names[-1], ([events.count(late[0]) for events in seen], lines(after[0]["body"]).count(late[0])),
                  ([0, 1, 1], 1))
    ctx.witness(f"{SCHEDULED}[{case}]", *names)


def scenes(ctx):
    r = Rounds(ctx, "chat", "compact-delivery")
    with r.running():
        for case in ("unknown-finish", "unknown-batch", "unknown-read_then_send"):
            delivered(ctx, r, case)
        beside_a_wait(ctx, r)
        for case in ("F1_no_arrival", "F2_arrival"):
            scheduled(ctx, r, case)
    with r.running("max_input_tokens=180000\ncontext_window=200000\n"):
        delivered(ctx, r, "known-finish")
    for changed in (False, True):
        paid_and_cut(ctx, r, changed)
    return r
