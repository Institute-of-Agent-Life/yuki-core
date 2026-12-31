"""CORE-064, upstream #924: what a child returned is read once by its parent's model before that parent completes, and
what a parent stopped itself, or a parent that is over, buys no request. Each scene's inputs are those of the upstream
test it witnesses in test_unread_subtask_result_e2e.py; the case passes its Bench and the frame helpers in."""

import json
import threading
import time
import uuid

from tests.harness.compact import call, reply

NODE = "tests/integration/test_unread_subtask_result_e2e.py::test_"
RELEASED = ("tests/integration/test_delegation_resume_parent_e2e.py::"
            "test_release_by_another_work_lets_the_deferred_parent_complete")
UNREAD = ("SELECT count(*) FROM work_mail m WHERE m.work=? AND m.kind='child_terminal' AND m.body IS NOT NULL "
          "AND m.id>coalesce((SELECT watermark FROM work_consumption c WHERE c.work=m.work),0)")
# Longer than the 2 s pass that commits a finish nothing holds any more, so that pass has run at least once.
QUIET = 2.5


def finish(id, result="已交出"):
    return call(id, "manage_task", {"action": "finish", "result": result})


def scenes(Bench, http, http_json, phone, key, results, texts):
    class Stage:
        """P delegates and ends; the case decides when each native turn ends."""

        def __init__(self, ctx, s, b):
            self.ctx, self.s, self.b, self.o, self.model, self.c = ctx, s, b, b.o, b.model, b.connector

        def paid(self):
            return self.o.rows("SELECT count(*) FROM model_requests")[0][0]

        def status(self, work):
            return self.o.rows("SELECT status FROM work_nodes WHERE id=?", work)[0][0]

        def open(self, tag, *labels):
            """A request in which P delegates each label: P, the records, their first controls, P's open request."""
            records, parent, prompts, q = self.b.started(
                "整理巡检结果 " + tag, *((f"检查 {tag}-{label}", {"cwd": f"/{tag}-{label}"}) for label in labels))
            return parent, records, prompts, q

        def text(self, tag, label):
            return f"{tag}-{label} 的结果"

        def returns(self, tag, label, record, prompt, kind="completed"):
            self.b.notify(record, f"end-{label}", {"kind": kind, "control": key(prompt), "text": self.text(tag, label)})

        def deferred(self, tag, parent):
            self.s.until(f"{tag}: the parent that ended waits for what it still owns", self.o, lambda: self.o.rows(
                "SELECT 1 FROM work_deferred_completions WHERE work=?", parent))
            what = f"{tag}: the parent that ended while its delegation runs is not completed"
            self.s.equal(what, self.status(parent), "active")
            return what

        def quiet(self, tag, parent, state, paid):
            """No driver buys a request once more: `parent` is `state`, and `paid` requests were made in all."""
            time.sleep(QUIET)
            what = f"{tag}: nothing more is asked, and the parent is {state}"
            self.s.equal(what, (self.paid(), self.model.wires.empty(), self.status(parent)), (paid, True, state))
            return what

        def reads_once(self, tag, parent, shown, paid):
            """The one request after `paid` shows each text once; P answers with a message and its finish, and is over."""
            s, o = self.s, self.o
            body, q = s.wire(f"{tag}: the parent is asked over what came back", o, self.model)
            read = f"{tag}: the request shows each unread result once"
            s.equal(read, [texts(body).count(text) for text in shown], [1] * len(shown))
            sent = len(self.model.deliveries)
            reply(q, calls=[call("report", "send", {"text": "结果已核对"}), finish("read-finish", "核对完")])
            s.until(f"{tag}: the parent completes", o, lambda: self.status(parent) == "completed")
            over = f"{tag}: one request read it, one message went out, and nothing is unread"
            s.equal(over, (self.paid() - paid, len(self.model.deliveries) - sent, o.rows(UNREAD, parent),
                           o.rows("SELECT summary FROM work_nodes WHERE id=?", parent)), (1, 1, [(0,)], [("核对完",)]))
            return [read, over, self.quiet(tag, parent, "completed", paid + 1)]

        def witness(self, node, *whats):
            self.ctx.witness(NODE + node, *(f"{self.s.name} behaviour: {what}" for what in whats))

    def staged(path, *parts):
        def scenario(ctx, s):
            with Bench(ctx, s, path, binding=True) as b, b.running():
                s.behaviour()
                stage = Stage(ctx, s, b)
                for part in parts:
                    part(stage)
            return {"scenes": len(parts)}
        return scenario

    ENDINGS = {"finish": lambda q: reply(q, calls=[finish("finish")]), "final_text": lambda q: reply(q, "已经交给电脑处理。")}

    def after_the_ending(t):
        for ending, end in ENDINGS.items():
            tag = "after " + ending
            parent, (a,), (pa,), q = t.open(tag, "A")
            end(q)
            waits, paid = t.deferred(tag, parent), t.paid()
            t.returns(tag, "A", a, pa)
            t.witness(f"delegation_result_after_the_ending_is_read_once[{ending}]", waits,
                      *t.reads_once(tag, parent, [t.text(tag, "A")], paid))

    def under_the_ending(t):
        for ending, end in ENDINGS.items():
            tag = "under " + ending
            parent, (a,), (pa,), q = t.open(tag, "A")
            t.returns(tag, "A", a, pa)
            paid = t.paid()
            end(q)
            t.witness(f"result_arriving_under_the_ending_is_read_first[{ending}]",
                      *t.reads_once(tag, parent, [t.text(tag, "A")], paid))

    def one_after_another(t):
        tag = "one by one"
        parent, (a, b), (pa, pb), q = t.open(tag, "A", "B")
        reply(q, calls=[finish("finish")])
        first, paid = t.deferred(tag, parent), t.paid()
        t.returns(tag, "A", a, pa)
        body, q = t.s.wire(f"{tag}: the first result is read while the second runs", t.o, t.model)
        shown = f"{tag}: the first request shows only what returned"
        t.s.equal(shown, [texts(body).count(t.text(tag, label)) for label in "AB"], [1, 0])
        reply(q, calls=[finish("finish-2", "A 已核对")])
        again = f"{tag}: the parent ends again and waits for the second"
        t.s.until(again, t.o, lambda: t.o.rows(
            "SELECT 1 FROM work_deferred_completions WHERE work=? AND summary='A 已核对'", parent))
        t.s.equal(again, (t.status(parent), t.paid() - paid), ("active", 1))
        paid = t.paid()
        t.returns(tag, "B", b, pb)
        read = t.reads_once(tag, parent, [t.text(tag, "B")], paid)
        once = f"{tag}: each result was delivered to the parent once"
        t.s.equal(once, t.o.rows("SELECT body FROM work_mail WHERE work=? AND kind='child_terminal' ORDER BY id", parent),
                  [(t.text(tag, "A"),), (t.text(tag, "B"),)])
        t.witness("results_returned_one_after_another_are_each_read", first, shown, again, once, *read)

    def armed(t, tag, parent):
        what = f"{tag}: the parent's own wait is the one that holds"
        t.s.until(what, t.o, lambda: t.o.rows("SELECT 1 FROM work_waits WHERE work=? AND state='armed'", parent))

    def still_waits(t, tag, parent, paid):
        time.sleep(QUIET)
        what = f"{tag}: the wait goes on over the one result, and no request is bought"
        t.s.equal(what, (t.o.rows("SELECT state FROM work_waits WHERE work=?", parent), t.o.rows(UNREAD, parent),
                         t.paid(), t.model.wires.empty()), ([("armed",)], [(1,)], paid, True))
        return what

    def all_wait(t):
        tag = "wait for all"
        parent, (a, b), (pa, pb), q = t.open(tag, "A", "B")
        reply(q, calls=[call("wait-all", "wait", {"for": [{"run": a}, {"run": b}], "all": True})])
        armed(t, tag, parent)
        paid = t.paid()
        t.returns(tag, "A", a, pa)
        held = still_waits(t, tag, parent, paid)
        t.returns(tag, "B", b, pb)
        t.witness("all_wait_is_not_cut_short_by_one_result", held,
                  *t.reads_once(tag, parent, [t.text(tag, "A"), t.text(tag, "B")], paid))

    def wait_over_unread(t):
        tag = "wait over unread"
        parent, (a, b), (pa, pb), q = t.open(tag, "A", "B")
        t.returns(tag, "A", a, pa)
        paid = t.paid()
        reply(q, calls=[call("wait-b", "wait", {"for": [{"run": b}]})])
        armed(t, tag, parent)
        held = still_waits(t, tag, parent, paid)
        t.returns(tag, "B", b, pb)
        t.witness("wait_settled_over_an_unread_result_keeps_waiting", held,
                  *t.reads_once(tag, parent, [t.text(tag, "A"), t.text(tag, "B")], paid))

    def cancelled_by_parent(t):
        tag = "cancelled by the parent"
        parent, (a,), (pa,), q = t.open(tag, "A")
        _, q, _ = t.b.ask(q, call("cancel-a", "manage_task", {"action": "cancel", "id": a, "text": "不需要了"}))
        t.c.sent(t.c.take(f"{tag}: the cancel is written out"))
        stopped = f"{tag}: the delegation is cancelled at once"
        t.s.equal(stopped, t.status(a), "cancelled")
        reply(q, calls=[finish("finish")])
        waits, paid = t.deferred(tag, parent), t.paid()
        t.returns(tag, "A", a, pa, kind="cancelled")
        t.s.until(f"{tag}: the native end completes the parent", t.o, lambda: t.status(parent) == "completed")
        t.witness("child_cancelled_by_the_parent_buys_no_request", stopped, waits, t.quiet(tag, parent, "completed", paid))

    def worker(t, tag, goal):
        """P and the worker of Yuki's own it starts, each with its open request."""
        t.o.human("整理巡检结果 " + tag)
        _, q = t.s.wire(f"{tag}: the model is asked", t.o, t.model)
        reply(q, calls=[call("start", "manage_task", {"action": "start", "goal": "整理巡检结果 " + tag}),
                        call("worker", "start_subtask", {"goal": goal})])
        asked = [t.s.wire(f"{tag}: the parent and its worker are asked", t.o, t.model) for _ in range(2)]
        mine = [(body, q) for body, q in asked if results(body, {"worker"})]
        theirs = [(body, q) for body, q in asked if not results(body, {"worker"})]
        t.s.check(f"{tag}: the parent and its worker each have a request", len(mine) == 1 and len(theirs) == 1)
        child = results(mine[0][0], {"worker"})["worker"]["child_id"]
        return t.o.rows("SELECT parent FROM work_nodes WHERE id=?", child)[0][0], child, mine[0][1], theirs[0][1]

    def worker_cancelled_under_the_ending(t):
        tag = "worker cancelled under the ending"
        parent, child, q, cq = worker(t, tag, "检查 A")
        paid = t.paid()
        reply(q, calls=[call("cancel-a", "manage_task", {"action": "cancel", "id": child, "text": "不需要了"}), finish("finish")])
        t.s.until(f"{tag}: the parent completes", t.o, lambda: t.status(parent) == "completed")
        stopped = f"{tag}: the worker is cancelled"
        t.s.equal(stopped, t.status(child), "cancelled")
        reply(cq, "晚到的回复")
        t.witness("worker_cancelled_under_the_ending_buys_no_request", stopped, t.quiet(tag, parent, "completed", paid))

    def worker_after_the_ending(t):
        tag = "worker after the ending"
        parent, child, q, cq = worker(t, tag, "检查 A")
        reply(q, calls=[finish("finish")])
        waits, paid, text = t.deferred(tag, parent), t.paid(), t.text(tag, "A")
        reply(cq, calls=[finish("w-finish", text)])
        read = t.reads_once(tag, parent, [text], paid)
        ended = f"{tag}: the worker completed with that result"
        t.s.equal(ended, t.o.rows("SELECT status,summary FROM work_nodes WHERE id=?", child), [("completed", text)])
        t.witness("worker_result_after_the_ending_is_read_once", waits, ended, *read)

    def worker_reports(t):
        """A worker's word on its progress is no result: the parent that ends beside it still ends."""
        tag = "progress"
        parent, child, q, cq = worker(t, tag, "检查 A")
        _, cq, _ = t.b.ask(cq, call("w-note", "message_task", {"text": "进度过半 " + tag}))
        paid, text = t.paid(), t.text(tag, "A")
        reply(q, calls=[finish("finish")])
        t.deferred(tag, parent)
        t.quiet(tag, parent, "active", paid)
        reply(cq, calls=[finish("w-finish", text)])
        t.reads_once(tag, parent, ["进度过半 " + tag, text], paid)

    def worker_failed(t):
        tag = "failed worker"
        parent, child, q, cq = worker(t, tag, "检查 A")
        reply(q, calls=[finish("finish")])
        waits, paid, text = t.deferred(tag, parent), t.paid(), "缺少资料 " + tag
        reply(cq, calls=[call("w-fail", "manage_task", {"action": "fail", "text": text})])
        read = t.reads_once(tag, parent, [text], paid)
        ended = f"{tag}: the worker failed with that reason"
        t.s.equal(ended, t.o.rows("SELECT status,summary FROM work_nodes WHERE id=?", child), [("failed", text)])
        t.witness("failed_worker_is_a_returned_result", waits, ended, *read)

    def state(t, work):
        return t.o.op("control", "read", "work.get", json.dumps({"id": work}))

    def worker_paused(t):
        tag = "paused worker"
        parent, child, q, cq = worker(t, tag, "检查 A")
        reply(q, calls=[finish("finish")])
        waits, paid = t.deferred(tag, parent), t.paid()
        reply(cq, calls=[call("w-pause", "manage_task", {"action": "pause"})])
        t.s.until(f"{tag}: the parent completes", t.o, lambda: t.status(parent) == "completed")
        over = t.quiet(tag, parent, "completed", paid)
        paused = f"{tag}: the worker stays suspended"
        t.s.equal(paused, state(t, child)["state"], "suspended")
        t.witness("worker_that_only_pauses_buys_no_request", waits, over, paused)

    def together(t):
        """Upstream runs no scheduler pass between the two returns; here the parent is paused over them."""
        tag = "together"
        parent, (a, b), (pa, pb), q = t.open(tag, "A", "B")
        reply(q, calls=[finish("finish")])
        waits, paid = t.deferred(tag, parent), t.paid()
        owner = t.o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        t.o.op("work", "suspend", owner, t.o.actor, parent, "两个结果一起回来")
        t.returns(tag, "A", a, pa)
        t.returns(tag, "B", b, pb)
        stored = f"{tag}: both results are unread, and nothing was asked"
        t.s.equal(stored, (t.o.rows(UNREAD, parent), t.paid(), t.status(parent)), ([(2,)], paid, "active"))
        t.o.op("control", "write", "work.resume", json.dumps(
            {"id": parent, "request_id": str(uuid.uuid4()), "expected_revision": state(t, parent)["revision"]}))
        t.witness("results_returned_together_are_read_in_one_request", waits, stored,
                  *t.reads_once(tag, parent, [t.text(tag, "A"), t.text(tag, "B")], paid))

    def large(t):
        tag = "large"
        parent, (a, b), (pa, pb), q = t.open(tag, "A", "B")
        reply(q, calls=[finish("finish")])
        waits, paid = t.deferred(tag, parent), t.paid()
        owner = t.o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        t.o.op("work", "suspend", owner, t.o.actor, parent, "两个结果一起回来")
        whole = {label: t.text(tag, label) * 1000 for label in "AB"}
        for label, record, prompt in (("A", a, pa), ("B", b, pb)):
            t.b.notify(record, f"end-{label}", {"kind": "completed", "control": key(prompt), "text": whole[label]})
        t.o.op("control", "write", "work.resume", json.dumps(
            {"id": parent, "request_id": str(uuid.uuid4()), "expected_revision": state(t, parent)["revision"]}))
        body, q = t.s.wire(f"{tag}: the parent is asked over the first result", t.o, t.model)
        first = f"{tag}: one request takes one larger result whole, and only it"
        t.s.equal(first, [texts(body).count(whole[label]) for label in "AB"], [1, 0])
        reply(q, calls=[finish("finish-2", "A 已核对")])
        body, q = t.s.wire(f"{tag}: the parent is asked over the second result", t.o, t.model)
        second = f"{tag}: the next request shows the other one, and each once"
        t.s.equal(second, [texts(body).count(whole[label]) for label in "AB"], [1, 1])
        reply(q, calls=[finish("finish-3", "B 已核对")])
        t.s.until(f"{tag}: the parent completes", t.o, lambda: t.status(parent) == "completed")
        t.witness("large_results_returned_together_are_all_read", waits, first, second,
                  t.quiet(tag, parent, "completed", paid + 2))

    def released_elsewhere(t):
        tag = "released by another Work"
        parent, (a,), (pa,), q = t.open(tag, "A")
        reply(q, calls=[finish("finish")])
        waits = t.deferred(tag, parent)
        t.o.human("另一件事 " + tag)
        _, q = t.s.wire(f"{tag}: another request is asked", t.o, t.model)
        _, q, seen = t.b.ask(q, call("other", "manage_task", {"action": "start", "goal": "另一件事 " + tag}),
                             call("release-1", "manage_task", {"action": "release", "id": a}))
        paid = t.paid()
        ended = f"{tag}: the released delegation reads as cancelled"
        t.s.equal(ended, (seen["release-1"].get("ok", True), t.status(a)), (True, "cancelled"))
        detach = t.c.take(f"{tag}: the release is written out")
        t.c.sent(detach)
        t.b.notify(a, "rcpt-A", {"kind": "control_receipt", "control": key(detach), "outcome": "detached"})
        t.s.until(f"{tag}: the parent completes", t.o, lambda: t.status(parent) == "completed")
        over = f"{tag}: the parent completes with its own finish, and no request is made for it"
        t.s.equal(over, (t.o.rows("SELECT summary FROM work_nodes WHERE id=?", parent), t.paid()), ([("已交出",)], paid))
        reply(q, calls=[finish("other-done")])
        t.ctx.witness(RELEASED, *(f"{t.s.name} behaviour: {what}" for what in (waits, ended, over)))

    def failing_parent(t):
        tag = "failing parent"
        parent, (a,), (pa,), q = t.open(tag, "A")
        t.returns(tag, "A", a, pa)
        paid = t.paid()
        reply(q, calls=[call("fail", "manage_task", {"action": "fail", "text": "放弃"})])
        t.s.until(f"{tag}: the parent fails", t.o, lambda: t.status(parent) == "failed")
        t.witness("failing_parent_is_not_asked", t.quiet(tag, parent, "failed", paid))

    def cancelled_parent(t):
        tag = "cancelled parent"
        parent, (a,), (pa,), q = t.open(tag, "A")
        reply(q, calls=[finish("finish")])
        waits, paid, token = t.deferred(tag, parent), t.paid(), phone(t.o)
        revision = http_json(t.o, "/client/v1/works/" + parent, token).get("revision")
        status, _ = http(t.o, "POST", f"/client/v1/works/{parent}/cancel", token,
                         {"request_id": str(uuid.uuid4()), "expected_revision": revision})
        t.s.equal(f"{tag}: the person cancels it", (status, t.status(parent)), (200, "cancelled"))
        t.c.sent(t.c.take(f"{tag}: the delegation's cancel is written out"))
        t.returns(tag, "A", a, pa)
        t.witness("cancelled_parent_is_not_asked", waits, t.quiet(tag, parent, "cancelled", paid))

    def interrupted_elsewhere(t):
        tag = "interrupted by someone else"
        parent, (a,), (pa,), q = t.open(tag, "A")
        reply(q, calls=[finish("finish")])
        t.deferred(tag, parent)
        paid = t.paid()
        t.returns(tag, "A", a, pa, kind="cancelled")
        ended = f"{tag}: the interrupted delegation reads as cancelled"
        t.s.equal(ended, t.status(a), "cancelled")
        t.witness("turn_interrupted_by_someone_else_is_read", ended,
                  *t.reads_once(tag, parent, [t.text(tag, "A")], paid))

    def racing(t):
        tag = "racing the settlement"
        parent, (a,), (pa,), q = t.open(tag, "A")
        paid = t.paid()
        native = threading.Thread(target=t.returns, args=(tag, "A", a, pa))
        native.start()
        reply(q, calls=[finish("finish")])
        read = t.reads_once(tag, parent, [t.text(tag, "A")], paid)
        native.join(10)
        t.witness("result_racing_the_settlement_is_read_once", *read)

    def worker_delegates(t):
        tag = "a worker that delegates"
        parent, child, q, cq = worker(t, tag, "检查 A")
        reply(q, calls=[call("parent-wait", "wait", {"for": [{"seconds": 3600}]})])
        armed(t, tag, parent)
        _, cq, seen = t.b.ask(cq, call("b", "start_subtask", {"goal": "检查 B", "cwd": "/B",
                                                              "executor": {"agent": "claude", "device": t.b.mine}}))
        record = seen["b"]["child_id"]
        prompt = t.c.take(f"{tag}: the worker's delegation is written out")
        t.c.sent(prompt)
        reply(cq, calls=[finish("w-finish", "A 的结果")])
        waits, paid = t.deferred(tag, child), t.paid()
        t.returns(tag, "B", record, prompt)
        body, cq = t.s.wire(f"{tag}: the worker is asked over its delegation's result", t.o, t.model)
        read = f"{tag}: the worker's request shows the result"
        t.s.equal(read, texts(body).count(t.text(tag, "B")), 1)
        reply(cq, calls=[finish("w-finish-2", "A 核对了 B")])
        t.s.until(f"{tag}: the worker completes", t.o, lambda: t.status(child) == "completed")
        over = f"{tag}: one request read it, and the worker's own result is unread by its parent"
        t.s.equal(over, (t.paid() - paid, t.o.rows(UNREAD, parent), t.o.rows("SELECT summary FROM work_nodes WHERE id=?", child)),
                  (1, [(1,)], [("A 核对了 B",)]))
        t.witness("worker_reads_its_own_delegation_before_it_completes", waits, read, over)

    return [("unread-ending", staged("unread-a", after_the_ending, under_the_ending, racing, interrupted_elsewhere)),
            ("unread-waits", staged("unread-b", one_after_another, all_wait, wait_over_unread)),
            ("unread-stopped", staged("unread-c", cancelled_by_parent, worker_cancelled_under_the_ending, failing_parent,
                                      cancelled_parent, worker_delegates)),
            ("unread-workers", staged("unread-d", worker_after_the_ending, worker_failed, worker_paused, worker_reports)),
            ("unread-together", staged("unread-e", together, large, released_elsewhere))]
