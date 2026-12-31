"""CORE-064, upstream #709 and #844: another Work resumes a delegation. The record moves to its resumer, every Work that
waits on it is woken by its own conditions, and each round's result goes once to the Work that owned that round. Each
scene's inputs are those of the upstream test it witnesses; the case passes its Bench and the frame helpers in. Where
upstream moves its clock an hour, a scene waits for a condition a few seconds away."""

import json
import re
import time
from datetime import datetime, timedelta, timezone

from tests.harness.compact import call, reply

WAITS = "tests/integration/test_delegation_wait_ownership_e2e.py::test_"
PARENTS = "tests/integration/test_delegation_resume_parent_e2e.py::test_"
QUIET = 2.5
FIRST, SECOND = "第一轮结果", "第二轮结果"


def finish(id):
    return call(id, "manage_task", {"action": "finish", "result": "完成"})


def scenes(Bench, key, request, results, texts, armed):
    class Story:
        """P and W are Works of one person in one conversation; D is the delegation P started."""

        def __init__(self, ctx, s, b, tag):
            self.ctx, self.s, self.b, self.tag = ctx, s, b, tag
            self.o, self.model, self.c = b.o, b.model, b.connector
            self.P = self.W = self.D = self.first = self.second = None

        def name(self, what):
            return f"{self.tag}: {what}"

        def equal(self, what, actual, expected):
            self.s.equal(self.name(what), actual, expected)
            return self.name(what)

        def until(self, what, fn):
            self.s.until(self.name(what), self.o, fn)

        def wire(self, what):
            return self.s.wire(self.name(what), self.o, self.model)

        def status(self, work):
            return self.o.rows("SELECT status FROM work_nodes WHERE id=?", work)[0][0]

        def owner(self):
            return self.o.rows("SELECT parent FROM work_nodes WHERE id=?", self.D)[0][0]

        def received(self, work):
            """The results of D that `work` was given, in order."""
            return [body for body, in self.o.rows(
                "SELECT m.body FROM work_mail m JOIN work_result_boundaries r ON r.mail=m.id AND r.work=? "
                "WHERE m.work=? ORDER BY m.id", self.D, work)]

        def signal(self, work):
            """Why `work` last woke from a wait: the outcome and each condition's hit."""
            body, = self.o.rows("SELECT body FROM work_mail WHERE work=? AND kind='wait_signal' ORDER BY id DESC LIMIT 1", work)[0]
            body = json.loads(body)
            return body["outcome"], [term["hit"] for term in body["conditions"]]

        def signals(self, work):
            return self.o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='wait_signal'", work)[0][0]

        def waits(self, q, work, id, conditions, **more):
            """Answer the open request of `work` with a wait, and see it hold."""
            reply(q, calls=[call(id, "wait", {"for": conditions, **more})])
            self.until("the wait " + id + " holds", lambda: self.o.rows(armed, work))

        def delegate(self):
            (self.D,), self.P, (self.first,), q = self.b.started("修好登录 " + self.tag, ("修登录 " + self.tag, {"cwd": "/D"}))
            return q

        def ends(self, event, prompt, text, kind="completed"):
            payload = {"kind": kind, "control": key(prompt), "text": text, "session_id": "native-" + self.tag.replace(" ", "-")}
            self.b.notify(self.D, event, payload)

        def p_read(self):
            """P waited for D, was woken by its first round and has read it: P's open request."""
            self.waits(self.delegate(), self.P, "p-1", [{"run": self.D}])
            self.ends("first", self.first, FIRST)
            body, q = self.wire("the first round wakes its parent")
            self.s.check(self.name("the parent reads the first round"), FIRST in texts(body))
            return q

        def asks(self, *calls):
            """A new request of the person starts W, whose first batch ends with `calls`: W's open request, the results."""
            self.o.human("登录再补一条 " + self.tag)
            _, q = self.wire("the model is asked again")
            _, q, seen = self.b.ask(q, call("w", "manage_task", {"action": "start", "goal": "登录再补一条 " + self.tag}), *calls)
            self.W = seen["w"].get("work_id") or seen["w"]["id"]
            return q, seen

        def resume(self):
            """W continues D in the same native session: W's open request."""
            q, seen = self.asks(call("resume", "manage_task", {"action": "resume", "id": self.D, "text": "再补一条"}))
            self.second = self.c.take(self.name("the resumed round's prompt is written out"))
            self.c.sent(self.second)
            return q

        def moved(self):
            return self.equal("the record moved to the Work that resumed it", self.owner(), self.W)

        def woken(self, what, *works):
            """The next request of each of `works`, whichever comes first."""
            found = {}
            for _ in works:
                body, q = self.wire(what)
                mine = [work for work in works if re.search(r"work_id\W+" + re.escape(work), texts(body))]
                self.s.check(self.name(what + ": each request is one Work's"), len(mine) == 1 and mine[0] not in found)
                found[mine[0]] = (body, q)
            return [found[work] for work in works]

        def done(self, *queues):
            for n, q in enumerate(queues):
                reply(q, calls=[finish(f"done-{n}")])

        def completed(self, *works):
            self.until("every Work completes", lambda: [self.status(work) for work in works] == ["completed"] * len(works))

        def quiet(self, what):
            """No further request is made and no wait is delivered."""
            paid, signals = self.o.rows("SELECT count(*) FROM model_requests"), [self.signals(w) for w in (self.P, self.W)]
            time.sleep(QUIET)
            return self.equal(what, (self.o.rows("SELECT count(*) FROM model_requests"), self.model.wires.empty(),
                                     [self.signals(w) for w in (self.P, self.W)]), (paid, True, signals))

        def each_got_its_own(self):
            return self.equal("each round's result went once to the Work that owned it",
                              (self.received(self.P), self.received(self.W)), ([FIRST], [SECOND]))

        def hit(self, status="completed"):
            return f"child:{self.D}:{status}"

        def witness(self, node, *whats):
            self.ctx.witness(node, *(f"{self.s.name} behaviour: {what}" for what in whats))

    def staged(path, *parts):
        def scenario(ctx, s):
            with Bench(ctx, s, path) as b, b.running():
                s.behaviour()
                for part in parts:
                    part(Story(ctx, s, b, part.__name__.replace("_", " ")))
            return {"scenes": len(parts)}
        return scenario

    def both_wait(t):
        """P read the first round and waits for the next; W resumed the record and waits for its round."""
        t.waits(t.p_read(), t.P, "p-2", [{"run": t.D}])
        t.waits(t.resume(), t.W, "w-1", [{"run": t.D}])
        return t.moved(), t.quiet("the running round wakes neither Work")

    def both_woken(t):
        (pb, pq), (wb, wq) = t.woken("the second round wakes both Works", t.P, t.W)
        why = t.equal("each was woken by the record's second end", (t.signal(t.P), t.signal(t.W)),
                      (("woke", [t.hit()]), ("woke", [t.hit()])))
        read = t.equal("the resumer's request shows its round's result, the earlier parent's does not",
                       (texts(wb).count(SECOND), SECOND in texts(pb)), (1, False))
        return pq, wq, why, read

    def read_parent(t):
        moved, running = both_wait(t)
        t.ends("second", t.second, SECOND)
        pq, wq, why, read = both_woken(t)
        got = t.each_got_its_own()
        t.done(pq, wq)
        t.completed(t.P, t.W)
        t.witness(WAITS + "resume_moves_the_record_and_both_works_are_woken[read]", moved, running, why, read, got,
                  t.quiet("both completed and nothing is left to deliver"))

    def busy_parent(t):
        q = t.p_read()
        t.waits(q, t.P, "p-2", [{"seconds": 14}])
        t.waits(t.resume(), t.W, "w-1", [{"run": t.D}])
        moved = t.moved()
        t.ends("second", t.second, SECOND)
        (body, wq), = t.woken("the second round wakes its owner", t.W)
        read = t.equal("only the resumer is woken, by its round, and reads it",
                       (t.signal(t.W), texts(body).count(SECOND), t.o.rows(armed, t.P), t.model.wires.empty()),
                       (("woke", [t.hit()]), 1, [(1,)], True))
        t.done(wq)
        t.completed(t.W)
        (_, pq), = t.woken("the earlier parent's time wakes it", t.P)
        why = t.equal("the earlier parent was woken by its time alone",
                      [hit.split(":")[0] for hit in t.signal(t.P)[1]], ["time"])
        got = t.each_got_its_own()
        t.done(pq)
        t.completed(t.P)
        t.witness(WAITS + "resume_moves_the_record_and_both_works_are_woken[unread]", moved, read, why, got,
                  t.quiet("both completed and nothing is left to deliver"))

    def reconnected(t):
        both_wait(t)
        t.ends("second", t.second, SECOND)
        pq, wq, why, read = both_woken(t)
        t.b.offline()
        t.b.link()
        t.ends("second", t.second, SECOND)
        t.ends("second-again", t.second, SECOND)
        got = t.each_got_its_own()
        t.done(pq, wq)
        t.completed(t.P, t.W)
        t.witness(WAITS + "reconnect_and_replay_wake_each_work_once[after_the_end]", why, read, got,
                  t.quiet("the replayed end wakes nobody again"))

    def earlier_parent_completes(t):
        t.waits(t.p_read(), t.P, "p-2", [{"seconds": 6}])
        t.waits(t.resume(), t.W, "w-1", [{"run": t.D}])
        (body, pq), = t.woken("the earlier parent's time wakes it", t.P)
        gone = t.equal("its request names the record no more", t.D in texts(body), False)
        t.done(pq)
        t.completed(t.P)
        over = t.equal("the earlier parent completes while the resumed round runs",
                       (t.status(t.P), t.status(t.D), t.owner()), ("completed", "active", t.W))
        t.ends("second", t.second, SECOND)
        (_, wq), = t.woken("the second round wakes its owner", t.W)
        got = t.each_got_its_own()
        t.done(wq)
        t.completed(t.W)
        t.witness(WAITS + "earlier_parent_completes_while_the_resumed_round_runs", gone, over, got)

    def explicit_all(t):
        t.waits(t.p_read(), t.P, "p-2", [{"run": t.D}, {"seconds": 14}], all=True)
        t.waits(t.resume(), t.W, "w-1", [{"run": t.D}])
        running = t.quiet("the running round wakes neither Work")
        t.ends("second", t.second, SECOND)
        (_, wq), = t.woken("the second round wakes its owner", t.W)
        held = t.equal("the earlier parent still waits for its time", (t.o.rows(armed, t.P), t.model.wires.empty()), ([(1,)], True))
        t.done(wq)
        t.completed(t.W)
        (_, pq), = t.woken("the earlier parent's time wakes it", t.P)
        outcome, hits = t.signal(t.P)
        why = t.equal("both of its conditions held", (outcome, hits[0], hits[1].split(":")[0]), ("woke", t.hit(), "time"))
        got = t.each_got_its_own()
        t.done(pq)
        t.completed(t.P)
        t.witness(WAITS + "explicit_conditions_of_the_earlier_parent_hold[all]", running, held, why, got,
                  t.quiet("nothing is left to deliver"))

    def explicit_deadline(t):
        at = (datetime.now(timezone.utc) + timedelta(seconds=14)).isoformat()
        t.waits(t.p_read(), t.P, "p-2", [{"run": t.D}], deadline=at)
        t.waits(t.resume(), t.W, "w-1", [{"run": t.D}])
        running = t.quiet("the running round wakes neither Work")
        (_, pq), = t.woken("the earlier parent's deadline wakes it", t.P)
        why = t.equal("it was woken by its deadline alone, and the resumer still waits",
                      (t.signal(t.P), t.o.rows(armed, t.W)), (("expired", [None]), [(1,)]))
        t.done(pq)
        t.completed(t.P)
        t.ends("second", t.second, SECOND)
        (_, wq), = t.woken("the second round wakes its owner", t.W)
        got = t.each_got_its_own()
        t.done(wq)
        t.completed(t.W)
        t.witness(WAITS + "explicit_conditions_of_the_earlier_parent_hold[deadline]", running, why, got,
                  t.quiet("nothing is left to deliver"))

    def only_waits(t):
        t.waits(t.delegate(), t.P, "p-1", [{"run": t.D}])
        q, _ = t.asks()
        t.waits(q, t.W, "w-1", [{"run": t.D}])
        stays = t.equal("a Work that only waits leaves the record with its parent", t.owner(), t.P)
        t.ends("first", t.first, FIRST)
        (_, pq), (_, wq) = t.woken("the round's end wakes both Works", t.P, t.W)
        got = t.equal("the result goes to the parent, and only the end to the other Work",
                      (t.received(t.P), t.received(t.W), t.signal(t.W)), ([FIRST], [], ("woke", [t.hit()])))
        t.done(pq)
        t.completed(t.P)
        _, wq, seen = t.b.ask(wq, call("w-read", "get_tasks", {"id": t.D}))
        read = t.equal("the other Work reads the result by the record's ID",
                       FIRST in json.dumps(seen["w-read"], ensure_ascii=False), True)
        t.done(wq)
        t.completed(t.W)
        t.witness(WAITS + "a_work_that_only_waits_leaves_the_record_where_it_is", stays, got, read)

    def resumer_cancelled(t):
        both_wait(t)
        t.o.human("登录那条不补了 " + t.tag)
        _, q = t.wire("the model is asked to cancel the resumer")
        reply(q, calls=[call("other", "manage_task", {"action": "start", "goal": "停掉那条"}),
                        call("cancel-w", "manage_task", {"action": "cancel", "id": t.W})])
        # The cancel's own result and the woken parent come in either order.
        asked = [t.wire("the cancel is answered and the earlier parent wakes") for _ in range(2)]
        mine = [q for body, q in asked if results(body, {"cancel-w"})]
        woken = [q for body, q in asked if not results(body, {"cancel-w"})]
        t.s.check(t.name("the cancel is answered once and one other request is made"), len(mine) == 1 and len(woken) == 1)
        t.c.sent(t.c.take(t.name("the round's cancel is written out")))
        why = t.equal("the earlier parent's wait ends with the record's cancellation",
                      (t.status(t.W), t.status(t.D), t.signal(t.P), t.status(t.P)),
                      ("cancelled", "cancelled", ("woke", [t.hit("cancelled")]), "active"))
        reply(mine[0], "取消了")
        t.done(woken[0])
        t.completed(t.P)
        t.witness(WAITS + "cancelled_resumer_ends_the_earlier_wait", why)

    def question_of_the_round(t):
        both_wait(t)
        cards = "SELECT count(*) FROM work_mail WHERE work=? AND kind='delegation_request'"
        t.b.notify(t.D, "ask", request(t.second, "bash-1"))
        (_, wq), = t.woken("the question wakes the round's owner", t.W)
        asked = t.equal("the question went to the resumer alone, and the earlier parent still waits",
                        (t.o.rows(cards, t.P), t.o.rows(cards, t.W), t.o.rows(armed, t.P)), ([(0,)], [(1,)], [(1,)]))
        _, wq, seen = t.b.ask(wq, call("answer", "message_task", {"id": t.D, "reply_to": "bash-1", "answer": "allow"}))
        respond = t.c.take(t.name("the answer is written out"))
        t.c.sent(respond)
        t.b.notify(t.D, "answered", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        t.waits(wq, t.W, "w-2", [{"run": t.D}])
        answered = t.equal("the resumer answers and waits again, and nobody else was asked",
                           (seen["answer"].get("ok", True), t.o.rows(armed, t.P), t.model.wires.empty()), (True, [(1,)], True))
        t.ends("second", t.second, SECOND)
        pq, wq, why, read = both_woken(t)
        got = t.each_got_its_own()
        t.done(pq, wq)
        t.completed(t.P, t.W)
        t.witness(WAITS + "question_of_the_resumed_round_goes_to_its_owner", asked, answered, why, read, got)

    def running_round(t):
        t.waits(t.delegate(), t.P, "p-1", [{"run": t.D}])
        q, _ = t.asks(call("resume", "manage_task", {"action": "resume", "id": t.D, "text": "再补一条"}))
        t.c.answer(t.c.take(t.name("the added input is written out")), error="conflict")
        t.waits(q, t.W, "w-1", [{"seconds": 3600}])
        stays = t.equal("resuming a round that runs moves nothing", (t.owner(), t.status(t.D), t.o.rows(armed, t.P)),
                        (t.P, "active", [(1,)]))
        t.ends("first", t.first, FIRST)
        (body, pq), = t.woken("the round's end wakes its parent", t.P)
        got = t.equal("the running round's result goes to its parent alone",
                      (t.received(t.P), t.received(t.W), texts(body).count(FIRST), t.signal(t.P)),
                      ([FIRST], [], 1, ("woke", [t.hit()])))
        t.done(pq)
        t.completed(t.P)
        t.witness(WAITS + "resume_of_a_running_round_moves_nothing", stays, got)

    def released_record(t):
        q = t.p_read()
        _, q, seen = t.b.ask(q, call("release", "manage_task", {"action": "release", "id": t.D}))
        t.s.check(t.name("the ended record is released"), seen["release"].get("ok", True) is not False)
        t.done(q)
        t.completed(t.P)
        why, wq = watches_the_ended(t)
        t.done(wq)
        t.completed(t.W)
        t.witness(WAITS + "wait_on_an_ended_record_never_reads_the_current_holder[released]", why)

    def taken_over_record(t):
        q = t.p_read()
        _, q, seen = t.b.ask(q, call("take", "start_subtask", {
            "goal": "接着那个会话", "session": "native-" + t.tag.replace(" ", "-"),
            "executor": {"agent": "claude", "device": t.b.mine}}))
        taken = seen["take"].get("child_id")
        prompt = t.c.take(t.name("the next record of the session is written out"))
        t.c.sent(prompt)
        t.waits(q, t.P, "p-2", [{"seconds": 3600}])
        why, wq = watches_the_ended(t)
        t.waits(wq, t.W, "w-2", [{"seconds": 3600}])
        mail = "SELECT count(*) FROM work_mail WHERE work=?"
        before = t.o.rows(mail, t.W)
        t.b.notify(taken, "taken-end", {"kind": "completed", "control": key(prompt), "text": "T 的结果"})
        later = t.equal("the session's present holder ends without a word to that Work",
                        (t.status(taken), t.o.rows(mail, t.W)), ("completed", before))
        t.witness(WAITS + "wait_on_an_ended_record_never_reads_the_current_holder[taken_over]", why, later,
                  t.quiet("nothing more is delivered"))

    def watches_the_ended(t):
        q, _ = t.asks()
        reply(q, calls=[call("w-1", "wait", {"for": [{"run": t.D}]})])
        (_, wq), = t.woken("a wait on the ended record is delivered at once", t.W)
        body, = t.o.rows("SELECT body FROM work_mail WHERE work=? AND kind='wait_signal'", t.W)[0]
        return t.equal("the record ended on its own terms, and its text is no part of the signal",
                       (t.signal(t.W), FIRST in body), (("woke", [t.hit()]), False)), wq

    def deferred_parent(t, run_first):
        """P finished while the first round ran and is asked over its result; W resumes the record meanwhile."""
        reply(t.delegate(), calls=[finish("done")])
        t.until("the parent's finish waits for its delegation",
                lambda: t.o.rows("SELECT 1 FROM work_deferred_completions WHERE work=?", t.P))
        t.ends("first", t.first, FIRST)
        (_, pq), = t.woken("the first round's result wakes the deferred parent", t.P)
        before = t.o.rows("SELECT id FROM work_mail WHERE work=? ORDER BY id", t.P)
        t.waits(t.resume(), t.W, "w-1", [{"run": t.D}])
        moved = t.moved()

        def parent_settles():
            t.done(pq)
            t.completed(t.P)

        def run_ends():
            t.ends("second", t.second, SECOND)
            return t.woken("the resumed run's end wakes its resumer", t.W)[0][1]

        if run_first:
            wq = run_ends()
            parent_settles()
        else:
            parent_settles()
            held = t.equal("the parent completes while the run it did not start goes on",
                           (t.status(t.P), t.status(t.D)), ("completed", "active"))
            wq = run_ends()
        nothing = t.equal("the original parent got nothing from a run it did not start",
                          (t.o.rows("SELECT id FROM work_mail WHERE work=? ORDER BY id", t.P), t.status(t.P)), (before, "completed"))
        got = t.equal("the resumer owns the ended record, got its result once and was woken by its wait",
                      (t.owner(), t.status(t.D), t.received(t.W), t.signals(t.W), t.signal(t.W), t.status(t.W)),
                      (t.W, "completed", [SECOND], 1, ("woke", [t.hit()]), "active"))
        let_go = t.equal("no run of the record is left open",
                         t.o.rows("SELECT state FROM work_delegations WHERE work=?", t.D), [("completed",)])
        t.done(wq)
        t.completed(t.W)
        order = "run_first" if run_first else "parent_first"
        t.witness(PARENTS + f"resumed_delegation_reports_to_its_resumer_and_never_holds_the_parent[{order}]",
                  moved, nothing, got, let_go, *([] if run_first else [held]))

    def the_run_ends_first(t):
        deferred_parent(t, True)

    def the_parent_ends_first(t):
        deferred_parent(t, False)

    def next_generation(t):
        """Last of its bench: /ai new moves the conversation on."""
        t.done(t.p_read())
        t.completed(t.P)
        reset = t.o.human("/ai new")
        t.until("the conversation moves to its next generation",
                lambda: t.o.rows("SELECT 1 FROM main_controls WHERE event=?", reset))
        q, seen = t.asks(call("resume", "manage_task", {"action": "resume", "id": t.D, "text": "继续"}))
        t.c.sent(t.c.take(t.name("the resumed round's prompt is written out")))
        accepted = t.equal("the resume is accepted and the record keeps its parent",
                           (seen["resume"].get("ok", True), t.owner()), (True, t.P))
        _, q, seen = t.b.ask(q, call("w-1", "wait", {"for": [{"run": t.D}]}))
        refused = t.equal("a Work that did not take the record over cannot wait on it",
                          (seen["w-1"].get("ok"), seen["w-1"].get("error"),
                           t.o.rows("SELECT count(*) FROM work_waits WHERE work=?", t.W)),
                          (False, "waiting_requires_owned_execution", [(0,)]))
        t.done(q)
        t.witness(PARENTS + "next_generation_resume_keeps_the_previous_generation_parent", accepted, refused)

    return [("owners-woken", staged("owners-a", read_parent, busy_parent, reconnected, question_of_the_round)),
            ("owners-conditions", staged("owners-b", earlier_parent_completes, explicit_all, explicit_deadline, only_waits)),
            ("owners-ended", staged("owners-c", resumer_cancelled, running_round, released_record, taken_over_record)),
            ("owners-deferred", staged("owners-d", the_run_ends_first, the_parent_ends_first, next_generation))]
