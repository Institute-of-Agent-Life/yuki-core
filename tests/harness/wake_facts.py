"""Upstream's scenes of a Work that waits for the next message while the message has its own turn: the wake tells who
handles it, as of when the signal is read. A command the observer waits for beside the message holds its wake back, so
that each scene says when it reads. Commands go to the stand-in Manager of turn_commands."""
import json
import os
import re
import time
import uuid

from tests.harness.compact import Owner, call, reply
from tests.harness.continuity_nodes import facts
from tests.harness.turn_commands import GROUP, environment
from tests.peers.chat.recorder import Recorder

FILE = "tests/integration/test_work_wake_facts_e2e.py::"
REQUEST = "Yuki，把演示环境升级一下"
NOBODY = "由它自己的对话处理，尚未登记任务"
BOB = "00000000-0000-4000-8000-000000000201"
KEPT = {"tty": True, "on_finish": "keep"}


class Room:
    """Observers that wait for the next message of one conversation, and the turns of what is said there."""

    def __init__(self, ctx, owner, model, peer, jobs):
        self.ctx, self.o, self.model, self.peer, self.jobs = ctx, owner, model, peer, jobs
        self.group, self.held, self.handles, self.count, self.rounds, self.woken = None, [], {}, 0, [], None

    def ask(self, work):
        """The next request of this Work, or of a turn without one; another's is kept for later."""
        while True:
            for index, (body, answer) in enumerate(self.held):
                if facts(body).get("work_id") == work:
                    del self.held[index]
                    return body, answer
            self.held.append(self.o.wire(self.model))

    def tell(self, answer, name=None, text="", **args):
        """A call or the last word of a turn. Returns the call's ID."""
        self.count += 1
        if name is None:
            return reply(answer, text)
        reply(answer, calls=[call(f"wake-{self.count}", name, args)])
        return f"wake-{self.count}"

    def launch(self, answer, run):
        """A kept command that runs until the scene ends it. Returns the Work it belongs to."""
        self.tell(answer, "run_command", command="bounded fixture " + run, **KEPT)
        frame = self.peer.take()
        handle = self.handles[run] = frame["params"]["handle"]
        work = self.peer.rpc("terminal.scope", {"handle": handle})["result"]["work_id"]
        self.jobs.start(handle, run)
        self.peer.rpc("terminal.bind", {"handle": handle, "request_id": handle, "run_id": run})
        self.peer.answer(frame, {"run_id": run, "status": "running", "pending": True, "next_cursor": 0})
        return work

    def end(self, run):
        self.jobs.end(self.handles[run], run)

    def armed(self, work):
        self.o.until(lambda: self.o.rows("SELECT 1 FROM work_waits WHERE work=? AND state='armed'", work))

    def waits(self, answer, work, *terms, every=False):
        self.tell(answer, "wait", **{"for": list(terms), **({"all": True} if every else {})})
        self.armed(work)

    def observers(self, tag, number=1, alone=False):
        """Works that wait for a message and for a command of theirs. The message that opens one is nothing the others
        wait for yet."""
        works = []
        for n in range(number):
            event = self.o.human(f"Yuki，observer {tag} {n}", self.group)
            _, answer = self.ask(None)
            self.tell(answer, "manage_task", action="start", goal=f"observer-{tag}-{n}")
            work = self.o.until(lambda: self.o.rows("SELECT work FROM work_accept_sources WHERE event=?", event))[0][0]
            for run in ("open", "gate"):
                _, answer = self.ask(work)
                self.launch(answer, f"{run}-{work}")
            _, answer = self.ask(work)
            self.waits(answer, work, {"run": f"open-{work}"})
            works.append(work)
        for work in works:
            self.end(f"open-{work}")
            _, answer = self.ask(work)
            if alone:
                self.waits(answer, work, {"message": True})
            else:
                self.waits(answer, work, {"message": True}, {"run": f"gate-{work}"}, every=True)
        return works

    def request(self, *observers):
        """The message, once its own turn is there and each observer has seen it."""
        event = self.o.human(REQUEST, self.group)
        for work in observers:
            self.o.until(lambda work=work: self.o.rows(
                "SELECT 1 FROM work_waits w JOIN work_wait_terms t ON t.wait=w.id WHERE w.work=? AND w.state='armed' "
                "AND t.hit='direct:'||?", work, event))
        return event

    def handled(self, run):
        """The message's own turn starts the command and waits for it. Returns its Work."""
        _, answer = self.ask(None)
        work = self.launch(answer, run)
        _, answer = self.ask(work)
        self.waits(answer, work, {"run": run})
        return work

    def signal(self, body):
        inbox = [item for item in facts(body).get("private_inbox", []) if item["kind"] == "wait_signal"]
        return json.loads(inbox[-1]["text"])

    def wake(self, work):
        """The observer reads its signal and waits again."""
        self.end(f"gate-{work}")
        body, answer = self.ask(work)
        self.woken = body
        self.waits(answer, work, {"message": True})
        self.rounds.append([("for" in json.loads(item["arguments"]), bool(item["effect_key"]), bool(item["result"]))
                            for item in facts(body).get("unobserved_tool_round", {}).get("calls", [])])
        return self.signal(body)

    def state(self, work):
        return self.o.rows("SELECT status FROM work_nodes WHERE id=?", work)[0][0]

    def cancel(self, work):
        known = self.o.op("control", "read", "work.get", json.dumps({"id": work}))
        self.o.op("control", "write", "work.cancel", json.dumps(
            {"id": work, "request_id": str(uuid.uuid4()), "expected_revision": known["revision"]}))
        self.o.until(lambda: self.state(work) == "cancelled")

    def finish(self, answer, work, action="finish", result="done"):
        self.tell(answer, "manage_task", action=action, result=result)
        self.o.until(lambda: self.state(work) in ("completed", "failed"))

    def started(self, work):
        return self.o.rows("SELECT count(*) FROM terminal_work_calls WHERE work=? AND run LIKE 'own-%'", work)[0][0]


def about(signal, event):
    """What the signal says of this message, and of no other."""
    found, = signal["requests"]
    if found["event_id"] != event:
        raise AssertionError(f"the signal is about {found['event_id']}")
    return found


def beside(body):
    """What the request says outside its runtime context, where the signal is."""
    text = "\n".join(str(m["content"]) for m in body["messages"])
    return re.sub(r"<runtime_context>.*?</runtime_context>", "", text, flags=re.S)


def running(ctx, r):
    work, = r.observers("running")
    event = r.request(work)
    handler = r.handled("own-running")
    signal = r.wake(work)
    told = about(signal, event)
    shown, = told["handling"]
    step, = [step for step in shown["recent_steps"] if step["tool"] == "run_command"]
    named = "a woken Work is told the Work that handles the message, and the command it has running"
    ctx.equal(named, (shown["work_id"], shown["state"], step.get("pending"), step.get("run_id")),
              (handler, "waiting_external", True, "own-running"))
    words = "the wake reads the words in its conversation and not in the signal, and may be the one they are meant for"
    ctx.equal(words, (REQUEST in beside(r.woken), "text" in told, "正是你在等的内容" in signal["observation"]),
              (True, False, True))
    once = "the command of the message was started once, by its own turn"
    ctx.equal(once, (r.started(handler), r.started(work)), (1, 0))
    r.end("own-running")
    r.finish(r.ask(handler)[1], handler)
    later = r.o.human("Yuki，另一件事")
    body, answer = r.ask(work)
    own = "a later wake is about its own message, and nothing beside its signal tells of a handler"
    ctx.equal(own, (about(r.signal(body), later)["event_id"], "handling" in beside(body)),
              (later, False))
    ctx.witness(FILE + "test_running_handler_is_named", named, words, once, own)
    r.waits(answer, work, {"message": True})
    r.tell(r.ask(None)[1])
    r.o.finished(later)
    r.cancel(work)


def ended(ctx, r):
    for state in ("completed", "failed", "cancelled"):
        work, = r.observers(state)
        event = r.request(work)
        if state == "cancelled":
            handler = r.handled("own-cancelled")
            r.cancel(handler)
        else:
            handler = r.launch(r.ask(None)[1], "own-" + state)
            r.finish(r.ask(handler)[1], handler, *(("fail", "装不上") if state == "failed" else ()))
        shown, = about(r.wake(work), event)["handling"]
        named = "the handler's state is the one of when the signal is read: " + state
        ctx.equal(named, (shown["work_id"], shown["state"]), (handler, state))
        once = "the request's command was started once, by its own turn: " + state
        ctx.equal(once, (r.started(handler), r.started(work)), (1, 0))
        ctx.witness(FILE + f"test_state_is_read_when_the_signal_is_read[{state}]", named, once)
        r.cancel(work)


def unregistered(ctx, r):
    for answered in (False, True):
        case = f"answered={answered}"
        # The first one waits for the message alone, and reads its signal while the message's turn has done nothing yet.
        work, = r.observers(case, alone=not answered)
        if not answered:
            event = r.o.human(REQUEST)
            body, answer = r.ask(work)
            signal = r.signal(body)
            r.waits(answer, work, {"message": True})
            r.tell(r.ask(None)[1], text="NO_REPLY")
        else:
            event = r.request(work)
            r.tell(r.ask(None)[1], text="NO_REPLY")
            r.o.finished(event)
            signal = r.wake(work)
        said = "a message whose turn has no Work is said to be handled by its own conversation: " + case
        ctx.equal(said, about(signal, event)["handling"], NOBODY)
        r.o.finished(event)
        idle = "and nothing is started for it: " + case
        ctx.equal(idle, r.started(work), 0)
        ctx.witness(FILE + f"test_handler_without_a_registered_work[{answered}]", said, idle)
        r.cancel(work)


def together(ctx, r):
    works = r.observers("three", 3)
    event = r.request(*works)
    handler = r.handled("own-three")
    named = [[shown["work_id"] for shown in about(r.wake(work), event)["handling"]] for work in works]
    same = "each of three Works that waited for one message is told its one handler, and none of the others"
    ctx.equal(same, named, [[handler]] * 3)
    once = "the command of that message was started once"
    ctx.equal(once, [r.started(work) for work in (handler, *works)], [1, 0, 0, 0])
    ctx.witness(FILE + "test_every_observer_sees_the_same_handler", same, once)
    for work in (handler, *works):
        r.cancel(work)


def withdrawn(ctx, r):
    work, = r.observers("withdrawn")
    event = r.request(work)
    r.tell(r.ask(None)[1], text="NO_REPLY")
    r.o.finished(event)
    r.o.op("privacy", "erase", "wake-withdrawn", r.o.actor, json.dumps([event]))
    signal = r.wake(work)
    gone = "a message withdrawn before the signal is read is told without its words"
    ctx.equal(gone, (about(signal, event)["text"], REQUEST in json.dumps(signal, ensure_ascii=False)),
              ("原事件正文不可读", False))
    ctx.witness(FILE + "test_unreadable_message_has_no_text", gone)
    r.cancel(work)


def aside(ctx, r):
    r.o.human("Yuki，先准备升级")
    host = r.handled("own-aside")
    work, = r.observers("aside")
    r.end("own-aside")
    _, answer = r.ask(host)
    event = r.request(work)
    before = r.o.rows("SELECT count(*) FROM work_nodes")
    r.tell(answer, "get_tasks")
    body, answer = r.ask(host)
    ctx.check("the running Work reads the message that was said into it", REQUEST in str(body["messages"]))
    r.finish(answer, host)
    shown, = about(r.wake(work), event)["handling"]
    took = "a message a running Work took is told with that Work, as it is by now"
    ctx.equal(took, (shown["work_id"], shown["state"]), (host, "completed"))
    alone = "and no other Work was opened for it"
    ctx.equal(alone, (r.o.rows("SELECT count(*) FROM work_nodes"), r.started(host), r.started(work)), (before, 1, 0))
    ctx.witness(FILE + "test_aside_names_the_work_that_took_it", took, alone)
    r.cancel(work)


def foreign(ctx, r):
    r.group = GROUP
    work, = r.observers("group")
    alice, r.o.user = r.o.user, r.bob
    event = r.request(work)
    handler = r.handled("own-group")
    r.o.user = alice
    shown = about(r.wake(work), event)["handling"]
    bare = "in a group another member's Work is told by its ID and state alone"
    ctx.equal(bare, shown, [{"work_id": handler, "state": "waiting_external"}])
    once = "the other member's command was started once"
    ctx.equal(once, (r.started(handler), r.started(work)), (1, 0))
    ctx.witness(FILE + "test_group_member_sees_no_foreign_steps", bare, once)
    r.group = None
    return work


def restarted(ctx, r, work):
    """`work` read its signal and waits again when the Host stops."""
    def spent():
        return (r.o.rows("SELECT count(*) FROM model_requests"), r.o.rows("SELECT count(*) FROM terminal_work_calls"),
                r.o.rows("SELECT id,wake_execution FROM work_waits WHERE work=? AND state='woke' ORDER BY rowid", work))
    before = spent()

    def after():
        time.sleep(2)
        silent = "a restart wakes the Work that read its signal no second time, and starts nothing again"
        ctx.equal(silent, (spent(), r.model.wires.empty()), (before, True))
        read = "its signals stay read"
        ctx.equal(read, r.o.rows("SELECT count(*) FROM work_mail WHERE work=?1 AND kind='wait_signal' AND id>"
                                 "(SELECT watermark FROM work_consumption WHERE work=?1)", work), [(0,)])
        ctx.witness(FILE + "test_restart_does_not_replay_the_wake", silent, read)
    return after


def scenes(ctx, manager):
    owner = Owner(ctx, "wake-facts", 63)
    peer = manager(owner, ctx.working / "wake-peer")
    with Recorder() as model, environment() as (address, jobs):
        env = {**os.environ, "YUKI_ENV_MANAGER_SOCKET": address}
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["terminal_exec", "terminal_read", "terminal_control"],
                                  grants='["tool.call","terminal.work","forget.owner"]'))
        r = Room(ctx, owner, model, peer, jobs)
        with owner.svc.running(environment=env):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            owner.op("person", "create", BOB)
            r.bob = owner.op("account", "open", "qq", "compact", "201", 1, "--person", BOB, "--start", 1)
            for scene in (running, ended, unregistered, together, withdrawn, aside):
                scene(ctx, r)
            ctx.equal("each wake carries the round its last run ended on, the wait, with its key and its result",
                      (len(r.rounds) > 3, [seen for seen in r.rounds if seen != [(True, True, True)]]), (True, []))
            after = restarted(ctx, r, foreign(ctx, r))
        with owner.svc.running(environment=env):
            after()
