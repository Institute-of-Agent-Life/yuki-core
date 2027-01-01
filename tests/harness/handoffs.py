"""CORE-064: a person's message handed to another of their tasks with manage_task(resume, event_id), and a bare resume.
Each scene's calls are those of the upstream test it witnesses in test_work_explicit_handoff_e2e.py; the case passes its
Bench and helpers in."""

import json

from tests.harness.compact import call, reply

NODE = "tests/integration/test_work_explicit_handoff_e2e.py::test_"
AMENDMENT = "继续 A，改用 Documents-RED 目录。"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
WHERE = {"private": None, "group": GROUP}
# In a group the Host registers a task, and a busy task hears its person, only when the Bot is spoken to.
CALLS = {"private": "", "group": "Yuki，"}


def scenes(Bench, results, texts, armed):
    class Desk:
        """Tasks parked by earlier requests, and the request that hands something to them."""

        def __init__(self, ctx, s, b):
            self.ctx, self.s, self.b, self.o, self.model = ctx, s, b, b.o, b.model
            self.other = None

        def equal(self, tag, what, actual, expected):
            self.s.equal(f"{tag}: {what}", actual, expected)
            return f"{tag}: {what}"

        def wire(self, tag, what):
            return self.s.wire(f"{tag}: {what}", self.o, self.model)

        def status(self, work):
            return self.o.rows("SELECT status FROM work_nodes WHERE id=?", work)[0][0]

        def waits(self, work):
            return bool(self.o.rows(armed, work))

        def goal(self, work):
            return self.o.rows("SELECT goal FROM work_nodes WHERE id=?", work)[0][0]

        def ends(self, tag, work, status="completed"):
            self.s.until(f"{tag}: the task is {status}", self.o, lambda: self.status(work) == status)

        def mail(self, work):
            return self.o.rows("SELECT m.id,m.body,w.source_event FROM work_mail m LEFT JOIN work_wait_mail w ON w.mail=m.id "
                               "WHERE m.work=? ORDER BY m.id", work)

        def requests(self, work):
            return self.o.rows("SELECT count(*) FROM model_requests q JOIN work_runs r ON q.activation='main:'||r.execution "
                               "WHERE r.work=?", work)[0][0]

        def says(self, text, group=None, *, other=False, joins=False):
            """The person's message, or another group member's. Unless it `joins` a turn, every turn before it is over."""
            if not joins:
                self.s.until("the turns before the next message are over", self.o, lambda: not self.o.rows(
                    "SELECT 1 FROM executions WHERE state IN('pending','running') AND NOT cancelled"))
            if not other:
                return self.o.human(text, group)
            if self.other is None:
                person = "00000000-0000-4000-8000-000000000033"
                self.o.op("person", "create", person)
                self.other = self.o.op("account", "open", "qq", "compact", "201", 1, "--person", person, "--start", 1)
            mine, self.o.user = self.o.user, self.other
            try:
                return self.o.human(text, group, nickname="Bob")
            finally:
                self.o.user = mine

        def park(self, tag, goal, state, group=None, *, seconds=3600, other=False):
            """A task the model starts and leaves in `state`: its ID and the event that asked for it."""
            goal = f"{goal} {tag}"
            event = self.says("Prepare " + goal, group, other=other)
            _, q = self.wire(tag, "the model is asked for " + goal)
            _, q, seen = self.b.ask(q, call("open", "manage_task", {"action": "start", "goal": goal}))
            work = seen["open"]["work_id"]
            if state == "timer":
                reply(q, calls=[call("timer", "wait", {"for": [{"seconds": seconds}]})])
            else:
                reply(q, calls=[call("close", "manage_task", {"action": state, "text": "fixture"})])
            if state == "timer":
                self.s.until(f"{tag}: {goal} waits", self.o, lambda: self.waits(work))
            else:
                self.ends(tag, work, {"fail": "failed", "finish": "completed", "cancel": "cancelled"}[state])
            return work, event

        def split(self, tag, ids, others):
            """The request that carries the results of `ids`, and the `others` requests beside it, in any order."""
            asked = [self.wire(tag, "the model is asked again, and the woken tasks") for _ in range(others + 1)]
            mine = [(body, q) for body, q in asked if results(body, ids)]
            rest = [(body, q) for body, q in asked if not results(body, ids)]
            self.s.check(f"{tag}: one request carries the results", len(mine) == 1)
            return mine[0][0], mine[0][1], results(mine[0][0], ids), rest

        def witness(self, node, *whats):
            self.ctx.witness(NODE + node, *(f"{self.s.name} behaviour: {what}" for what in whats))

    def hands(id, target, event, text=None):
        return call(id, "manage_task", {"action": "resume", "id": target, "event_id": event,
                                        **({} if text is None else {"text": text})})

    def wakes(id, target):
        return call(id, "manage_task", {"action": "resume", "id": target})

    def staged(path, *parts):
        def scenario(ctx, s):
            with Bench(ctx, s, path, binding=True) as b, b.running():
                s.behaviour()
                desk = Desk(ctx, s, b)
                for part in parts:
                    part(desk)
            return {"scenes": len(parts)}
        return scenario

    def whole(path, state, where):
        def scene(t):
            tag, group = f"whole {path} {state} {where}", WHERE[where]
            target, _ = t.park(tag, "A", state, group)
            before, words = t.requests(target), CALLS[where] + AMENDMENT
            event = t.says(words, group)
            t.o.seq -= 1
            same = t.equal(tag, "the same message delivered twice is one input", t.says(words, group, joins=True), event)
            _, q = t.wire(tag, "the model is asked for the instruction")
            look = (call("look", "get_tasks", {"id": target}) if path.startswith("get") else call("look", "read_chat", {"limit": 1}))
            seen = {}
            if path.endswith("next"):
                _, q, seen = t.b.ask(q, look)
            reply(q, calls=[look, hands("transfer", target, event)] if path.endswith("same") else [hands("transfer", target, event)])
            _, q, now, ((body, tq),) = t.split(tag, {"look", "transfer"}, 1)
            seen, said = {**seen, **now}, now["transfer"]
            given = t.equal(tag, "the receipt names the one input, which is the whole message",
                            (said.get("status"), said.get("event_id"), t.mail(target)),
                            ("queued", event, [(said.get("input_id"), words, event)]))
            shown = t.equal(tag, "the task's request shows the instruction, and nothing holds the task any more",
                            ("Documents-RED" in texts(body), t.waits(target)), (True, False))
            hosts = t.o.rows("SELECT a.work<>?,a.admission FROM work_accept_sources a WHERE a.event=?", target, event)
            owner = t.equal(tag, "only what the turn read for itself is a task of its own", hosts,
                            [(1, "host")] if path.startswith("read") else [])
            found = [t.equal(tag, "the lookup shows the named task", seen["look"].get("work_id", seen["look"].get("id")), target)] if path.startswith("get") else []
            reply(q, "好的")
            reply(tq, "done")
            t.ends(tag, target)
            once = t.equal(tag, "the task took it up in one request of its own", t.requests(target) - before, 1)
            t.witness(f"whole_instruction[{path}-{state}-{where}]", same, given, shown, owner, *found, once)
        return scene

    def wake_only(query, state, where):
        def scene(t):
            tag, group = f"wake {state} {query} {where}", WHERE[where]
            target, _ = t.park(tag, "A", state, group)
            event = t.says(CALLS[where] + "只唤醒 A。另一个任务用 BLUE 目录。", group)
            _, q = t.wire(tag, "the model is asked for the wake")
            if query == "current":
                _, q, _ = t.b.ask(q, call("read", "read_chat", {"limit": 1}))
            reply(q, calls=[wakes("wake", target), wakes("wake-again", target)])
            _, q, said, ((_, tq),) = t.split(tag, {"wake", "wake-again"}, 1)
            woke = t.equal(tag, "the wake says that nothing was handed over",
                           {k: said["wake"].get(k) for k in ("id", "status", "input_delivered")},
                           {"id": target, "status": "queued", "input_delivered": False})
            again = t.equal(tag, "waking it again says the same", said["wake-again"], said["wake"])
            none = t.equal(tag, "the task got no input of that message", (t.mail(target), t.waits(target)), ([], False))
            reply(q, "好的")
            reply(tq, "done")
            t.ends(tag, target)
            t.s.check(f"{tag}: the message stays with the turn it was sent to", t.o.rows(
                "SELECT 1 FROM main_inputs WHERE event=?", event) == [(1,)])
            t.witness(f"wake_only[{state}-{query}-{where}]", woke, again, none)
        return scene

    def amended(case):
        """The task that was given the message, or its part of it, writes it into its own goal."""
        def scene(t):
            tag, where = "amended " + case, "group" if case == "group" else "private"
            group = WHERE[where]
            goals = {t.park(tag, "A", "timer", group)[0]: "论文重点检查统计设计"}
            if case == "split":
                goals[t.park(tag, "B", "timer", group)[0]] = "代码只读审查"
            event = t.says(CALLS[where] + "，".join(goals.values()), group)
            _, q = t.wire(tag, "the model is asked for the supplement")
            ids = {f"to-{n}": work for n, work in enumerate(goals)}
            reply(q, calls=[hands(id, work, event, goals[work] if case == "split" else None) for id, work in ids.items()])
            _, q, said, rest = t.split(tag, set(ids), len(ids))
            told, open_ = {}, []
            for body, tq in rest:
                mine, = [work for id, work in ids.items() if f"[Work input_id={said[id].get('input_id')} event_id={event} "
                         "已归入当前任务]" in texts(body)] or [None]
                told[mine] = mine is not None and goals[mine] in texts(body)
                open_.append((mine, tq))
            noted = t.equal(tag, "each task reads its own message, noted as now belonging to it", told, dict.fromkeys(goals, True))
            for n, (work, tq) in enumerate(open_):
                reply(tq, calls=[call(f"amend-{n}", "manage_task", {"action": "update", "event_id": event, "goal": goals[work]})])
            changed = {}
            for _ in open_:
                body, tq = t.wire(tag, "the task is asked after its update")
                got = results(body, {f"amend-{n}" for n in range(len(open_))})
                changed.update((said.get("work_id", said.get("id")), said.get("ok", True)) for said in got.values())
                reply(tq, "done")
            for work in goals:
                t.ends(tag, work)
            reply(q, "好的")
            words = goals if case == "split" else dict.fromkeys(goals, CALLS[where] + "，".join(goals.values()))
            kept = t.equal(tag, "each task has its goal, and that one input",
                           (changed, {work: t.goal(work) for work in goals}, {work: [m[1:] for m in t.mail(work)] for work in goals}),
                           (dict.fromkeys(goals, True), goals, {work: [(words[work], event)] for work in goals}))
            t.witness(f"update_after_handoff_keeps_existing_assignment[{case}]", noted, kept)
        return scene

    def partial(query):
        def scene(t):
            tag = "part and wake " + query
            (a, _), (b, _) = t.park(tag, "A", "timer"), t.park(tag, "B", "timer")
            event = t.says("删 A 的附录，顺便唤醒 B。")
            _, q = t.wire(tag, "the model is asked")
            if query == "current":
                _, q, _ = t.b.ask(q, call("read", "read_chat", {"limit": 1}))
            reply(q, calls=[hands("transfer", a, event, "删 A 的附录"), wakes("wake", b)])
            _, q, said, rest = t.split(tag, {"transfer", "wake"}, 2)
            given = t.equal(tag, "A has its part, and B only goes on",
                            (t.mail(a), t.mail(b), said["transfer"].get("event_id"),
                             {k: said["wake"].get(k) for k in ("id", "status", "input_delivered")}),
                            ([(said["transfer"].get("input_id"), "删 A 的附录", event)], [], event,
                             {"id": b, "status": "queued", "input_delivered": False}))
            goes = t.equal(tag, "neither waits any more", (t.waits(a), t.waits(b)), (False, False))
            for held in (q, *(q for _, q in rest)):
                reply(held, "好的")
            t.ends(tag, a)
            t.ends(tag, b)
            t.witness(f"partial_a_and_wake_b[{query}]", given, goes)
        return scene

    def busy(t, tag, group=None):
        """A task at a turn: its ID and its open request."""
        t.says("Prepare C " + tag, group)
        _, q = t.wire(tag, "the model is asked for the busy task")
        _, q, seen = t.b.ask(q, call("open", "manage_task", {"action": "start", "goal": "C " + tag}))
        return seen["open"]["work_id"], q

    def interjects(t, tag, q, text, group=None):
        """A message that joins the busy task's turn: its event and the request that shows it."""
        event = t.says(text, group, joins=True)
        t.s.until(f"{tag}: the message joins the turn", t.o, lambda: t.o.rows("SELECT 1 FROM main_inputs WHERE event=?", event))
        body, q, _ = t.b.ask(q, call("inspect", "get_tasks", {}))
        t.s.check(f"{tag}: the turn's next request shows the message", text in texts(body))
        return event, q

    def fragments(case):
        def scene(t):
            tag, message = "two parts " + case, "删 A 附录，给 B 添标题"
            (a, _), (b, _) = t.park(tag, "A", "timer"), t.park(tag, "B", "timer")
            if case == "interjection":
                _, q = busy(t, tag)
                event, q = interjects(t, tag, q, message)
            else:
                event = t.says(message)
                _, q = t.wire(tag, "the model is asked")
            reply(q, calls=[hands("first", a, event, "删 A 附录"), hands("second", b, event, "给 B 添标题")])
            _, q, said, rest = t.split(tag, {"first", "second"}, 2)
            given = t.equal(tag, "each task has its own part of the one message", (t.mail(a), t.mail(b)),
                            ([(said["first"].get("input_id"), "删 A 附录", event)],
                             [(said["second"].get("input_id"), "给 B 添标题", event)]))
            for held in (q, *(q for _, q in rest)):
                reply(held, "好的")
            t.ends(tag, a)
            t.ends(tag, b)
            t.witness(f"distinct_private_fragments_share_source[{case}]", given)
        return scene

    def interjection(case, where):
        def scene(t):
            tag, group = f"interjection {case} {where}", WHERE[where]
            target, _ = t.park(tag, "A", "timer", group)
            host, q = busy(t, tag, group)
            text = CALLS[where] + ("今天开会吗？" if case == "aside" else AMENDMENT)
            event, q = interjects(t, tag, q, text, group)
            if case == "aside":
                reply(q, "好的")
                t.ends(tag, host)
                kept = t.equal(tag, "a message that is not handed over stays with the busy task",
                               (t.mail(target), t.waits(target), t.goal(host)), ([], True, "C " + tag))
                t.witness(f"interjection_while_busy[{case}-{where}]", kept)
                return
            reply(q, calls=[hands("transfer", target, event), hands("repeat", target, event)])
            _, q, said, ((body, tq),) = t.split(tag, {"transfer", "repeat"}, 1)
            given = t.equal(tag, "the message itself goes over once, however often it is handed over",
                            (t.mail(target), said["repeat"].get("input_id"), AMENDMENT in texts(body)),
                            ([(said["transfer"].get("input_id"), text, event)], said["transfer"].get("input_id"), True))
            reply(q, "好的")
            reply(tq, "done")
            t.ends(tag, target)
            t.ends(tag, host)
            kept = t.equal(tag, "the busy task keeps its goal", t.goal(host), "C " + tag)
            t.witness(f"interjection_while_busy[{case}-{where}]", given, kept)
        return scene

    def woken(source, where):
        def scene(t):
            tag, group, part = f"woken {source} {where}", WHERE[where], "给 A 的资料" if source.endswith("_fragment") else None
            a, _ = t.park(tag, "A", "timer", group)
            timer = source.startswith("timer")
            b, event = t.park(tag, "B", "timer", group, seconds=2 if timer else 3600)
            if timer:
                _, q = t.wire(tag, "the timer wakes B")
            else:
                event = t.says("新增要求只给 B", group)
                _, q = t.wire(tag, "the model is asked")
                reply(q, calls=[hands("give", b, event)])
                _, host, _, ((_, q),) = t.split(tag, {"give"}, 1)
                reply(host, "好的")
            _, q, said = t.b.ask(q, hands("reassign", a, event, part))
            kept = t.equal(tag, "a woken task cannot hand on the message it was given",
                           (said["reassign"].get("ok"), t.mail(a), t.waits(a)), (False, [], True))
            reply(q, "好的")
            t.ends(tag, b)
            t.witness(f"wakeup_cannot_reassign_original[{source}-{where}]", kept)
        return scene

    def rejected(case):
        def scene(t):
            tag = "refused " + case
            origin, inbound = (None if case == "group" else GROUP), (None if case == "private" else GROUP)
            target, old = t.park(tag, "A", case if case in ("finish", "cancel") else "timer", origin)
            before = t.status(target), t.waits(target)
            event = t.says(AMENDMENT, inbound, other=case.startswith("member"))
            _, q = t.wire(tag, "the model is asked")
            asks = wakes("transfer", target) if case == "member_wake" else hands(
                "transfer", target, old if case == "old" else event, "只给 A" if case == "fragment" else None)
            _, q, seen = t.b.ask(q, asks)
            said = seen["transfer"]
            kept = t.equal(tag, "nothing is handed over, and the task is as it was",
                           (said.get("ok"), "input_id" in said, t.mail(target), (t.status(target), t.waits(target))),
                           (False, False, [], before))
            reply(q, "好的")
            t.witness(f"rejected_input[{case}]", kept)
        return scene

    def current_only(selection, action):
        def scene(t):
            tag = f"current only {selection} {action}"
            a, _ = t.park(tag, "A", "timer", GROUP)
            b, q = busy(t, tag, GROUP)
            asks = {"action": action, **({"goal": "revision " + tag} if action == "update" else {"result": "final"}),
                    **({} if selection == "implicit" else {"id": a if selection == "other" else b})}
            ends = action == "finish" and selection != "other"
            if ends:
                reply(q, calls=[call("attempt", "manage_task", asks)])
                t.ends(tag, b)
                whats = []
            else:
                _, q, seen = t.b.ask(q, call("attempt", "manage_task", asks))
                reply(q, calls=[call("hold", "wait", {"for": [{"seconds": 600}]})])
                t.s.until(f"{tag}: the current task waits", t.o, lambda: t.waits(b))
                whats = [t.equal(tag, "the attempt on the other task is refused, the one on the current task is taken",
                                 seen["attempt"].get("ok") is False, selection == "other")]
            left = t.equal(tag, "the other task is untouched", (t.goal(a), t.status(a), t.waits(a)), ("A " + tag, "active", True))
            goal = "revision " + tag if action == "update" and selection != "other" else "C " + tag
            own = t.equal(tag, "the current task is what it asked to be", (t.goal(b), t.status(b)),
                          (goal, "completed" if ends else "active"))
            t.witness(f"current_only_control_cannot_write_to_the_wrong_root[{selection}-{action}]", *whats, left, own)
        return scene

    def clarified(case):
        def scene(t):
            tag, other = "clarified " + case, case == "other-member"
            a, _ = t.park(tag, "A", "timer", GROUP)
            b, _ = t.park(tag, "B", "timer", GROUP, other=other)
            mixed = t.says("删 A 的附录，顺便唤醒 B。", GROUP)
            _, q = t.wire(tag, "the model is asked for both")
            reply(q, calls=[wakes("wake", b), call("clarify", "send", {"text": "请单独发一下 A 的修改要求。"})])
            _, q, said, rest = t.split(tag, {"wake", "clarify"}, 0 if other else 1)
            woke = t.equal(tag, "only the speaker's own B goes on, and A waits as before",
                           (said["wake"].get("ok") is False, said["wake"].get("input_delivered"), t.waits(b), t.waits(a), t.mail(a)),
                           (True, None, True, True, []) if other else (False, False, False, True, []))
            for held in (q, *(q for _, q in rest)):
                reply(held, "好的")
            t.s.until(f"{tag}: the mixed request is over", t.o, lambda: t.o.rows(
                "SELECT 1 FROM executions WHERE source=? AND state='completed'", mixed))
            event = t.says("删 A 的附录", GROUP)
            _, q = t.wire(tag, "the model is asked for the clarified part")
            reply(q, calls=[hands("transfer", a, event)])
            _, q, said, ((_, tq),) = t.split(tag, {"transfer"}, 1)
            given = t.equal(tag, "the clarified message goes to A, and nothing to B", (t.mail(a), t.mail(b)),
                            ([(said["transfer"].get("input_id"), "删 A 的附录", event)], []))
            reply(q, "好的")
            reply(tq, "done")
            t.ends(tag, a)
            t.witness(f"group_wake_then_clarify_a[{case}]", woke, given)
        return scene

    def reset(t):
        tag = "after a reset"
        target, _ = t.park(tag, "A", "timer")
        t.says("/ai new")
        t.ends(tag, target, "cancelled")
        event = t.says(AMENDMENT)
        _, q = t.wire(tag, "the model is asked in the new session")
        _, q, seen = t.b.ask(q, hands("transfer", target, event))
        kept = t.equal(tag, "a task of the session before is not taken up",
                       (seen["transfer"].get("ok"), t.mail(target), t.status(target)), (False, [], "cancelled"))
        reply(q, "好的")
        t.witness("reset_excludes_old_target[private]", kept)

    def borrowed(t):
        tag = "borrowed worker"
        parent, q = busy(t, tag, GROUP)
        reply(q, calls=[call("spawn", "start_subtask", {"goal": "original child goal"})])
        _, q, seen, ((_, cq),) = t.split(tag, {"spawn"}, 1)
        child = seen["spawn"]["child_id"]
        reply(cq, calls=[call("which", "message_task", {"text": "which one?", "ask": True})])
        t.ends(tag, child, "need_input")
        _, q, _ = t.b.ask(q, call("peek", "get_tasks", {"id": child}))
        reply(q, calls=[call("hold", "wait", {"for": [{"seconds": 3600}]})])
        t.s.until(f"{tag}: the parent waits", t.o, lambda: t.waits(parent))
        facts = "SELECT status,goal,parent,summary FROM work_nodes WHERE id=?"
        before = [(t.o.rows(facts, work), t.mail(work), t.waits(work)) for work in (child, parent)]
        t.says("把那个子任务改掉", GROUP, other=True)
        _, q = t.wire(tag, "the model is asked by another member")
        _, q, seen = t.b.ask(q, call("borrow", "manage_task", {"action": "resume", "id": child, "text": "replace original goal"}))
        kept = t.equal(tag, "another member cannot take up the worker, and nothing changed",
                       (seen["borrow"].get("ok"), [(t.o.rows(facts, work), t.mail(work), t.waits(work)) for work in (child, parent)]),
                       (False, before))
        reply(q, "好的")
        t.says("继续那个子任务", GROUP)
        _, q = t.wire(tag, "the model is asked by its own person")
        reply(q, calls=[call("resume", "manage_task", {"action": "resume", "id": child})])
        _, q, seen, ((_, cq),) = t.split(tag, {"resume"}, 1)
        goes = t.equal(tag, "its own person's turn takes it up under its goal, with the parent as it was",
                       (seen["resume"].get("status"), t.goal(child), (t.o.rows(facts, parent), t.mail(parent), t.waits(parent))),
                       ("queued", "original child goal", before[1]))
        reply(q, "好的")
        reply(cq, "done")
        t.ends(tag, child)
        t.ctx.witness("tests/unit/test_subagent_result_checkpoint.py::test_neutral_resume_cannot_borrow_another_persons_child",
                      f"{t.s.name} behaviour: {kept}", f"{t.s.name} behaviour: {goes}")

    def recording(t):
        """work_replies.py:801-824: a message handed over whole keeps its attachment and what was said in it."""
        tag = "a recording"
        target, _ = t.park(tag, "A", "timer")
        t.says("先说一句")
        _, q = t.wire(tag, "the model is asked before the recording")
        reply(q, "好的")
        t.s.until(f"{tag}: that turn is over", t.o, lambda: not t.o.rows(
            "SELECT 1 FROM executions WHERE state IN('pending','running') AND NOT cancelled"))
        t.o.seq += 1
        event = t.o.op("ingress", "record", json.dumps({
            "source": "voice-1", "account": t.o.user["account"], "bot_stage": t.o.bot["assignment"], "reply_bot": "100",
            "occurred": 100 * t.o.seq, "observed": 100 * t.o.seq, "kind": "message",
            "segments": [{"type": "media", "kind": "record", "reference": "r0"}, {"type": "text", "text": "听一下"}]}), "--accept")["event"]
        _, q = t.wire(tag, "the model is asked for the recording")
        execution, = t.o.rows("SELECT execution FROM main_inputs WHERE event=?", event)[0]
        t.o.op("history", "transcribe", execution, t.o.actor, event,
               json.dumps([{"source": "current", "segment_index": 0, "text": AMENDMENT}]))
        reply(q, calls=[hands("transfer", target, event)])
        _, q, said, ((body, tq),) = t.split(tag, {"transfer"}, 1)
        t.equal(tag, "the task reads what was said in the recording, once, with the attachment",
                (said["transfer"].get("event_id"), texts(body).count(AMENDMENT), "附件:" in texts(body)), (event, 1, True))
        reply(q, "好的")
        reply(tq, "done")
        t.ends(tag, target)

    def cold(moment):
        """The process dies between two calls of one batch; a plugin's open call holds it there."""
        def scenario(ctx, s):
            with Bench(ctx, s, "cold-" + moment, tools=("probe",), binding=True) as b:
                desk, tag = Desk(ctx, s, b), "killed " + moment

                def reads():
                    return b.o.rows("SELECT operation_id,namespace,state FROM operations WHERE target='read_chat' AND parent IS NULL")

                with b.killed():
                    target, _ = desk.park(tag, "A", "timer")
                    event = desk.says(AMENDMENT)
                    _, q = desk.wire(tag, "the model is asked for the amendment")
                    order = [call("hold", "probe", {}), hands("transfer", target, event)]
                    reply(q, calls=[call("read", "read_chat", {"limit": 1}), *(order if moment == "before" else order[::-1])])
                    b.connector.take("the plugin's call holds the batch", name="probe")
                    held, stored = reads(), desk.mail(target)
                s.behaviour()
                lost = desk.equal(tag, "the message was handed over only if that call had run",
                                  (len(held), held[0][2], len(stored)), (1, "confirmed", int(moment == "after")))
                with b.running():
                    _, q, said, ((body, tq),) = desk.split(tag, {"read", "transfer"}, 1)
                    once = desk.equal(tag, "after the restart it is handed over once, and the finished read is not made again",
                                      (reads(), [m[1:] for m in desk.mail(target)], said["transfer"].get("event_id"), AMENDMENT in texts(body)),
                                      (held, [(AMENDMENT, event)], event, True))
                    reply(q, "好的")
                    reply(tq, "done")
                    desk.ends(tag, target)
                    owners = desk.equal(tag, "the turn's one task of its own is not the one it handed over to",
                                        b.o.rows("SELECT count(*),sum(work=?) FROM work_accept_sources WHERE event=?", target, event), [(1, 0)])
                    desk.witness(f"cold_replay[{moment}]", lost, once, owners)
            return {"target": target}
        return scenario

    # A wait on a delivered question needs a chat connection of its own, which this bench has none of.
    STATES = ("fail", "timer")
    direct = [whole(path, state, where) for where in WHERE for state in STATES
              for path in ("direct", "get_same", "get_next")]
    read = [whole(path, state, where) for where in WHERE for state in STATES for path in ("read_same", "read_next")]
    wake = [wake_only(query, state, where) for state in STATES for query in ("neutral", "current") for where in WHERE]
    return [("handoff-whole", staged("hand-a", *direct)),
            ("handoff-read", staged("hand-b", *read, *wake)),
            ("handoff-parts", staged("hand-c", partial("neutral"), partial("current"), fragments("direct"), fragments("interjection"),
                                     *(interjection(case, where) for case in ("aside", "explicit") for where in WHERE),
                                     *map(amended, ("private", "group", "split")), reset)),
            ("handoff-refused", staged("hand-d", *(rejected(case) for case in (
                "member", "member_wake", "private", "group", "fragment", "old", "finish", "cancel")),
                *(woken(source, where) for source in ("timer", "assigned", "timer_fragment", "assigned_fragment") for where in WHERE))),
            ("handoff-current", staged("hand-e", borrowed, clarified("same-member"), clarified("other-member"), *(
                current_only(selection, action) for selection in ("other", "current", "implicit") for action in ("update", "finish")))),
            ("handoff-recording", staged("hand-f", recording)),
            ("handoff-killed-before", cold("before")), ("handoff-killed-after", cold("after"))]
