"""CORE-064: a worker's question, report and end against a parent that is live, waiting or over. Each scene's calls are
those of the upstream test it witnesses in test_subagent_lifecycle.py or test_work_settlement_writer.py; the case passes
its Bench and helpers in."""

import json
import os
import time

from tests.harness.compact import call, reply

NODE = "tests/unit/test_subagent_lifecycle.py::test_"
CHECKPOINT = "tests/unit/test_subagent_result_checkpoint.py::test_"
SETTLED = "tests/unit/test_work_settlement_writer.py::test_"


def finish(id, result=None):
    return call(id, "manage_task", {"action": "finish", **({"result": result} if result else {})})


def contexts(body):
    """The parts of each runtime context a request carries."""
    for message in body["messages"]:
        if "<runtime_context>" in str(message.get("content")):
            state = json.loads(message["content"].split("<runtime_context>")[1].split("</runtime_context>")[0])
            yield from state.get("materials", [state])


def current(body):
    """The Work whose turn makes this request."""
    return {part["work_id"] for part in contexts(body) if part.get("state_scope") == "current_activation" and "work_id" in part}


def scenes(Bench, results, texts, armed):
    class Pair:
        """A Work and the worker it starts, each with its open request."""

        def __init__(self, ctx, s, b, tag):
            self.ctx, self.s, self.tag = ctx, s, tag
            self.b, self.o, self.model, self.c = b, b.o, b.model, b.connector

        def name(self, what):
            return f"{self.tag}: {what}"

        def equal(self, what, actual, expected):
            self.s.equal(self.name(what), actual, expected)
            return self.name(what)

        def until(self, what, fn):
            self.s.until(self.name(what), self.o, fn)

        def wire(self, what):
            return self.s.wire(self.name(what), self.o, self.model)

        def id(self, call):
            return self.tag.replace(" ", "-") + "-" + call

        def status(self, work):
            return self.o.rows("SELECT status,coalesce(summary,'') FROM work_nodes WHERE id=?", work)[0]

        def ends(self, work, status):
            self.until(f"the Work is {status}", lambda: self.status(work)[0] == status)

        def begin(self):
            """The Work the model starts, and its next request."""
            self.o.human("任务 " + self.tag)
            _, q = self.wire("the model is asked")
            _, q, _ = self.b.ask(q, call(self.id("start"), "manage_task", {"action": "start", "goal": "任务 " + self.tag}))
            self.P, = self.o.rows("SELECT id FROM work_nodes WHERE goal=?", "任务 " + self.tag)[0]
            return q

        def pair(self):
            q, spawn = self.begin(), self.id("child")
            reply(q, calls=[call(spawn, "start_subtask", {"goal": "original child goal " + self.tag})])
            asked = [self.wire("the parent and its worker are asked") for _ in range(2)]
            mine = [(body, q) for body, q in asked if results(body, {spawn})]
            theirs = [q for body, q in asked if not results(body, {spawn})]
            self.s.check(self.name("the parent and its worker each have a request"), len(mine) == 1 and len(theirs) == 1)
            self.C = results(mine[0][0], {spawn})[spawn]["child_id"]
            return mine[0][1], theirs[0]

        def confirmed(self, *calls):
            """The stored receipt state of each call."""
            return [self.o.rows("SELECT o.state FROM operations o JOIN model_tool_intents i ON i.operation_id=o.operation_id "
                                "AND i.execution=o.namespace WHERE i.call_id=?", self.id(c)) for c in calls]

        def requests(self, work):
            return self.o.rows("SELECT count(*) FROM model_requests q JOIN work_runs r ON q.activation='main:'||r.execution "
                               "WHERE r.work=?", work)[0][0]

        def waits_for_parent(self):
            """Whether the question's receipt says the worker waits on its parent."""
            return self.o.rows("SELECT json_extract(o.result,'$.status') FROM operations o JOIN model_tool_intents i "
                               "ON i.operation_id=o.operation_id AND i.execution=o.namespace WHERE i.call_id=?",
                               self.id("ask")) == [("waiting_parent",)]

        def question(self, text):
            return call(self.id("ask"), "message_task", {"text": text, "ask": True})

        def writes(self):
            return call(self.id("write"), "probe", {})

        def written(self):
            """The batch's plugin call runs: it is taken once and answered."""
            self.c.answer(self.c.take(self.name("the call beside it still runs"), name="probe"), {"done": True})

        def questions(self):
            return self.o.rows("SELECT body FROM work_mail WHERE work=? AND kind='question'", self.P)

        def node(self, work):
            return self.o.rows("SELECT * FROM work_nodes WHERE id=?", work), self.o.rows(
                "SELECT execution FROM work_runs WHERE work=?", work)

        def witness(self, node, *whats, file=NODE):
            self.ctx.witness(file + node, *(f"{self.s.name} behaviour: {what}" for what in whats))

    def staged(path, *parts, environment=None):
        def scenario(ctx, s):
            with Bench(ctx, s, path, tools=("probe",), binding=True) as b, b.running(environment):
                s.behaviour()
                for part in parts:
                    part(Pair(ctx, s, b, part.__name__.replace("_", " ")))
            return {"scenes": len(parts)}
        return scenario

    def dispatched_beside_the_end(t):
        """The one worker slot is taken by another Work's worker, so this one has not begun when its parent ends."""
        slot = Pair(t.ctx, t.s, t.b, "worker slot")
        sq, busy = slot.pair()
        reply(sq, calls=[call(slot.id("wait"), "wait", {"for": [{"seconds": 3600}]})])
        slot.until("the other Work waits", lambda: slot.o.rows(armed, slot.P))
        q = t.begin()
        reply(q, calls=[finish(t.id("done")),
                        call(t.id("spawn"), "start_subtask", {"goal": "dispatch original child"})])
        t.ends(t.P, "completed")
        reply(busy, "好的")
        body, cq = t.wire("the child started beside the finish is asked")
        child = t.o.rows("SELECT status,goal FROM work_nodes WHERE parent=?", t.P)
        ran = t.equal("the parent completes and its one child still runs",
                      (t.status(t.P)[0], t.confirmed("spawn"), child, "dispatch original child" in texts(body)),
                      ("completed", [[("confirmed",)]], [("active", "dispatch original child")], True))
        reply(cq, "好的")
        t.witness("parent_complete_still_dispatches_original_child", ran)

    def worker_ends_with_everything(t):
        q, cq = t.pair()
        reply(q, calls=[call(t.id("wait"), "wait", {"for": [{"seconds": 3600}]})])
        t.until("the parent waits", lambda: t.o.rows(armed, t.P))
        sent = len(t.model.deliveries)
        reply(cq, calls=[finish(t.id("done"), "actual child result"),
                         call(t.id("report"), "message_task", {"text": "detailed parent report"}),
                         call(t.id("spawn"), "start_subtask", {"goal": "independent nested step"}),
                         call(t.id("send"), "send", {"text": "group deliverable"})])
        _, nested = t.wire("the grandchild is asked")
        t.ends(t.C, "completed")
        ran = t.equal("every call beside the finish took effect, and the message went out once",
                      (t.confirmed("done", "report", "spawn", "send"), len(t.model.deliveries) - sent),
                      ([[("confirmed",)]] * 4, 1))
        child = t.equal("the worker completed with its own result, and its child goes on under it",
                        (t.status(t.C), t.o.rows("SELECT status FROM work_nodes WHERE parent=?", t.C)),
                        (("completed", "actual child result"), [("active",)]))
        time.sleep(1)
        mail = t.equal("the parent has the report and the result, and neither ends its wait",
                       (sorted(t.o.rows("SELECT kind,body FROM work_mail WHERE work=?", t.P)), t.o.rows(armed, t.P),
                        t.model.wires.empty()),
                       ([("child_terminal", "actual child result"), ("message", "detailed parent report")], [(1,)], True))
        reply(nested, "好的")
        t.witness("worker_complete_keeps_mail_delivery_grandchild_and_finish_receipt", ran, child, mail)

    def question_before_the_parents_end(t):
        q, cq = t.pair()
        reply(cq, calls=[t.question("which artifact?"), t.writes(),
                         call(t.id("spawn"), "start_subtask", {"goal": "independent nested step"})])
        t.written()
        _, nested = t.wire("the grandchild is asked")
        t.ends(t.C, "need_input")
        ran = t.equal("the question keeps the calls beside it, and the worker waits for its parent",
                      (t.confirmed("ask", "write", "spawn"), t.waits_for_parent(), t.status(t.C)[0]),
                      ([[("confirmed",)]] * 3, True, "need_input"))
        reply(q, calls=[finish(t.id("unseen"))])
        body, q = t.wire("the parent is asked over the question it had not seen")
        kept = t.equal("the finish is withdrawn: the parent stays open with the question before it",
                       (t.status(t.P)[0], t.status(t.C)[0], "which artifact?" in texts(body)), ("active", "need_input", True))
        sent = [item for part in contexts(body) for item in part.get("private_inbox", [])]
        mail, = t.o.rows("SELECT id FROM work_mail WHERE work=? AND kind='question'", t.P)[0]
        told = t.equal("the parent reads who asks what of whom, and that its worker waits for it",
                       ([{k: item.get(k) for k in ("text", "message_id", "sender_work_id", "target_work_id")}
                         for item in sent if item["kind"] == "question"],
                        [{k: item.get(k) for k in ("child_id", "state", "text")} for item in sent if "state" in item]),
                       ([{"text": "which artifact?", "message_id": str(mail), "sender_work_id": t.C, "target_work_id": t.P}],
                        [{"child_id": t.C, "state": "waiting_user", "text": "which artifact?"}]))
        over(t, q)
        reply(nested, "晚到的回复")
        t.witness("child_question_keeps_its_remaining_calls_and_retires_parent_completion", ran, kept)
        t.witness("worker_question_passes_actual_question_to_parent[Which source file should I use?]", ran, told, file=CHECKPOINT)

    def over(t, q):
        """The parent stops its worker and completes, so the next scene begins with nothing open."""
        reply(q, calls=[call(t.id("stop"), "manage_task", {"action": "cancel", "id": t.C}), finish(t.id("over"))])
        t.ends(t.P, "completed")

    def closed(t):
        """The parent completes while its worker only waits, which holds no finish; the worker then goes on."""
        q, cq = t.pair()
        reply(cq, calls=[call(t.id("later"), "wait", {"for": [{"seconds": 4}]})])
        t.until("the worker waits", lambda: t.o.rows(armed, t.C))
        reply(q, calls=[finish(t.id("closed"))])
        t.ends(t.P, "completed")
        before = t.node(t.P)
        _, cq = t.wire("the worker goes on after its parent is over")
        return cq, before

    def question_to_a_closed_parent(t):
        cq, before = closed(t)
        reply(cq, calls=[t.question("which artifact?"), t.writes(), finish(t.id("done"), "available work done")])
        t.written()
        t.ends(t.C, "completed")
        ran = t.equal("the question is saved without pausing the worker, which goes on to its own end",
                      (t.confirmed("ask", "write"), t.waits_for_parent(), t.questions(), t.status(t.C)),
                      ([[("confirmed",)]] * 2, False, [("which artifact?",)], ("completed", "available work done")))
        same = t.equal("the closed parent is as it was", t.node(t.P) == before, True)
        t.witness("question_to_completed_parent_is_saved_without_pausing_child", ran, same)

    def end_then_question_live(t):
        q, cq = t.pair()
        reply(cq, calls=[finish(t.id("done"), "earlier result"), t.question("need your choice"), t.writes()])
        t.written()
        t.ends(t.C, "need_input")
        ran = t.equal("a question after the finish makes the worker wait on its live parent",
                      (t.confirmed("write"), t.waits_for_parent(), t.status(t.C)[0]), ([[("confirmed",)]], True, "need_input"))
        reply(q, "先这样")
        _, q = t.wire("the parent is asked over the question")
        over(t, q)
        t.witness("complete_then_question_accepts_only_a_consumable_parent_wait[False]", ran)

    def end_then_question_closed(t):
        cq, _ = closed(t)
        reply(cq, calls=[finish(t.id("done"), "earlier result"), t.question("need your choice"), t.writes()])
        t.written()
        t.ends(t.C, "completed")
        ran = t.equal("with its parent over, the worker's earlier finish stands",
                      (t.confirmed("write"), t.waits_for_parent(), t.status(t.C)),
                      ([[("confirmed",)]], False, ("completed", "earlier result")))
        t.witness("complete_then_question_accepts_only_a_consumable_parent_wait[True]", ran)

    def question_wakes_a_waiting_parent(t):
        q, cq = t.pair()
        reply(q, calls=[call(t.id("wait"), "wait", {"for": [{"run": t.C}]})])
        t.until("the parent waits for its worker", lambda: t.o.rows(armed, t.P))
        reply(cq, calls=[t.question("which result?")])
        body, q = t.wire("the question wakes the waiting parent")
        woke = t.equal("the wait is withdrawn, the parent is asked and the worker waits for it",
                       (t.o.rows("SELECT state FROM work_waits WHERE work=?", t.P), t.status(t.P)[0], t.status(t.C)[0],
                        "which result?" in texts(body)), ([("cancelled",)], "active", "need_input", True))
        reply(q, calls=[call(t.id("answer"), "message_task", {"id": t.C, "text": "publish the first result"})])
        asked = [t.wire("the parent and the answered worker are asked") for _ in range(2)]
        mine = [(body, q) for body, q in asked if results(body, {t.id("answer")})]
        theirs = [(body, q) for body, q in asked if not results(body, {t.id("answer")})]
        t.s.check(t.name("the answer returns to the parent and one other request is made"), len(mine) == 1 and len(theirs) == 1)
        said = results(mine[0][0], {t.id("answer")})[t.id("answer")]
        goes = t.equal("the answer resumes the same worker under the same parent, and is its one new message",
                       (said.get("ok", True), said.get("status"), t.status(t.C)[0],
                        t.o.rows("SELECT parent FROM work_nodes WHERE id=?", t.C), "publish the first result" in texts(theirs[0][0]),
                        t.o.rows("SELECT count(*) FROM work_mail WHERE work=?", t.C)),
                       (True, None, "active", [(t.P,)], True, [(1,)]))
        over(t, mine[0][1])
        reply(theirs[0][1], "晚到的回复")
        t.witness("child_question_wakes_parent_from_owned_wait_then_answer_resumes_original_child", woke, goes)

    def resumed(t, state, stops):
        """The parent resumes its stopped worker with no new instruction."""
        q, cq = t.pair()
        reply(cq, calls=[stops])
        t.until("the worker stops", lambda: t.stopped())
        facts = "SELECT goal,note,budget,parent FROM work_nodes WHERE id=?"
        before, asked = t.o.rows(facts, t.C), t.requests(t.C)
        reply(q, calls=[call(t.id("resume"), "manage_task", {"action": "resume", "id": t.C})])
        two = [t.wire("the parent and its resumed worker are asked") for _ in range(2)]
        mine = [(body, q) for body, q in two if results(body, {t.id("resume")})]
        theirs = [(body, q) for body, q in two if not results(body, {t.id("resume")})]
        t.s.check(t.name("the parent and the resumed worker each have a request"), len(mine) == 1 and len(theirs) == 1)
        said = results(mine[0][0], {t.id("resume")})[t.id("resume")]
        goes = t.equal("the worker goes on with its original goal, and with no new input",
                       (said.get("status"), t.o.rows(facts, t.C) == before, "original child goal " + t.tag in texts(theirs[0][0]),
                        t.o.rows("SELECT count(*) FROM work_mail WHERE work=?", t.C), t.requests(t.C) - asked),
                       ("queued", True, True, [(0,)], 1))
        reply(theirs[0][1], "好的")
        t.ends(t.C, "completed")
        reply(mine[0][1], calls=[finish(t.id("early"))])
        _, q = t.wire("the parent is asked over its worker's result")
        reply(q, calls=[finish(t.id("over"))])
        t.ends(t.P, "completed")
        t.witness(f"paused_child_resumes_original_goal_without_a_new_instruction[{state}]", goes, file=CHECKPOINT)

    def paused_then_resumed(t):
        t.stopped = lambda: t.o.rows("SELECT 1 FROM work_suspensions WHERE work=?", t.C)
        resumed(t, "suspended", call(t.id("stop"), "manage_task", {"action": "pause"}))

    def asking_then_resumed(t):
        t.stopped = lambda: t.status(t.C)[0] == "need_input"
        resumed(t, "waiting_user", t.question("which one?"))

    def failed_then_resumed(t):
        t.stopped = lambda: t.status(t.C)[0] == "failed"
        resumed(t, "failed", call(t.id("stop"), "manage_task", {"action": "fail", "text": "缺少资料"}))

    def sent(t, text):
        """A Work that sent `text` and is asked again: its open request."""
        q, before = t.begin(), len(t.model.deliveries)
        _, q, _ = t.b.ask(q, call(t.id("send"), "send", {"text": text}))
        return q, t.equal("the message went out and the Work goes on",
                          (len(t.model.deliveries) - before, t.confirmed("send"), t.status(t.P)[0]),
                          (1, [[("confirmed",)]], "active"))

    def ended(t, summary):
        t.ends(t.P, "completed")
        return t.equal("the Work completes with its own result", t.status(t.P), ("completed", summary))

    def answered_then_final(t):
        q, goes = sent(t, "已经完成分析。")
        reply(q, "analysis complete")
        t.witness("answer_completion_does_not_require_send_classification[True]", goes, ended(t, "analysis complete"), file=SETTLED)

    def answered_then_finish(t):
        q, goes = sent(t, "已经完成分析。")
        reply(q, calls=[finish(t.id("done"), "analysis complete")])
        t.witness("answer_completion_does_not_require_send_classification[False]", goes, ended(t, "analysis complete"), file=SETTLED)

    def said_it_was_saved(t):
        q, goes = sent(t, "保存好了。")
        reply(q, calls=[finish(t.id("done"), "saved")])
        t.witness("successful_send_keeps_work_open_until_explicit_completion", goes, ended(t, "saved"), file=SETTLED)

    def empty_final(t):
        reply(t.begin(), "")
        t.witness("empty_final_can_complete_answer_without_send_or_result_gate[True]", ended(t, ""), file=SETTLED)

    def empty_final_to_the_caller(t):
        q, cq = t.pair()
        reply(q, calls=[call(t.id("wait"), "wait", {"for": [{"seconds": 3600}]})])
        t.until("the parent waits", lambda: t.o.rows(armed, t.P))
        reply(cq, "")
        t.ends(t.C, "completed")
        returned = t.equal("a worker's empty final completes it with an empty result, returned to its parent",
                           (t.status(t.C), t.o.rows("SELECT kind,body FROM work_mail WHERE work=?", t.P)),
                           (("completed", ""), [("child_terminal", "")]))
        t.witness("empty_final_can_complete_answer_without_send_or_result_gate[False]", returned, file=SETTLED)

    def original_kept(t):
        """The goal is rewritten and the Work waits: the run that goes on is shown the message it began with."""
        q = t.begin()
        body, q, _ = t.b.ask(q, call(t.id("rewrite"), "manage_task", {"action": "update", "goal": "Verify the source"}))
        own = [part for part in contexts(body) if part.get("work_id") == t.P]
        t.equal("the turn that has the message in its chat is not shown it again",
                [part.get("original_request") for part in own], [None] * len(own))
        reply(q, calls=[call(t.id("wait"), "wait", {"for": [{"seconds": 1}]})])
        body, q = t.wire("the Work goes on after its wait")
        event = t.o.rows("SELECT o.source FROM work_nodes w JOIN executions o ON o.id=w.owner_execution WHERE w.id=?", t.P)[0][0]
        t.equal("the next run has the new goal and the original message, with its event",
                [(part["goal"], part.get("original_request")) for part in contexts(body) if part.get("work_id") == t.P],
                [("Verify the source", {"event_id": event, "text": "任务 " + t.tag})])
        reply(q, calls=[finish(t.id("done"))])
        t.ends(t.P, "completed")

    def compacted(ctx, s):
        """The same, and the run that goes on is then compacted: upstream keeps the message through it."""
        with Bench(ctx, s, "original-compacted", extra="compact_soft_tokens=1\n", binding=True) as b, b.running():
            o, words = b.o, "Investigate the full source. Do not deploy or resend the existing artifact."

            def asked(what):
                """The next request that is no summary's, and how many summaries were bought before it."""
                bought = 0
                while True:
                    body, q = s.wire(what, o, b.model)
                    if "上下文压缩要求]" not in str(body["messages"][-1]["content"]):
                        return body, q, bought
                    bought += 1
                    s.check("a turn buys no summary without end", bought < 4)
                    reply(q, "own private checkpoint")

            event = o.human(words)
            _, q, _ = asked("the model is asked")
            reply(q, calls=[call("start", "manage_task", {"action": "start", "goal": words})])
            _, q, _ = asked("the model is asked in its task")
            s.behaviour()
            reply(q, calls=[call("rewrite", "manage_task", {"action": "update", "goal": "Verify the source"})])
            _, q, _ = asked("the model is asked after the update")
            reply(q, calls=[call("wait", "wait", {"for": [{"seconds": 1}]})])
            body, q, _ = asked("the task goes on after its wait")
            kept = {"event_id": event, "text": words}
            said = ("the run that goes on has the new goal and the message the task began with",
                    "after its compaction the request still holds that message and its event")
            s.equal(said[0], [(part["goal"], part.get("original_request")) for part in contexts(body) if "goal" in part],
                    [("Verify the source", kept)])
            reply(q, calls=[call("look", "get_tasks", {})])
            body, q, bought = asked("the task is asked after its compaction")
            s.equal(said[1], (bought, "own private checkpoint" in texts(body),
                              [part["original_request"] for part in contexts(body) if part.get("original_request")][:1]), (1, True, [kept]))
            reply(q, "done")
            s.until("the task is complete", o, lambda: o.rows("SELECT status FROM work_nodes") == [("completed",)])
            ctx.witness("tests/unit/test_work_protocol_continuity.py::"
                        "test_original_trigger_requirements_survive_goal_rewrite_and_business_resume",
                        *(f"{s.name} behaviour: {what}" for what in said))
        return {"event": event}

    def own_branch(t):
        """A worker reads every Work of the conversation, and ends or resumes only what is below it (work_queries.py `_query`)."""
        q, worker = t.pair()
        reply(worker, calls=[call(t.id("read"), "get_tasks", {"id": t.P}), call(t.id("stop"), "manage_task", {"action": "cancel", "id": t.P}),
                             call(t.id("nested"), "start_subtask", {"goal": "check a nested result"})])
        asked = [t.wire("the worker and the one below it are asked") for _ in range(2)]
        seen, worker = next((results(body, {t.id(n) for n in ("read", "stop", "nested")}), held) for body, held in asked
                            if results(body, {t.id("nested")}))
        nested = seen[t.id("nested")]["child_id"]
        t.equal("the worker reads its parent, without what was done in it, and may not stop it",
                (seen[t.id("read")].get("id"), seen[t.id("read")].get("status"), "recent_activity" in seen[t.id("read")],
                 "error" in seen[t.id("stop")] or seen[t.id("stop")].get("ok") is False, t.status(t.P)[0]),
                (t.P, "running", False, True, "active"))
        for action, state in (("fail", "failed"), ("resume", "active"), ("cancel", "cancelled")):
            reply(worker, calls=[call(t.id(action), "manage_task", {"action": action, "id": nested})])
            asked = [t.wire(f"the worker is asked after its {action}") for _ in range(2 if action == "resume" else 1)]
            worker, = [held for body, held in asked if results(body, {t.id(action)})]
            t.equal(f"the worker's {action} reaches its own worker alone",
                    (t.status(nested)[0], t.status(t.C)[0], t.status(t.P)[0]), (state, "active", "active"))
        sibling = t.id("sibling")
        reply(q, calls=[call(sibling, "start_subtask", {"goal": "sibling goal"})])
        asked = [t.wire("the parent and the new worker are asked") for _ in range(2)]
        (body, q), = [(body, held) for body, held in asked if results(body, {sibling})]
        other = results(body, {sibling})[sibling]["child_id"]
        reply(q, calls=[call(t.id("branch"), "manage_task", {"action": "cancel", "id": t.C})])
        _, q = t.wire("the parent is asked after stopping one branch")
        t.equal("stopping one branch leaves the parent and the other worker", [t.status(work)[0] for work in (t.C, t.P, other)],
                ["cancelled", "active", "active"])
        for body, held in asked:
            if not results(body, {sibling}):
                reply(held, "done")
        t.ends(other, "completed")
        reply(q, calls=[finish(t.id("done"))])
        t.ends(t.P, "completed")

    def old_session(t):
        """subagent_repository.py:704-708: a worker of an earlier session is not taken up again."""
        q, cq = t.pair()
        reply(cq, "done")
        t.ends(t.C, "completed")
        reply(q, calls=[finish(t.id("done"))])
        t.ends(t.P, "completed")
        t.o.op("person", "set-admin", t.o.actor, "true")
        event = t.o.human("/ai new")
        t.until("a new session begins", lambda: t.o.rows("SELECT 1 FROM main_controls WHERE event=?", event))
        t.o.human("把刚才那个子任务再跑一次")
        _, q = t.wire("the model is asked in the new session")
        runs = "SELECT count(*) FROM work_runs WHERE work=?"
        before = t.o.rows(runs, t.C)
        _, q, seen = t.b.ask(q, call(t.id("again"), "manage_task", {"action": "resume", "id": t.C}))
        t.equal("a worker of an earlier session is refused, and does not run again",
                ("subagent_not_owned" in json.dumps(seen), t.status(t.C)[0], t.o.rows(runs, t.C)), (True, "completed", before))
        reply(q, "好的")

    def one_place(t):
        """One worker runs at a time: a worker that waits for its parent takes no place, and the next begins once the one
        before it is over."""
        q = t.begin()
        reply(q, calls=[call(t.id(name), "start_subtask", {"goal": f"{name} part of {t.tag}"}) for name in ("parked", "first", "second")])
        said, first = {}, None
        for _ in range(2):
            body, held = t.wire("the parent and the first worker are asked")
            got = results(body, {t.id(name) for name in ("parked", "first", "second")})
            if got:
                q, said = held, got
            else:
                first = body, held
        t.s.check(t.name("the parent and one worker are asked"), len(said) == 3 and first is not None)
        work = {name: said[t.id(name)]["child_id"] for name in ("parked", "first", "second")}
        t.s.check(t.name("the first of the three begins"), work["parked"] in current(first[0]))
        reply(q, calls=[call(t.id("wait"), "wait", {"for": [{"seconds": 3600}]})])
        t.until("the parent waits", lambda: t.o.rows(armed, t.P))
        reply(first[1], calls=[t.question("which part?")])

        def next_of(name):
            """The next worker's request; the parent, woken by the question, goes back to its wait beside it."""
            for _ in range(2):
                body, held = t.wire(f"the {name} worker is asked")
                if work[name] in current(body):
                    return held
                reply(held, calls=[call(t.id("wait-" + name), "wait", {"for": [{"seconds": 3600}]})])
            t.s.check(t.name(f"the {name} worker is asked"), False)

        def begun(name):
            return t.requests(work[name])

        one = next_of("first")
        time.sleep(1.5)
        alone = t.equal("while it runs the third has not begun; the waiting one holds no place, and its parent was told once",
                        (t.status(work["parked"])[0], len(t.questions()), begun("first"), begun("second")),
                        ("need_input", 1, 1, 0))
        reply(one, "done")
        t.ends(work["first"], "completed")
        two = next_of("second")
        after = t.equal("the third begins once the second is over", (begun("first"), begun("second")), (1, 1))
        reply(two, "done")
        t.ends(work["second"], "completed")
        t.witness("scheduler_counts_execution_while_maintenance_only_publishes_results", alone, after, file=CHECKPOINT)

    return [("work-endings", staged("endings", answered_then_final, answered_then_finish, said_it_was_saved, empty_final,
                                    empty_final_to_the_caller)),
            ("worker-resumed", staged("resumed", paused_then_resumed, asking_then_resumed, failed_then_resumed, original_kept)),
            ("worker-branch", staged("branch", own_branch, old_session)), ("work-compacted", compacted),
            # One worker at a time: a grandchild begins only after the worker that started it is over.
            ("worker-dispatch", staged("dispatch", dispatched_beside_the_end, worker_ends_with_everything, one_place,
                                       environment={**os.environ, "SUBAGENT_CONCURRENCY": "1"})),
            ("worker-questions", staged("workers", question_before_the_parents_end, question_to_a_closed_parent, end_then_question_live,
                                        end_then_question_closed, question_wakes_a_waiting_parent))]
