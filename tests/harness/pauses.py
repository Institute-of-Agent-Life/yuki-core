"""CORE-064: a paused task keeps what it had going. Each scene's calls are those of the upstream test it witnesses in
test_work_pause_e2e.py; the case passes its Bench and the frame helpers in."""

import time
import uuid

from tests.harness.compact import call, reply

NODE = "tests/integration/test_work_pause_e2e.py::test_"


def scenes(Bench, key, request, results, texts, delegated, http, http_json, phone):
    def manage(id, action, work, **more):
        return call(id, "manage_task", {"action": action, "id": work, **more})

    def one_worker(ctx, s):
        """The parent pauses one of two workers, both at an open request."""
        with Bench(ctx, s, "pause-a", binding=True) as b, b.running():
            o, model = b.o, b.model
            o.human("两件事分头做")
            _, q = s.wire("the model is asked", o, model)
            _, q, _ = b.ask(q, call("open", "manage_task", {"action": "start", "goal": "两件事分头做"}))
            reply(q, calls=[call("left", "start_subtask", {"goal": "work on the left side"}),
                            call("right", "start_subtask", {"goal": "work on the right side"})])
            asked = [s.wire("the parent and both workers are asked", o, model) for _ in range(3)]
            at = {}
            for body, held in asked:
                started = results(body, {"left", "right"})
                if started:
                    at["parent"], work = held, {side: started[side]["child_id"] for side in started}
                else:
                    at["left" if "work on the left side" in texts(body) else "right"] = held
            s.equal("the parent and each worker have one request", sorted(at), ["left", "parent", "right"])
            s.behaviour()

            def runs(side):
                return o.rows("SELECT x.id,x.state FROM executions x JOIN work_runs r ON r.execution=x.id WHERE r.work=?", work[side])

            def answered(side):
                return o.rows("SELECT count(*) FROM model_attempts a JOIN model_requests q ON q.id=a.logical JOIN work_runs r "
                              "ON q.activation='main:'||r.execution WHERE r.work=? AND a.state='response'", work[side])[0][0]

            before = runs("left")
            _, q, seen = b.ask(at["parent"], manage("pause", "pause", work["left"]))
            s.equal("the paused worker is suspended", seen["pause"].get("status"), "suspended")
            _, q, seen = b.ask(q, call("later", "message_task", {"id": work["left"], "text": "One more detail"}))
            s.equal("a message to it is taken", (seen["later"].get("ok", True), o.rows(
                "SELECT count(*) FROM work_mail WHERE work=? AND body='One more detail'", work["left"])), (True, [(1,)]))
            reply(at["left"], calls=[call("left-look", "get_tasks", {})])
            s.until("the paused worker's open request is answered", o, lambda: answered("left") == 1)
            _, right, _ = b.ask(at["right"], call("right-look", "get_tasks", {}))
            time.sleep(1.5)
            s.equal("only the other worker goes on, and the paused one keeps its run and its message",
                    (model.wires.empty(), runs("left"), o.rows("SELECT 1 FROM work_suspensions WHERE work=?", work["left"]),
                     o.rows("SELECT count(*) FROM work_mail m WHERE m.work=? AND m.id>coalesce((SELECT watermark FROM "
                            "work_consumption WHERE work=m.work),0)", work["left"])), (True, before, [(1,)], [(1,)]))
            reply(q, calls=[manage("resume", "resume", work["left"])])
            asked = [s.wire("the parent and the resumed worker are asked", o, model) for _ in range(2)]
            mine = [(body, q) for body, q in asked if results(body, {"resume"})]
            theirs = [(body, q) for body, q in asked if not results(body, {"resume"})]
            s.check("the parent and the resumed worker each have a request", len(mine) == 1 and len(theirs) == 1)
            body, left = theirs[0]
            s.equal("the resumed worker goes on in the same run, with the answer it had given and the message",
                    (len(results(body, {"left-look"})), "One more detail" in texts(body), [id for id, _ in runs("left")]),
                    (1, True, [id for id, _ in before]))
            for held in (left, right):
                reply(held, "做完了")
            s.until("both workers complete", o, lambda: o.rows(
                "SELECT count(*) FROM work_nodes WHERE id IN(?,?) AND status='completed'", work["left"], work["right"]) == [(2,)])
            reply(mine[0][1], "好的")
            ctx.witness(NODE + "manager_pauses_only_one_yuki_child", *(f"{s.name} behaviour: {what}" for what in (
                "the paused worker is suspended", "a message to it is taken",
                "only the other worker goes on, and the paused one keeps its run and its message",
                "the resumed worker goes on in the same run, with the answer it had given and the message")))
        return work

    def subtree(ctx, s):
        """A task pauses one worker, then itself: subagent_repository.py:42-49 holds the workers of a paused task."""
        with Bench(ctx, s, "pause-d", binding=True) as b, b.running():
            o, model = b.o, b.model
            o.human("两件事分头做")
            _, q = s.wire("the model is asked", o, model)
            _, q, seen = b.ask(q, call("open", "manage_task", {"action": "start", "goal": "两件事分头做"}))
            root = seen["open"]["work_id"]
            reply(q, calls=[call("active", "start_subtask", {"goal": "active worker goal"}),
                            call("other", "start_subtask", {"goal": "separate worker goal"})])
            at, work = {}, {}
            for body, held in [s.wire("the parent and both workers are asked", o, model) for _ in range(3)]:
                started = results(body, {"active", "other"})
                if started:
                    at["parent"], work = held, {side: started[side]["child_id"] for side in started}
                else:
                    at["active" if "active worker goal" in texts(body) else "other"] = held
            s.equal("the parent and each worker have one request", sorted(at), ["active", "other", "parent"])
            s.behaviour()

            def suspended():
                return sorted(row[0] for row in o.rows("SELECT work FROM work_suspensions"))

            def runs():
                return o.rows("SELECT r.work,r.execution FROM work_runs r ORDER BY r.rowid")

            _, q, seen = b.ask(at["parent"], manage("separate", "pause", work["other"]))
            s.equal("the separate worker is paused", (seen["separate"].get("status"), suspended()), ("suspended", [work["other"]]))
            before = runs()
            reply(q, calls=[manage("self", "pause", root)])
            s.until("the parent is paused", o, lambda: suspended() == sorted([root, work["other"]]))
            for side in ("active", "other"):
                reply(at[side], calls=[call(side + "-look", "get_tasks", {})])
            s.until("both open requests of the workers are answered", o, lambda: o.rows(
                "SELECT count(*) FROM model_attempts WHERE state='dispatched'") == [(0,)])
            time.sleep(1.5)
            held = ("the parent's pause stops its worker as well: no request is made below it",
                    "the resume takes up the parent and its worker, and not the one paused by itself",
                    "the workers have the runs they had")
            s.equal(held[0], (model.wires.empty(), runs(), suspended()),
                    (True, before, sorted([root, work["other"]])))
            o.human("接着做刚才的事")
            _, q = s.wire("the model is asked in a new turn", o, model)
            reply(q, calls=[manage("resume", "resume", root)])
            kinds, open_ = [], []
            for body, held_q in [s.wire("the turn, the parent and its worker are asked", o, model) for _ in range(3)]:
                kinds.append(next((id for id in ("resume", "active-look", "other-look") if results(body, {id})), "parent"))
                open_.append(held_q)
            time.sleep(1)
            s.equal(held[1], (sorted(kinds), model.wires.empty(), suspended()),
                    (["active-look", "parent", "resume"], True, [work["other"]]))
            s.equal(held[2], [run for run in runs() if run[0] in work.values()],
                    [run for run in before if run[0] in work.values()])
            for held_q in open_:
                reply(held_q, "好的")
            ctx.witness(NODE + "self_pause_stops_yuki_subtree_until_resume", *(f"{s.name} behaviour: {what}" for what in held))
        return work

    def paused_wait(ctx, s):
        """A task waits on a delegation, is paused by another turn, and the delegation ends (work_wait.py:553-700)."""
        with Bench(ctx, s, "pause-e", binding=True) as b, b.running():
            o, c, model = b.o, b.connector, b.model
            record, root, prompt, q = delegated(b)
            c.sent(prompt)
            reply(q, calls=[call("hold", "wait", {"for": [{"run": record}]})])
            s.until("the task waits on its delegation", o, lambda: o.rows(
                "SELECT 1 FROM work_waits WHERE work=? AND state='armed'", root))
            s.behaviour()
            o.human("先停一下那件事")
            _, q = s.wire("the model is asked in another turn", o, model)
            _, q, seen = b.ask(q, manage("pause", "pause", root))
            s.equal("the waiting task is paused", seen["pause"].get("status"), "suspended")
            before = o.rows("SELECT execution FROM work_runs WHERE work=?", root)
            b.notify(record, "end-1", {"kind": "completed", "control": key(prompt), "text": "登录修好了"})
            s.until("the wait is delivered", o, lambda: o.rows("SELECT state FROM work_waits WHERE work=?", root) == [("woke",)])
            time.sleep(1.5)
            told = ("the paused task gets its wait once, is not revived, and nothing is cancelled",
                    "the resumed task reads what it waited for, and the wait stays delivered")
            s.equal(told[0], (
                o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='wait_signal'", root), model.wires.empty(),
                o.rows("SELECT execution FROM work_runs WHERE work=?", root) == before,
                o.rows("SELECT count(*) FROM work_suspensions WHERE work=?", root),
                o.rows("SELECT status FROM work_nodes WHERE id=?", record),
                [f["params"]["arguments"]["intent"] for f in c.frames() if "intent" in f["params"]["arguments"]]),
                ([(1,)], True, True, [(1,)], [("completed",)], ["prompt"]))
            reply(q, calls=[manage("resume", "resume", root)])
            asked = [s.wire("the turn and the resumed task are asked", o, model) for _ in range(2)]
            task = [body for body, _ in asked if not results(body, {"resume"})]
            s.equal(told[1], (len(task), "登录修好了" in "".join(map(texts, task)),
                              o.rows("SELECT state FROM work_waits WHERE work=?", root)), (1, True, [("woke",)]))
            for _, held in asked:
                reply(held, "好的")
            ctx.witness(NODE + "paused_parent_gets_original_wait_once_without_revival", *(f"{s.name} behaviour: {what}" for what in (
                "the waiting task is paused", *told)))
        return {"record": record}

    def from_the_app(ctx, s):
        """The owner answers one paused task from the App, which takes it up again, and cancels another as it is."""
        with Bench(ctx, s, "pause-f", binding=True) as b, b.running():
            o, model, work = b.o, b.model, {}
            for name in ("answered", "cancelled"):
                o.human("Prepare " + name)
                _, q = s.wire("the model is asked", o, model)
                _, q, seen = b.ask(q, call("open-" + name, "manage_task", {"action": "start", "goal": "goal " + name}))
                work[name] = seen["open-" + name]["work_id"]
                reply(q, calls=[manage("pause-" + name, "pause", work[name])])
                s.until("the task is paused", o, lambda: o.rows("SELECT 1 FROM work_suspensions WHERE work=?", work[name]))
            token = phone(o)
            s.behaviour()
            status, _ = http(o, "POST", f"/client/v1/works/{work['answered']}/inputs", token,
                             {"request_id": str(uuid.uuid4()), "text": "Go on with the red one"})
            s.equal("the owner's input to a paused task is taken", status, 200)
            body, q = s.wire("the paused task goes on", o, model)
            s.equal("it goes on with that input, and the other stays paused", (
                "Go on with the red one" in texts(body), "goal answered" in texts(body), o.rows("SELECT work FROM work_suspensions")),
                (True, True, [(work["cancelled"],)]))
            reply(q, "done")
            revision = http_json(o, "/client/v1/works/" + work["cancelled"], token).get("revision")
            status, _ = http(o, "POST", f"/client/v1/works/{work['cancelled']}/cancel", token,
                             {"request_id": str(uuid.uuid4()), "expected_revision": revision})
            s.equal("the owner cancels a paused task as it is", (
                status, o.rows("SELECT status FROM work_nodes WHERE id=?", work["cancelled"])), (200, [("cancelled",)]))
        return work

    def delegation(ctx, s):
        """A delegation that asks for a permission while it is paused."""
        with Bench(ctx, s, "pause-b") as b, b.running():
            o, c = b.o, b.connector
            record, parent, prompt, q = delegated(b)
            c.sent(prompt)
            s.behaviour()
            _, q, seen = b.ask(q, manage("pause", "pause", record))
            s.equal("pausing it leaves the device's run as it is", {k: seen["pause"].get(k) for k in (
                "id", "status", "native_pending", "native_action", "remaining")}, {
                "id": record, "status": "suspended", "native_pending": True, "native_action": "unchanged", "remaining": []})
            b.notify(record, "ask-1", request(prompt, "perm-1", tool="Read"))
            s.equal("a question that comes meanwhile is kept, and nobody is asked", (
                o.rows("SELECT permission,answer_state FROM work_delegation_requests WHERE work=?", record),
                o.rows("SELECT 1 FROM work_suspensions WHERE work=?", record),
                o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='delegation_request'", parent)),
                ([("perm-1", "open")], [(1,)], [(0,)]))
            _, q, seen = b.ask(q, manage("resume", "resume", record))
            told = seen["resume"]
            s.equal("the resume reads the question out", (told.get("status"), told.get("native_pending"), [
                (item.get("permission_id"), item.get("tool")) for item in told.get("remaining", [])]),
                ("waiting_user", True, [("perm-1", "Read")]))
            _, q, seen = b.ask(q, call("answer", "message_task", {"id": record, "reply_to": "perm-1", "answer": "deny"}))
            s.equal("the answer is taken", seen["answer"].get("ok", True), True)
            respond = c.take("the answer is written out")
            c.sent(respond)
            b.notify(record, "receipt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
            b.notify(record, "end-1", {"kind": "completed", "control": key(prompt), "text": "登录修好了"})
            s.equal("the one prompt it had completes the delegation", (
                [frame["params"]["arguments"]["intent"] for frame in c.frames() if "intent" in frame["params"]["arguments"]],
                o.rows("SELECT status,summary FROM work_nodes WHERE id=?", record)),
                (["prompt", "respond"], [("completed", "登录修好了")]))
            reply(q, "好的")
            ctx.witness(NODE + "external_pause_keeps_original_run_and_question", *(f"{s.name} behaviour: {what}" for what in (
                "pausing it leaves the device's run as it is", "a question that comes meanwhile is kept, and nobody is asked",
                "the resume reads the question out", "the one prompt it had completes the delegation")))
        return {"record": record}

    def observation(ctx, s):
        with Bench(ctx, s, "pause-c") as b, b.running():
            o, c = b.o, b.connector
            o.human("帮我盯着终端里那个 Claude 会话")
            _, q = s.wire("the model is asked to watch", o, b.model)
            _, q, seen = b.ask(q, call("watch", "start_subtask", {
                "goal": "看着用户的会话", "relationship": "observe", "executor": {"agent": "claude", "device": b.mine},
                "session": "native-sess-9"}))
            record = seen["watch"]["child_id"]
            c.sent(c.take("the observation is written out"))
            s.behaviour()
            _, q, first = b.ask(q, manage("pause", "pause", record))
            _, q, then = b.ask(q, manage("resume", "resume", record))
            time.sleep(1)
            s.equal("pausing and resuming an observation sends nothing to the session", (
                first["pause"].get("status"), then["resume"].get("status"),
                [frame["params"]["arguments"].get("intent") for frame in c.frames()]),
                ("suspended", "waiting_external", ["watch"]))
            reply(q, "好的")
            ctx.witness(NODE + "pause_observation_preserves_watch",
                        f"{s.name} behaviour: pausing and resuming an observation sends nothing to the session")
        return {"record": record}

    return [("pause-worker", one_worker), ("pause-delegation", delegation), ("pause-observation", observation),
            ("pause-subtree", subtree), ("pause-wait", paused_wait), ("pause-app", from_the_app)]
