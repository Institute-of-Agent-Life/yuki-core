"""CORE-064: a paused task keeps what it had going. Each scene's calls are those of the upstream test it witnesses in
test_work_pause_e2e.py; the case passes its Bench and the frame helpers in."""

import time

from tests.harness.compact import call, reply

NODE = "tests/integration/test_work_pause_e2e.py::test_"


def scenes(Bench, key, request, results, texts, delegated):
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

    return [("pause-worker", one_worker), ("pause-delegation", delegation), ("pause-observation", observation)]
