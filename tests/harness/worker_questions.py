"""CORE-064: a worker's question, report and end against a parent that is live, waiting or over. Each scene's calls are
those of the upstream test it witnesses in test_subagent_lifecycle.py or test_work_settlement_writer.py; the case passes
its Bench and helpers in."""

import time

from tests.harness.compact import call, reply

NODE = "tests/unit/test_subagent_lifecycle.py::test_"
SETTLED = "tests/unit/test_work_settlement_writer.py::test_"


def finish(id, result=None):
    return call(id, "manage_task", {"action": "finish", **({"result": result} if result else {})})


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

    def staged(path, *parts):
        def scenario(ctx, s):
            with Bench(ctx, s, path, tools=("probe",), binding=True) as b, b.running():
                s.behaviour()
                for part in parts:
                    part(Pair(ctx, s, b, part.__name__.replace("_", " ")))
            return {"scenes": len(parts)}
        return scenario

    def dispatched_beside_the_end(t):
        q = t.begin()
        reply(q, calls=[finish(t.id("done")),
                        call(t.id("spawn"), "start_subtask", {"goal": "dispatch original child"})])
        body, cq = t.wire("the child started beside the finish is asked")
        t.ends(t.P, "completed")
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
        over(t, q)
        reply(nested, "晚到的回复")
        t.witness("child_question_keeps_its_remaining_calls_and_retires_parent_completion", ran, kept)

    def over(t, q):
        """The parent stops its worker and completes, so the next scene begins with nothing open."""
        reply(q, calls=[call(t.id("stop"), "manage_task", {"action": "cancel", "id": t.C}), finish(t.id("over"))])
        t.ends(t.P, "completed")

    def closed(t):
        q, cq = t.pair()
        reply(q, calls=[finish(t.id("closed"))])
        t.ends(t.P, "completed")
        return cq, t.node(t.P)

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

    return [("work-endings", staged("endings", answered_then_final, answered_then_finish, said_it_was_saved, empty_final,
                                    empty_final_to_the_caller)),
            ("worker-questions", staged("workers", dispatched_beside_the_end, worker_ends_with_everything,
                                        question_before_the_parents_end, question_to_a_closed_parent, end_then_question_live,
                                        end_then_question_closed, question_wakes_a_waiting_parent))]
