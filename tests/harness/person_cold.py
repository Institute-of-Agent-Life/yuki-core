"""A Work whose Yuki stopped, or whose run is still in the queue, while its person was merged into another: it goes on from what
it was already given, buys nothing twice, and stays the Work of the person who asked for it."""
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.harness.permanent_history import fixture
from tests.peers.chat.recorder import Recorder

PAID = "tests/integration/test_person_paid_recovery.py::"
RUNTIME = "tests/integration/test_person_runtime_merge.py::"
GOAL = "original accepted task"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
HELD = "conversation_entry_unavailable"


class Dead(Exception):
    """Leaving the owner's context with an error kills it, as a lost process is."""


def asks(o, account, text, group=None):
    mine, o.user = o.user, account
    event = o.human(text, group)
    o.user = mine
    return event


def told(body, name):
    return json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == name))


def paired(ctx, make):
    """The answer was carried out and written down, and Yuki stopped before the model could read what came of it."""
    o = Owner(ctx, "person-cold-paired", 72)
    with Recorder() as model:
        app = make(ctx, o, model)
        with o.svc.running():
            who, other = app.person("Asker"), app.person("Current")
            event = asks(o, app.account("77001", who), GOAL)
        o.config(model, binding=False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            for sample, made in (("begun", call("accept", "manage_task", dict(action="start", goal=GOAL))),
                                 ("changed", call("original-mutation", "manage_schedule", dict(
                                     action="create", goal="committed-original", trigger=dict(type="after", seconds=360000))))):
                death = pool.submit(kill_writer, ctx, o.svc.data, "work_delivery_crash_child", "paired-before-normal-observation", {},
                                    sample="person-" + sample)
                reply(o.wire(model)[1], calls=[made])
                death.result()
        (work, execution), = o.rows("SELECT id,owner_execution FROM work_nodes")
        requests = "SELECT r.id,r.request_json,p.response FROM model_requests r JOIN model_attempts p ON p.logical=r.id ORDER BY r.rowid"
        receipt = ("SELECT o.operation_id,o.state,o.result FROM operations o JOIN model_tool_intents i ON i.execution=o.namespace"
                   " AND i.operation_id=o.operation_id WHERE i.call_id='original-mutation'")
        source, spent, before, kept = app.source(work), app.spent(work), o.rows(requests), o.rows(receipt)
        ctx.equal("the change was made once and written down before the stop", (len(before), spent[0], [row[1] for row in kept], o.rows(
            "SELECT goal FROM schedule_versions")), (2, 2, ["confirmed"], [("committed-original",)]))
        # Time for the merge before the Work goes on.
        with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db, db:
            db.execute("UPDATE main_turns SET ready_after=? WHERE execution=?", (int(time.time() * 1000) + 6000, execution))
        with o.svc.running():
            app.merge(who, other)
            ctx.equal("the person is somebody else's before the Work goes on", (app.get(who)["root"], app.bought()), (other, 2))
            body, answer = o.wire(model)
            seen = told(body, "original-mutation")
            reply(answer, calls=[call("original-finish", "manage_task", dict(action="finish", result="done"))])
            o.finished(event)
            read = "after the merge the Work reads what came of its last answer, once, and is finished by one more request"
            ctx.equal(read, (seen.get("confirmation"), sum(m.get("tool_call_id") == "original-mutation" for m in body["messages"]),
                             o.rows("SELECT id,status FROM work_nodes"), app.spent(work)[0], app.bought()),
                      ("persisted", 1, [(work, "completed")], 3, 3))
            time.sleep(1)
            once = "what was paid for and done before the merge is neither asked nor done again, and the Work stays its asker's"
            ctx.equal(once, (o.rows(requests)[:2], o.rows(receipt), o.rows("SELECT count(*) FROM schedules"), app.source(work),
                             source[0][0], app.bought(), model.wires.empty()), (before, kept, [(1,)], source, who, 3, True))
        ctx.witness(PAID + "test_merge_cold_work_observes_original_paired_result_once", read, once)


def lost(ctx, make):
    """Yuki stopped while the model was answering: nobody knows what it said, and it is not asked again."""
    o = Owner(ctx, "person-cold-lost", 72)
    with Recorder() as model:
        o.config(model, binding=False)
        app, held = make(ctx, o, model), None
        try:
            with o.svc.running():
                who, other = app.person("Asker"), app.person("Current")
                asks(o, app.account("77002", who), GOAL)
                reply(o.wire(model)[1], calls=[call("accept", "manage_task", dict(action="start", goal=GOAL))])
                _, held = o.wire(model)
                app.merge(who, other)
                (work,), = o.rows("SELECT id FROM work_nodes")
                source, spent = app.source(work), app.spent(work)
                raise Dead
        except Dead:
            held.put(None)
        asked = "SELECT id,request_json FROM model_requests ORDER BY rowid"
        sent = o.rows(asked)
        with o.svc.running():
            o.until(lambda: o.rows("SELECT 1 FROM work_nodes WHERE status='failed'"))
            time.sleep(1)
            ended = "an answer lost with the process ends the Work of a merged person as failed, with why"
            ctx.equal(ended, (o.rows("SELECT id,status FROM work_nodes"), o.rows("SELECT reason FROM work_admin_metadata WHERE work=?", work)),
                      ([(work, "failed")], [("work_response_not_persisted",)]))
            same = "it is not asked again, and the Work keeps its person, its source and what it has spent"
            ctx.equal(same, (o.rows(asked), len(sent), model.wires.empty(), app.source(work), source[0][0], app.spent(work)),
                      (sent, 2, True, source, who, spent))
        ctx.witness(PAID + "test_merge_cold_work_keeps_lost_paid_response_unknown_without_repurchase", ended, same)


def reached(o, account):
    """What was planned for an account or left in a conversation held with it, whoever has it."""
    return o.rows("SELECT (SELECT count(*) FROM social_plans p JOIN assignments a ON a.id=p.recipient_stage WHERE a.account_id=?1),"
                  "(SELECT count(*) FROM social_outbound s JOIN entries d ON d.id=s.entry JOIN assignments a ON a.id=d.actor_stage"
                  " WHERE a.account_id=?1)", account)


# How many subtasks run side by side, and the subtask that a handed-over one starts.
PLACES, SECOND = 4, "the second part"
# What became of the person or their account while the subtask was in the queue, and whether it runs all the same.
CHANGES = {
    "source_disabled": False, "root_disabled": False, "paused": False, "ended": False, "disabled once given away": False,
    "given away, then a new session": False, "given away, then closed for another reason": False, "merge": True, "transfer": True, "given away in a group": True,
    "given away in the App": True,
}


def queued(ctx, make):
    """Subtasks wait for their turn while the people of their Works are merged into others, or their accounts are given away."""
    o = Owner(ctx, "person-cold-queued", 72)
    asked = ("SELECT count(*) FROM model_requests r JOIN activations a ON a.id=r.activation"
             " JOIN work_runs w ON w.execution=a.execution WHERE w.work=?")
    with Recorder(patience=90) as model:
        o.config(model, binding=False)
        app, above = make(ctx, o, model), None
        try:
            with o.svc.running(environment={**os.environ, "SUBAGENT_CONCURRENCY": str(PLACES)}):
                # The Bot could write to anybody in QQ: whoever is not written to is refused for another reason.
                fixture(o, ("INSERT OR IGNORE INTO participation_qq_receivers VALUES(?)", (o.bot["assignment"],)))
                # Somebody else's subtasks take every place.
                o.human("keep every place")
                reply(o.wire(model)[1], calls=[call("first", "manage_task", dict(action="start", goal="keep every place")), *(
                    call("holder-%d" % place, "start_subtask", dict(goal="hold place %d" % place)) for place in range(PLACES))])
                parent, *holders = sorted([o.wire(model) for _ in range(PLACES + 1)],
                                          key=lambda one: not any(m.get("tool_call_id") == "holder-0" for m in one[0]["messages"]))
                above, children, moved = parent[1], {}, {}
                for number, change in enumerate(CHANGES):
                    who, other, goal = app.person("Asker"), app.person("Current"), "internal calculation: " + change
                    if change == "given away in the App":
                        device, me = app.pair(who)
                        app.answered(app.says(device, "hello")[1]["event_id"])
                        (said,), = o.rows("SELECT p.event FROM personal_deliveries p JOIN social_outbound s ON s.id=p.outbound"
                                          " WHERE s.entry=?", me["conversation_id"])
                        account = dict(assignment=me["binding_id"], account=o.rows(
                            "SELECT account_id FROM assignments WHERE id=?", me["binding_id"])[0][0])
                        app.says(device, "internal task")
                    else:
                        account = app.account("7701%d" % number, who)
                        asks(o, account, "internal task", GROUP if change == "given away in a group" else None)
                    reply(o.wire(model)[1], calls=[call("begin", "manage_task", dict(action="start", goal="internal task")),
                                                   call("spawn", "start_subtask", dict(goal=goal))])
                    app.rest(o.wire(model)[1])
                    (child, of), = o.rows("SELECT id,parent FROM work_nodes WHERE parent IS NOT NULL AND goal=?", goal)
                    o.until(lambda: o.rows("SELECT 1 FROM work_waits WHERE work=? AND state='armed'", of))
                    children[change] = who, child, of, app.source(child), app.spent(child), o.rows(asked, child)
                    stage = account["assignment"]
                    at = int(time.time() * 1000) if change == "given away in the App" else 100 * o.seq + 50
                    if change in ("source_disabled", "root_disabled", "merge"):
                        if change == "source_disabled":
                            app.enabled(who, False)
                        app.merge(who, other)
                        if change == "root_disabled":
                            app.enabled(other, False)
                    elif change == "paused":
                        o.op("account", "enabled", stage, "false", at)
                    elif change == "ended":
                        o.op("account", "end", stage, at)
                    else:
                        to = o.op("account", "transfer", stage, at, at, "--person", other)
                        moved[change] = to, other, reached(o, account["account"])
                        if change == "disabled once given away":
                            app.enabled(who, False)
                        elif change == "given away, then a new session":
                            fixture(o, ("UPDATE main_windows SET generation=generation+1 WHERE conversation="
                                        "(SELECT entry FROM work_nodes WHERE id=?)", (child,)))
                        elif change == "given away, then closed for another reason":
                            fixture(o, ("UPDATE entries SET closed_at=closed_at+1 WHERE id=(SELECT entry FROM work_nodes WHERE id=?)", (child,)))
                # The new holder in the group has written to Yuki in private, so she knows them.
                to, other, _ = moved["given away in a group"]
                event = asks(o, to, "hello from the new holder")
                reply(o.wire(model)[1], text="NO_REPLY")
                o.finished(event)
                moved["given away in a group"] = to, other, reached(o, to["account"])

                done = [("finish", "manage_task", dict(action="finish", result="internal result"))]
                rest = [("rest", "wait", {"for": [dict(message=True)]})]
                # The one that was handed over has a subtask of its own do a part of it.
                steps = {SECOND: [done], "merge": [done], "transfer": [[("more", "start_subtask", dict(goal="internal calculation: " + SECOND))], rest, done],
                         "given away in a group": [[("told", "send", dict(target=dict(person_id=other), text="internal result"))], done],
                         "given away in the App": [[("told", "send", dict(text="internal result")),
                                                    ("back", "recall_message", dict(event_id=said))],
                                                   [("rest", "wait", {"for": [dict(seconds=1)]})], done]}
                first, bought = {}, {change: len(turns) for change, turns in steps.items()}
                for _, answer in holders:
                    reply(answer, calls=[call("free", "manage_task", dict(action="finish", result="held"))])
                while any(steps.values()):
                    body, answer = o.wire(model)
                    text = json.dumps(body["messages"])
                    asker = next((c for c in list(steps)[1:] if "internal calculation: " + c in text), SECOND)
                    # Both the second part and the subtask that started it name its goal; only the latter made the call.
                    change = SECOND if "internal calculation: " + SECOND in text and '"id": "more"' not in text else asker
                    first.setdefault(change, body)
                    # What came of the sends is in the request after them.
                    for name in ("told", "back"):
                        if any(m.get("tool_call_id") == name for m in body["messages"]):
                            first[change, name] = told(body, name).get("error")
                    reply(answer, calls=[call(*one) for one in steps[change].pop(0)])
                for change, allowed in CHANGES.items():
                    who, child, of, source, spent, waiting = children[change]
                    state = o.until(lambda: o.rows("SELECT status FROM work_nodes WHERE id=? AND status IN('completed','failed')", child))
                    name = "a queued subtask of a person merged meanwhile keeps its person, its Work and its budget, and runs only if they may: " + change
                    if change not in ("source_disabled", "root_disabled", "merge"):
                        name = "a queued subtask whose asker's account is not theirs or not in use any more runs only for a person who may: " + change
                    ctx.equal(name, (waiting, state, o.rows(asked, child), app.source(child), source[0][0],
                                     o.rows("SELECT parent FROM work_nodes WHERE id=?", child), allowed or app.spent(child) == spent),
                              ([(0,)], [("completed" if allowed else "failed",)], [(bought.get(change, 0),)], source, who, [(of,)], True))
                    if change in ("source_disabled", "root_disabled", "merge", "transfer"):
                        ctx.witness(RUNTIME + "test_queued_child_keeps_original_owner_and_budget_without_an_active_account[%s]" % change, name)
                again = o.until(lambda: o.rows("SELECT id,status FROM work_nodes WHERE goal=? AND status IN('completed','failed')",
                                               "internal calculation: " + SECOND))
                ctx.equal("a subtask that a handed-over subtask starts runs as well, for the same person and back to it", (again[0][1], o.rows(
                    "SELECT principal,parent FROM work_nodes WHERE id=?", again[0][0]), o.rows(asked, again[0][0])),
                          ("completed", [(children["transfer"][0], children["transfer"][1])], [(1,)]))
                ctx.check("the one request was the subtask that may go on", "internal calculation: merge" in json.dumps(first["merge"]["messages"]))
                ctx.equal("a subtask cannot write to the new holder of its asker's account, nor to the conversation it was asked in, nor take back"
                          " what was said there", (first["given away in a group", "told"], first["given away in the App", "told"],
                                                   first["given away in the App", "back"]), (HELD, HELD, HELD))

                to, other, _ = moved["transfer"]
                event = asks(o, to, "what is going on here")
                body, answer = o.wire(model)
                reply(answer, calls=[call("tasks", "get_tasks", dict(status="all")), call("chat", "read_chat", {})])
                read, answer = o.wire(model)
                reply(answer, text="NO_REPLY")
                o.finished(event)
                text = json.dumps(read["messages"])
                ctx.equal("the new holder of the account gets nothing of the subtask, and finds nothing of it in their turn, their tasks and their chat",
                          ([told(read, name).get("ok") for name in ("tasks", "chat")], [word in text for word in ("internal calculation", "internal result", child)],
                           {change: reached(o, to["account"]) == before for change, (to, _, before) in moved.items()}),
                          ([True, True], [False] * 3, {change: True for change in moved}))
                raise Dead
        except Dead:
            above.put(None)


def run(ctx, make):
    """`make` gives the App of an owner and a model."""
    paired(ctx, make)
    lost(ctx, make)
    queued(ctx, make)
