"""CORE-064: what a group says while one of its turns runs. Each scene is that of the upstream test it witnesses in
test_ordinary_input_handoff.py: A opens the turn, B and C are said while its first request is open."""

import itertools
import json
import os
import sys
import time

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

NODE = "tests/unit/test_ordinary_input_handoff.py::test_"
JOINS = NODE + "observed_ordinary_input_joins_original_activation_without_work"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
WINDOW = "CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS"
A, B, C, ANSWER = "A：先看看大家说到哪了", "B：我补一句背景", "C：顺便把时间也写上", "都记下了"


def scenes(results, texts):
    class Group:
        """One store, its group, and two of its members."""

        def __init__(self, ctx, s, o, model):
            self.ctx, self.s, self.o, self.model, self.tag, self.count = ctx, s, o, model, "", 0
            self.person = "00000000-0000-4000-8000-000000000033"
            o.op("person", "create", self.person)
            self.bob = o.op("account", "open", "qq", "compact", "201", 1, "--person", self.person, "--start", 1)

        def begin(self, tag):
            self.tag = tag
            self.quiet("every earlier turn is over")

        def quiet(self, what):
            self.until(what, lambda: not self.o.rows(
                "SELECT 1 FROM executions WHERE state IN('pending','running') AND NOT cancelled"))

        def until(self, what, fn):
            return self.s.until(f"{self.tag}: {what}", self.o, fn)

        def equal(self, what, actual, expected):
            self.s.equal(f"{self.tag}: {what}", actual, expected)
            return f"{self.s.name} behaviour: {self.tag}: {what}"

        def wire(self, what):
            return self.s.wire(f"{self.tag}: {what}", self.o, self.model)

        def says(self, text, *extra, other=False, native=None, accept=True):
            self.o.seq += 1
            seq, user = self.o.seq, self.bob if other else self.o.user
            frame = {"source": "G-%d" % seq, "native_id": native, "account": user["account"], "space": GROUP,
                     "bot_stage": self.o.bot["assignment"], "reply_bot": "100", "occurred": 100 * seq, "observed": 100 * seq,
                     "kind": "message", "sender": {"nickname": "Bob" if other else "Alice"},
                     "segments": [*extra, {"type": "text", "text": text}]}
            # What nobody said to Yuki is stored and starts nothing: an ingress that does not accept it.
            return self.o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *(["--accept"] if accept else []))["event"]

        def turn(self, event):
            """The execution that has the message as its input."""
            return (self.o.rows("SELECT execution FROM main_inputs WHERE event=?", event) or [(None,)])[0][0]

        def waits(self, event):
            self.until("the message waits for a turn of its own", lambda: self.turn(event))
            return event

        def opens(self, text=A):
            """The turn of a message nobody addressed to the Bot, at its first request."""
            event = self.waits(self.says(text))
            body, q = self.wire("the model is asked for the first message")
            return event, body, q

        def meanwhile(self, q, *extra, other=False, text=C):
            """B and C are said, and the open request is answered with a read: C and the turn's next request."""
            b = self.waits(self.says(B))
            c = self.waits(self.says(text, *extra, other=other))
            body, q = self.read(q)
            return b, c, body, q

        def read(self, q):
            self.count += 1
            reply(q, calls=[call("read-%d" % self.count, "read_chat", {"limit": 1})])
            return self.wire("the model is asked again")

        def requests(self, event):
            return self.o.rows("SELECT count(*) FROM model_requests WHERE activation='main:'||?", self.turn(event))[0][0]

        def sends(self):
            return self.o.rows("SELECT namespace FROM operations WHERE target='send' AND state='confirmed' ORDER BY rowid")

        def works(self):
            return self.o.rows("SELECT count(*) FROM work_nodes")[0][0]

        def claimed(self, event):
            return self.o.rows("SELECT count(*) FROM executions WHERE source=?", event)[0][0]

        def state(self, event):
            return self.o.rows("SELECT state FROM executions WHERE source=?", event)

        def took(self, a, c):
            return self.equal("the message is an input of the running turn and has none of its own",
                              (self.turn(c) == self.turn(a), self.claimed(c)), (True, 0))

    def shown(body, event, text):
        """Whether a user line of the request is this message."""
        return any(m["role"] == "user" and text in str(m["content"]) and f"#{event}" in str(m["content"])
                   for m in body["messages"])

    def lines(body, *marks):
        """The role and mark of each of these texts, in the order the request has them."""
        found = [(m["role"], str(m["content"]).find(mark), n, mark) for n, m in enumerate(body["messages"]) for mark in marks
                 if mark in str(m.get("content")) and "<runtime_context>" not in str(m["content"])]
        return [(role, mark) for role, _, _, mark in sorted(found, key=lambda one: (one[2], one[1]))]

    def overheard(g):
        """What nobody said to Yuki, while a turn runs: main_agent_turns.py:282-345 reads the whole scope."""
        g.begin("not said to Yuki")
        works = g.works()
        a, _, q = g.opens()
        quiet = g.says("旁边人的闲聊", other=True, accept=False)
        body, q = g.read(q)
        g.equal("the next request shows it once, and it is nobody's request",
                (lines(body, "旁边人的闲聊"), shown(body, quiet, "旁边人的闲聊"), g.turn(quiet), g.claimed(quiet),
                 g.o.rows("SELECT 1 FROM main_dependencies WHERE event=?", quiet)),
                ([("user", "旁边人的闲聊")], True, None, 0, []))
        typed = g.says("/ai help")
        body, q = g.read(q)
        g.equal("a later request of the turn does not show it again", lines(body, "旁边人的闲聊"), [("user", "旁边人的闲聊")])
        # services/processor.py:789: a command is appended to the conversation before it runs, like any message.
        g.equal("a command typed meanwhile is in the next request, as the history has it, and is no input of the turn",
                (shown(body, typed, "/ai help"), g.turn(typed), g.o.rows(
                    "SELECT visible FROM history_items WHERE source_event=?", typed)), (True, None, [(1,)]))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        g.equal("three requests answered the turn, without a task", (g.requests(a), g.works() - works), (3, 0))
        g.o.op("privacy", "erase", "group-overheard", g.person, json.dumps([quiet]))
        g.equal("its erasure cleans every request that showed it", (
            g.o.rows("SELECT count(*) FROM model_requests WHERE activation='main:'||? AND request_json!='{}'", g.turn(a)),
            g.o.rows("SELECT message FROM exec_public_tails WHERE first_event=?", quiet)), ([(0,)], [(None,)]))

    def exposed(g):
        """The turn waits behind another while B and C are said, so its first request is made after them."""
        g.begin("said before the first request")
        works, before = g.works(), len(g.sends())
        _, _, hold = g.opens("前面的一轮")
        a, b, c = (g.waits(g.says(text)) for text in (A, B, C))
        reply(hold, "NO_REPLY")
        body, q = g.wire("the model is asked for the first message")
        g.equal("the first request shows what was said since, and asks about its own message",
                        (lines(body, B, C), A in str(body["messages"][-1]["content"]), g.turn(b) == g.turn(a),
                         g.turn(c) == g.turn(a)), ([("user", B), ("user", C)], True, False, False))
        reply(q, "NO_REPLY")
        for event, text in ((b, B), (c, C)):
            body, q = g.wire("the model is asked for a message it has shown")
            g.equal("a message already shown still opens its own turn: " + text[:1], (shown(body, event, text), g.claimed(event)), (True, 1))
            reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        g.equal("each message had one request, and nothing was sent", (
            [g.requests(event) for event in (a, b, c)], g.works() - works, len(g.sends()) - before), ([1, 1, 1], 0, 0))

    def task(g, goal, seconds):
        """A Work of the group that waits so long, and its message."""
        event, _, q = g.opens(goal)
        reply(q, calls=[call("start-" + goal, "manage_task", {"action": "start", "goal": "处理那件事"})])
        _, q = g.wire("the model is asked in its task")
        reply(q, calls=[call("wait-" + goal, "wait", {"for": [{"seconds": seconds}]})])
        return event

    def sends(g, q, text):
        reply(q, calls=[call("say-" + text, "send", {"text": text})])
        return g.wire("the task is asked after " + text)

    def between(compact):
        def scene(g):
            form, marks = "compacted" if compact else "plain", [w + ("-c" if compact else "-p") for w in ("SEND_b0", "USER_mid", "SEND_b1")]
            b0, mid_text, b1 = marks
            g.begin("between a task's lines, " + form)
            if compact:
                g.o.op("person", "set-admin", g.o.actor, "true")
                command = g.says("/ai compact")
                _, q = g.wire("the model is asked for the summary")
                reply(q, "之前的群聊摘要")
                g.until("the history is compacted", lambda: g.state(command) == [("completed",)])
            task(g, "PROJECT_B " + form, 1)
            _, q = g.wire("the woken task is asked")
            _, q = sends(g, q, b0)
            mid = g.waits(g.says("Yuki，" + mid_text, other=True))
            guest, gq = g.wire("the model is asked for the message")
            seen, q = g.read(q)
            shows = g.equal("the task's next request shows the message once, and not the task's own line as said to it",
                            (shown(seen, mid, mid_text), lines(seen, mid_text), ("user", b0) in lines(seen, b0)),
                            (True, [("user", mid_text)], False))
            _, q = sends(g, q, b1)
            reply(q, calls=[call("rest-" + form, "wait", {"for": [{"seconds": 3600}]})])
            reply(gq, "NO_REPLY")
            g.quiet("the message is answered")
            g.waits(g.says("Yuki，USER_chat"))
            later, q = g.wire("the model is asked for a later message")
            order = g.equal("each later request has every line once, in the order they were said, and Yuki's as hers",
                            (lines(guest, b0, b1), lines(later, *marks), "之前的群聊摘要" in texts(later)),
                            ([("assistant", b0)], [("assistant", b0), ("user", mid_text), ("assistant", b1)], compact))
            upto = next(n for n, m in enumerate(guest["messages"]) if b0 in str(m.get("content"))) + 1
            kept = g.equal("the later request begins with the history the message's own turn read",
                           later["messages"][:upto] == guest["messages"][:upto], True)
            reply(q, "NO_REPLY")
            g.ctx.witness("tests/integration/test_queued_trigger_order_e2e.py::"
                          f"test_message_observed_between_work_lines_keeps_event_order[{form}]", shows, order, kept)
        return scene

    def interrupted(g):
        """Another member is answered between two posts of a woken task."""
        g.begin("answered between a task's lines")
        start = task(g, "跟进 B", 1)
        work, = g.o.rows("SELECT id FROM work_nodes WHERE owner_execution=?", g.turn(start))[0]
        _, q = g.wire("the woken task is asked")
        _, q = sends(g, q, "SEND_i0")
        asked = g.waits(g.says("Yuki，在吗", other=True))
        guest, gq = g.wire("the model is asked for the guest's message")
        reply(gq, calls=[call("greet", "send", {"text": "在的呀"})])
        _, gq = g.wire("the model is asked after its answer")
        reply(gq, "NO_REPLY")
        g.until("the guest is answered", lambda: g.state(asked) == [("completed",)])
        _, q = sends(g, q, "SEND_i1")
        reply(q, "done")
        g.until("the task is complete", lambda: g.o.rows("SELECT status FROM work_nodes WHERE id=?", work) == [("completed",)])
        g.waits(g.says("Yuki，看看记录"))
        later, q = g.wire("the model is asked for a later message")
        reply(q, "NO_REPLY")
        marks = ("跟进 B", "SEND_i0", "在吗", "在的呀", "SEND_i1")
        view = g.equal("the guest's turn has the task's first line before the guest's message",
                       lines(guest, *marks), [("user", "跟进 B"), ("assistant", "SEND_i0"), ("user", "在吗")])
        order = g.equal("a later turn has the guest between the task's two lines, each once", lines(later, *marks),
                        [("user", "跟进 B"), ("assistant", "SEND_i0"), ("user", "在吗"), ("assistant", "在的呀"), ("assistant", "SEND_i1")])
        senders = g.o.rows("SELECT x.work_id IS ? FROM operations o JOIN executions x ON x.id=o.namespace "
                           "WHERE o.target='send' AND o.state='confirmed' ORDER BY o.rowid DESC LIMIT 3", work)[::-1]
        once = g.equal("the task sent its two lines and the guest's turn the one between", senders, [(1,), (0,), (1,)])
        g.ctx.witness("tests/integration/test_work_interrupted_send_order_e2e.py::test_interrupted_send_order[wake]", view, order, once)

    def yielded(g):
        """The turn that began a task lets another member's request go first, and the task goes on after it."""
        g.begin("a turn waits behind a task's own turn")
        start, _, q = g.opens("Yuki，跟进 C")
        reply(q, calls=[call("start-y", "manage_task", {"action": "start", "goal": "跟进 C"})])
        _, q = g.wire("the task's own turn is asked again")
        work, = g.o.rows("SELECT id FROM work_nodes WHERE owner_execution=?", g.turn(start))[0]
        _, q = sends(g, q, "SEND_y0")
        asked = g.waits(g.says("Yuki，有空吗", other=True))
        reply(q, calls=[call("peek-y", "read_chat", {"limit": 1})])
        guest, gq = g.wire("the model is asked for the guest's message")
        held = g.equal("the guest's turn is asked before the task, which is queued", (
            shown(guest, asked, "有空吗"), g.o.rows("SELECT status FROM work_nodes WHERE id=?", work)), (True, [("queued",)]))
        reply(gq, calls=[call("greet-y", "send", {"text": "在的呢"})])
        _, gq = g.wire("the model is asked after its answer")
        g.equal("the guest's turn is asked to its end while the task waits", g.state(asked), [("running",)])
        reply(gq, "NO_REPLY")
        body, q = g.wire("the task is asked again")
        g.equal("the task goes on with the result it had, in the same run", (
            any(m.get("tool_call_id") == "peek-y" for m in body["messages"]), g.state(asked), g.o.rows(
                "SELECT count(*) FROM work_runs WHERE work=?", work)), (True, [("completed",)], [(1,)]))
        _, q = sends(g, q, "SEND_y1")
        reply(q, calls=[call("finish-y", "manage_task", {"action": "finish", "result": "done"})])
        g.until("the task is complete", lambda: g.o.rows("SELECT status FROM work_nodes WHERE id=?", work) == [("completed",)])
        g.waits(g.says("Yuki，再看看记录"))
        later, q = g.wire("the model is asked for a later message")
        reply(q, "NO_REPLY")
        marks = ("跟进 C", "SEND_y0", "有空吗", "在的呢", "SEND_y1")
        view = g.equal("the guest's turn has the task's first line before the guest's message", lines(guest, *marks),
                       [("user", "跟进 C"), ("assistant", "SEND_y0"), ("user", "有空吗")])
        order = g.equal("a later turn has the guest between the task's two lines, each once", lines(later, *marks),
                        [("user", "跟进 C"), ("assistant", "SEND_y0"), ("user", "有空吗"), ("assistant", "在的呢"),
                         ("assistant", "SEND_y1")])
        senders = g.o.rows("SELECT x.work_id IS ? FROM operations o JOIN executions x ON x.id=o.namespace "
                           "WHERE o.target='send' AND o.state='confirmed' ORDER BY o.rowid DESC LIMIT 3", work)[::-1]
        once = g.equal("the task sent its two lines and the guest's turn the one between", senders, [(1,), (0,), (1,)])
        g.ctx.witness("tests/integration/test_work_interrupted_send_order_e2e.py::test_interrupted_send_order[start]",
                      held, view, order, once)

    def joined(final, name):
        def scene(g):
            g.begin("joins, final " + name)
            works = g.works()
            a, first, q = g.opens()
            b, c, body, q = g.meanwhile(q)
            before = g.equal("the first request was asked without it", C in texts(first), False)
            seen = g.equal("the next request shows both messages, after all the first one held",
                           (shown(body, b, B), shown(body, c, C), body["messages"][:len(first["messages"])] == first["messages"],
                            body["tools"] == first["tools"]), (True,) * 4)
            took = g.took(a, c)
            reply(q, final)
            g.quiet("nothing more is answered")
            once = g.equal("two requests answered it all, without a task",
                           (g.requests(a), g.model.wires.empty(), g.works() - works), (2, True, 0))
            g.ctx.witness(f"{JOINS}[group_open-{name}-True]", before, seen, took, once)
        return scene

    def answered_once(g):
        g.begin("answered once")
        sends, works = len(g.sends()), g.works()
        a, _, q = g.opens()
        _, c, _, q = g.meanwhile(q)
        took = g.took(a, c)
        reply(q, calls=[call("answer-once", "send", {"text": ANSWER})])
        _, q = g.wire("the model is asked after its answer")
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        once = g.equal("one turn sent one answer in three requests",
                       (g.sends()[sends:], g.requests(a), g.model.wires.empty(), g.works() - works), ([(g.turn(a),)], 3, True, 0))
        g.ctx.witness(NODE + "accepted_input_does_not_reactivate_and_duplicate_real_social_send", took, once)

    def said_again(g):
        g.begin("the same words again")
        sends, works = len(g.sends()), g.works()
        a, _, q = g.opens()
        _, c, _, q = g.meanwhile(q)
        reply(q, calls=[call("answer-first", "send", {"text": ANSWER})])
        _, q = g.wire("the model is asked after its answer")
        d = g.waits(g.says(C))
        reply(q, "NO_REPLY")
        _, q = g.wire("the model is asked for the later message")
        took = g.equal("the first is the running turn's, and the later one opens its own",
                       (g.turn(c) == g.turn(a), g.turn(d) == g.turn(a), g.claimed(d)), (True, False, 1))
        reply(q, calls=[call("answer-second", "send", {"text": ANSWER})])
        _, q = g.wire("the model is asked after its second answer")
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        both = g.equal("each turn sent its own answer, though the words are the same",
                       (g.sends()[sends:], g.requests(a), g.requests(d), g.works() - works),
                       ([(g.turn(a),), (g.turn(d),)], 3, 2, 0))
        g.ctx.witness(NODE + "new_identical_input_after_last_admission_keeps_its_own_send", took, both)

    def authority(superuser):
        def scene(g):
            g.begin("another member, superuser " + str(superuser))
            works = g.works()
            for person, may in ((g.o.actor, superuser), (g.person, not superuser)):
                g.o.op("person", "set-admin", person, str(may).lower())
            a, _, q = g.opens()
            g.waits(g.says(B))
            c = g.waits(g.says(C, other=True))
            said, seen = [], []
            for n in (1, 2):
                id = f"rights-{superuser}-{n}"
                reply(q, calls=[call(id, "yuki", {"command": "memory dream list"})])
                body, q = g.wire("the model is asked again")
                said.append("只限超级管理员" in json.dumps(results(body, {id})[id], ensure_ascii=False))
                seen.append(shown(body, c, C))
            took = g.took(a, c)
            reply(q, "NO_REPLY")
            g.quiet("nothing more is answered")
            rights = g.equal("before and after it, an administrator's command goes by who opened the turn, not by the other",
                             (seen, said), ([True, True], [not superuser] * 2))
            same = g.equal("the turn keeps its person, its message and its execution in three requests, without a task",
                           (g.o.rows("SELECT original_actor,source FROM executions WHERE id=?", g.turn(c)), g.requests(a),
                            g.works() - works), ([(g.o.actor, a)], 3, 0))
            g.ctx.witness(NODE + f"other_members_public_input_keeps_original_execution_authority[{superuser}]",
                          took, rights, same)
        return scene

    def attachments(g):
        g.begin("with attachments")
        works = g.works()
        g.o.op("ingress", "record", json.dumps({
            "source": "G-quoted", "native_id": "quoted-file", "account": g.bob["account"], "space": GROUP,
            "bot_stage": g.o.bot["assignment"], "reply_bot": "100", "occurred": 100, "observed": 100, "kind": "message",
            "segments": [{"type": "media", "kind": "file", "reference": "fake.txt", "label": "quoted.txt"}]}))
        a, _, q = g.opens()
        _, c, body, q = g.meanwhile(q, {"type": "reply", "native_id": "quoted-file"},
                                    {"type": "media", "kind": "image", "reference": "fake.png", "label": "unread.png"})
        took = g.took(a, c)
        seen = g.equal("the joined message shows its picture and the quoted file by name, and no picture is sent",
                       [word in texts(body) for word in (C, "unread.png", "quoted.txt", "image_url")], [True, True, True, False])
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        once = g.equal("two requests answered it, without a task", (g.requests(a), g.works() - works), (2, 0))
        g.ctx.witness(NODE + "steered_attachments_add_private_indices_without_automatic_reads", took, seen, once)

    def ended(cancel):
        def scene(g):
            g.begin("stopped" if cancel else "failed")
            works = g.works()
            if cancel:
                g.o.op("person", "set-admin", g.o.actor, "true")
            a, _, q = g.opens()
            _, c, _, q = g.meanwhile(q)
            took = g.took(a, c)
            if cancel:
                g.says("/ai admin session stop")
                g.until("the turn is stopped", lambda: g.state(a) == [("held",)])
                reply(q, "too late")
            else:
                q.put(({"error": {"message": "synthetic provider failure"}}, 0, 400))
                g.until("the turn is over", lambda: g.state(a) == [("held",)])
            later = g.waits(g.says("之后的另一句"))
            body, q = g.wire("the model is asked for a later message")
            kept = g.equal("the message that joined is not answered again",
                           (g.turn(c) == g.turn(a), g.claimed(c), shown(body, later, "之后的另一句"), g.requests(a),
                            g.works() - works, (g.turn(a),) in g.sends()), (True, 0, True, 2, 0, False))
            reply(q, "NO_REPLY")
            g.ctx.witness(NODE + f"accepted_input_is_not_reactivated_after_failure_or_cancellation[{cancel}]", took, kept)
        return scene

    def beside_task(other):
        def scene(g):
            g.begin("beside a task, other person " + str(other))
            works = g.works()
            a, _, q = g.opens()
            start = f"task-{other}"
            reply(q, calls=[call(start, "manage_task", {"action": "start", "goal": "处理原任务"})])
            _, q = g.wire("the model is asked in its task")
            work, = g.o.rows("SELECT id FROM work_nodes WHERE owner_execution=?", g.turn(a))[0]
            c = g.waits(g.says(C, other=other))
            body, q = g.read(q)
            seen = g.equal("the task's next request shows the message, which keeps a turn of its own",
                           (shown(body, c, C), g.turn(c) == g.turn(a), g.claimed(c)), (True, False, 1))
            reply(q, calls=[call(start + "-end", "manage_task", {"action": "finish", "result": "原任务结束"})])
            body, q = g.wire("the model is asked for the message")
            reply(q, "NO_REPLY")
            g.quiet("nothing more is answered")
            own = g.equal("the message is answered after the one task, which is complete",
                          (shown(body, c, C), g.requests(c), g.works() - works,
                           g.o.rows("SELECT status FROM work_nodes WHERE id=?", work)), (True, 1, 1, [("completed",)]))
            g.ctx.witness(NODE + f"open_group_observation_keeps_ordinary_admission_even_for_same_author[{other}]", seen, own)
        return scene

    def said_later(g):
        """test_ordinary_context_boundary.py: a request carries what was there when it was chosen, the next one the rest."""
        g.begin("said after a request was chosen")
        works = g.works()
        a, first, q = g.opens()
        b = g.waits(g.says(B, other=True))
        second, q = g.read(q)
        c = g.waits(g.says(C))
        g.equal("the later message is not in the request already asked, and still waits",
                (g.turn(b) == g.turn(a), g.turn(c) == g.turn(a), shown(first, b, B)), (True, False, False))
        third, q = g.read(q)
        kept = g.equal("each request adds the message chosen for it, once, and neither is skipped",
                       [[sum(text in str(m["content"]) for m in body["messages"] if m["role"] == "user")
                         for text in (B, C)] for body in (first, second, third)], [[0, 0], [1, 0], [1, 1]])
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        same = g.equal("the first turn took both, keeps its own person and message, and has no task",
                       (g.turn(b) == g.turn(c) == g.turn(a), g.claimed(b) + g.claimed(c), g.o.rows(
                           "SELECT original_actor,source,work_id FROM executions WHERE id=?", g.turn(a)), g.requests(a),
                        g.works() - works), (True, 0, [(g.o.actor, a, None)], 3, 0))
        file = "tests/unit/test_ordinary_context_boundary.py::test_"
        g.ctx.witness(file + "selected_ordinary_input_keeps_original_activation_and_private_material[None]", same)
        g.ctx.witness(file + "later_arrival_is_not_added_to_selected_request_or_skipped_by_watermark[after_selection]",
                      kept, same)

    def between_inputs(g):
        """main_agent_turns.py:349-371: fragments keep the order of arrival when inputs and observations interleave."""
        g.begin("overheard between two inputs")
        a, _, q = g.opens()
        said = [g.waits(g.says("顺序一")), g.says("顺序二", other=True, accept=False), g.waits(g.says("顺序三"))]
        fourth, q = g.read(q)
        g.equal("what was overheard between two messages of the turn stands between them in its request",
                (lines(fourth, "顺序一", "顺序二", "顺序三"), [g.turn(event) == g.turn(a) for event in said]),
                ([("user", "顺序一"), ("user", "顺序二"), ("user", "顺序三")], [True, False, True]))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")

    def addressed(g):
        """Upstream answers what is said to the Bot in a turn of its own: test_direct_stays_immediate, its first half."""
        g.begin("said to the Bot")
        a, _, q = g.opens()
        d = g.waits(g.says("Yuki，明确的新请求"))
        body, q = g.read(q)
        g.equal("the running turn reads it and does not take it",
                (shown(body, d, "明确的新请求"), g.turn(d) == g.turn(a), g.claimed(d)), (True, False, 1))
        reply(q, "NO_REPLY")
        body, q = g.wire("the model is asked for it")
        g.equal("it is answered in its own turn", shown(body, d, "明确的新请求"), True)
        reply(q, "NO_REPLY")

    def asked(g):
        """How many requests the store has made for its turns."""
        return g.o.rows("SELECT count(*) FROM model_requests")[0][0]

    def crowded(g):
        """Much is said by the way while a message waits for the turn before it."""
        g.begin("a message waits behind much talk")
        before = asked(g)
        a, _, q = g.opens()
        c = g.waits(g.says(C, other=True))
        for n in range(257):
            g.says(f"仅观察 {n}", accept=False)
        g.equal("it waits, and nobody has asked the model for it", (g.state(c), g.requests(c)), ([("pending",)], 0))
        reply(q, "NO_REPLY")
        body, q = g.wire("the model is asked for the message")
        kept = g.equal("257 lines nobody said to Yuki do not lose it: it is what its own turn is asked",
                       (C in str(body["messages"][-1]["content"]), g.turn(c) == g.turn(a), g.requests(c)), (True, False, 1))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        two = g.equal("two requests were made in all", asked(g) - before, 2)
        g.ctx.witness(NODE + "pending_input_survives_envelope_eviction_and_context_observations", kept, two)

    def invited(g):
        """The participation plugin finds a message meant for Yuki while a turn runs that waits for more."""
        g.begin("invited while a turn runs")
        works, before = g.works(), asked(g)
        a, first, q = g.opens()
        c = g.waits(g.says(C, other=True))
        d = g.says("D：明确的新请求", accept=False)
        g.equal("nobody has taken it yet", g.turn(d), None)
        g.invites(d)
        g.waits(d)
        g.equal("the open request goes on as it was", (g.turn(c) == g.turn(a), g.turn(d) == g.turn(a), asked(g) - before),
                (False, False, 1))
        body, q = g.read(q)
        joined = g.equal("the running turn's next request has the invited message as its own",
                         (shown(body, d, "D：明确的新请求"), g.turn(d) == g.turn(a), g.claimed(d),
                          body["messages"][:len(first["messages"])] == first["messages"]), (True, True, 0, True))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        two = g.equal("two requests were made, for no task", (asked(g) - before, g.works() - works), (2, 0))
        g.ctx.witness(NODE + "direct_stays_immediate_and_invitation_joins_the_existing_worker[semantic_invitation]", joined, two)

        g.begin("invited while a turn ends")
        before = asked(g)
        a, _, q = g.opens("Yuki，先看看这个")
        c = g.says(C, other=True, accept=False)
        g.equal("said by the way, it opens nothing", g.turn(c), None)
        g.invites(c)
        g.waits(c)
        g.invites(c)
        waits = g.equal("invited twice, it waits once behind the turn", (g.claimed(c), g.requests(c), g.turn(c) == g.turn(a)),
                        (1, 0, False))
        reply(q, "NO_REPLY")
        body, q = g.wire("the model is asked for the invited message")
        own = g.equal("it is asked in a turn of its own once the first is over", (
            C in str(body["messages"][-1]["content"]), g.state(a), g.requests(c)), (True, [("completed",)], 1))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        two = g.equal("two requests were made", asked(g) - before, 2)
        g.ctx.witness(NODE + "background_invitation_waits_for_original_turn_without_losing_its_input", waits, own, two)

    def calmed(g):
        """The quiet window as it is unset, three seconds: talk said close together has one answer."""
        g.begin("said before the first request, in a quiet window")
        works = g.works()
        g.waits(g.says("Yuki，前面的一轮", other=True))
        _, hold = g.wire("the model is asked for what came before")
        before, a = asked(g), g.waits(g.says(A))
        g.until("the first message has had its quiet", lambda: g.o.rows(
            "SELECT 1 FROM main_turns WHERE execution=? AND ready_after<?", g.turn(a), int(time.time() * 1000)))
        b, c = (g.waits(g.says(text)) for text in (B, C))
        reply(hold, "NO_REPLY")
        body, q = g.wire("the model is asked for the first message")
        shows = g.equal("its request shows what was said since, asks about its own message, and takes neither", (
            lines(body, B, C), A in str(body["messages"][-1]["content"]), g.turn(b) == g.turn(a), g.turn(c) == g.turn(a)),
                        ([("user", B), ("user", C)], True, False, False))
        reply(q, "NO_REPLY")
        body, q = g.wire("the model is asked for the talk since")
        g.equal("both later messages are asked for together", (shown(body, c, C), g.turn(b) == g.turn(c)), (True, True))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        two = g.equal("two requests answered the three messages, for no task", (asked(g) - before, g.works() - works), (2, 0))
        g.ctx.witness(NODE + "initial_history_exposure_preserves_unaccepted_ordinary_opportunity", shows, two)

        g.begin("said to the Bot behind talk that waits")
        before = asked(g)
        a, _, q = g.opens()
        c = g.waits(g.says(C, other=True))
        d = g.waits(g.says("Yuki，明确的新请求"))
        g.equal("the running turn takes neither", (asked(g) - before, g.turn(d) == g.turn(a)), (1, False))
        reply(q, "NO_REPLY")
        body, q = g.wire("the model is asked for what was said to the Bot")
        own = g.equal("it is asked next, in a turn of its own", ("明确的新请求" in str(body["messages"][-1]["content"]), g.requests(d)),
                      (True, 1))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        two = g.equal("the talk that waited has no request of its own", (asked(g) - before, g.requests(c)), (2, 0))
        g.ctx.witness(NODE + "direct_stays_immediate_and_invitation_joins_the_existing_worker[direct]", own, two)

        g.begin("invited after a later message")
        works, before = g.works(), asked(g)
        a, first, q = g.opens()
        g.waits(g.says(B))
        c = g.says(C, other=True, accept=False)
        body, q = g.read(q)
        seen = g.equal("what nobody has judged yet is in the next request as something said, not as its input",
                       (shown(body, c, C), g.turn(c)), (True, None))
        d = g.waits(g.says("D：后到的新请求"))
        g.invites(c)
        g.until("the invitation is settled", lambda: g.state(c))
        late = g.equal("the late invitation takes nothing from the later message, which still waits", (
            g.turn(c), g.state(c), g.state(d), g.turn(d) == g.turn(a)), (None, [("held",)], [("pending",)], False))
        reply(q, "NO_REPLY")
        body, q = g.wire("the model is asked for the later message")
        own = g.equal("the later message is asked in a turn of its own",
                      ("D：后到的新请求" in str(body["messages"][-1]["content"]), g.requests(d)), (True, 1))
        reply(q, "NO_REPLY")
        g.quiet("nothing more is answered")
        three = g.equal("three requests were made, for no task", (asked(g) - before, g.turn(c), g.works() - works), (3, None, 0))
        g.ctx.witness(NODE + "late_classification_does_not_claim_old_observation_or_replace_new_latest", seen, late, own, three)

    def participant(o):
        """The participation plugin of a group a Bot is in: its configuration, and how it invites Yuki to a message."""
        folder = o.svc.data.parent / "group-participant"
        folder.mkdir()
        with o.svc.running():
            entry = o.op("entry", "group", GROUP)["entry"]
        args = [str(o.ctx.root / "tests/peers/terminal/consumer.py"), str(folder), str(o.ctx.root / "sdk/python")]
        text = (f'\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n[[qq.bots]]\nself_id="100"\n'
                f'stage={json.dumps(o.bot["assignment"])}\ntoken_env="GROUP_TURNS_TOKEN"\n'
                f'\n[[plugins]]\nid="participation"\nnamespace="participation"\nprogram={json.dumps(sys.executable)}\n'
                f'args={json.dumps(args)}\ngrants=["participation.promote","forget.owner"]\n'
                f'[plugins.participation]\nentries={json.dumps([entry])}\n')
        made = itertools.count(101)

        def invites(event):
            o.until((folder / "ready.json").is_file)
            n = next(made)
            out = folder / f"cmd-{n}.json"
            out.with_suffix(".tmp").write_text(json.dumps({"id": n, "method": "participation.promote", "params": {"event": event}}))
            out.with_suffix(".tmp").replace(out)
            answer = folder / f"out-{n}.json"
            o.until(answer.is_file)
            assert json.loads(answer.read_bytes())["result"]["accepted"] is True, answer.read_text()
        return text, invites

    def staged(path, *parts, quiet="0", plugin=False):
        def scenario(ctx, s):
            o = Owner(ctx, path, 63)
            s.watch(o)
            text, invites = participant(o) if plugin else ("", None)
            with Recorder() as model:
                o.config(model, text)
                environment = {**os.environ, "GROUP_TURNS_TOKEN": "offline-group", WINDOW: quiet}
                if quiet is None:
                    del environment[WINDOW]
                with o.svc.running(environment=environment):
                    g = Group(ctx, s, o, model)
                    g.invites = invites
                    s.behaviour()
                    for part in parts:
                        part(g)
                    g.quiet("every turn is over")
            return {"scenes": len(parts)}
        return scenario

    return [("group-joins", staged("group-a", joined("NO_REPLY", "NO_REPLY"), joined("普通 final", r"\u666e\u901a final"),
                                   answered_once, said_again, attachments, ended(False), ended(True))),
            ("group-rights", staged("group-b", authority(False), authority(True), beside_task(False), beside_task(True),
                                    said_later, between_inputs, addressed)),
            ("group-overheard", staged("group-c", overheard, exposed, interrupted, yielded, between(False), between(True))),
            ("group-invited", staged("group-d", crowded, invited, plugin=True)),
            ("group-calm", staged("group-e", calmed, quiet=None, plugin=True))]
