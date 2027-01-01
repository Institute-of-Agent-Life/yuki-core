"""CORE-064: a QQ Bot shows that it is typing while a Main turn runs in a private chat, and until it ends: the adopted
one always, one named in `[qq]` when its `typing_private` says so. It waits for the platform's answers, but not long.
The behaviour is that of the upstream tests it witnesses in test_processing_status.py, over a real connection."""

import json
import sqlite3
import threading
import time
from contextlib import closing

from tests.harness.adopted_bot import MAIN, Deployment, ack, prove
from tests.harness.compact import call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

NODE = "tests/unit/test_processing_status.py::test_"
ADAPTER = "tests/unit/test_platform_activity.py::test_"
KEY = "typing-synthetic-key"
SECRET = "private transport credentials must not be logged"


class Line:
    """The Bot's side of the connection: every action it is sent is kept and answered. The answer to a typing status in
    `withheld` waits for `give`, and one in `refused` is a refusal, after the first `spared` of them."""

    def __init__(self, peer):
        self.peer, self.frames, self.unanswered = peer, [], []
        self.withheld, self.refused, self.spared = (), (), 0
        peer.socket.settimeout(None)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            while (frame := self.peer.receive()) is not None:
                status = frame["params"]["event_type"] if frame["action"] == "set_input_status" else None
                if status in self.withheld:
                    self.unanswered.append(frame)
                elif status in self.refused and self.spared <= 0:
                    self.peer.send({"echo": frame["echo"], "status": "failed", "retcode": 100, "data": None,
                                    "message": SECRET})
                else:
                    self.spared -= status in self.refused
                    ack(self.peer, frame, {"message_id": 95000 + len(self.frames)})
                self.frames.append(frame)
        except (OSError, ValueError):
            pass  # The scene closed the connection.

    def give(self):
        """The answers that were withheld, and none is from now on."""
        self.withheld = ()
        while self.unanswered:
            ack(self.peer, self.unanswered.pop(0), {})

    def since(self, start):
        """What it was told since: each typing status, and the messages sent."""
        frames = self.frames[start:]
        return ([(f["params"]["user_id"], f["params"]["event_type"]) for f in frames if f["action"] == "set_input_status"],
                [f["action"] for f in frames if f["action"].startswith("send_")])


def scenes():
    def typing(ctx, s):
        d = Deployment(ctx, "qq-typing", ENABLED_GROUPS="700")
        with Recorder() as model:
            with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
                config.write(MAIN % json.dumps(model.url))
            with d.running(), closing(d.connect()) as peer:
                prove(peer, "100")
                d.until(lambda: d.state()[1]["online"])
                line = Line(peer)

                def wire():
                    raw, q = model.receive(timeout=12)
                    return json.loads(raw), q

                def stopped(start):
                    d.until(lambda: line.since(start)[0][-1:] == [(200, 0)])

                def shape(start):
                    """The statuses since, a refresh of the same one left out."""
                    told = line.since(start)[0]
                    return [one for n, one in enumerate(told) if n == 0 or told[n - 1] != one]

                def turn(outcome):
                    start = len(line.frames)
                    peer.send(d.packet("真实请求 " + outcome))
                    _, q = wire()
                    d.until(lambda: line.since(start)[0])
                    before = f"a private turn shows the Bot typing to its person while the model is asked: {outcome}"
                    ctx.equal(before, shape(start), [(200, 1)])
                    if outcome == "cancel":
                        peer.send(d.packet("/ai admin session stop"))
                    elif outcome == "error":
                        q.put(({"error": {"message": "synthetic model failure"}}, 0, 400))
                    else:
                        reply(q, "NO_REPLY")
                    stopped(start)
                    if outcome == "cancel":
                        reply(q, "too late")
                    after = f"the status stops once when the turn is over: {outcome}"
                    ctx.equal(after, shape(start), [(200, 1), (200, 0)])
                    if outcome == "success":
                        quiet = "the turn itself sent nothing"
                        ctx.equal(quiet, line.since(start)[1], [])
                        ctx.witness(NODE + "supported_scope_keeps_the_original_route_and_unsupported_scope_stops_in_memory[False]",
                                    before, after)
                        ctx.witness(NODE + "actual_main_starts_typing_while_model_is_pending_and_stops_on_exit[success]",
                                    before, after, quiet)
                        ctx.witness(ADAPTER + "qq_private_typing_and_cancel_use_original_account_and_native_status",
                                    before, after)
                    else:
                        ctx.witness(NODE + f"actual_main_starts_typing_while_model_is_pending_and_stops_on_exit[{outcome}]",
                                    before, after)

                turn("success")
                person, = d.rows("SELECT p.id FROM persons p JOIN assignments s ON s.original_person=p.id "
                                 "JOIN accounts a ON a.id=s.account_id WHERE a.native='200'")[0]
                d.svc.command("operator", "person", "set-admin", person, "true", name="the person becomes an administrator")
                turn("error")
                turn("cancel")

                start = len(line.frames)
                asked = d.packet("群里的请求", 700, at="100")
                peer.send(asked)
                _, q = wire()
                time.sleep(2.5)
                reply(q, "NO_REPLY")
                d.until(lambda: d.rows("SELECT 1 FROM executions x JOIN events e ON e.id=x.source WHERE e.source_key=? "
                                       "AND x.state='completed'", str(asked["message_id"])))
                group = "a group turn shows no typing"
                ctx.equal(group, line.since(start)[0], [])
                ctx.witness(NODE + "supported_scope_keeps_the_original_route_and_unsupported_scope_stops_in_memory[True]", group)
                ctx.witness(ADAPTER + "qq_group_has_no_private_typing_operation", group)

                start = len(line.frames)
                peer.send(d.packet("两件事一起做"))
                _, q = wire()
                reply(q, calls=[call("open", "manage_task", {"action": "start", "goal": "两件事一起做"}),
                                call("spawn", "start_subtask", {"goal": "the worker's part"})])
                two = [wire() for _ in range(2)]
                own = [q for body, q in two if any(m.get("tool_call_id") == "spawn" for m in body["messages"])]
                worker = [q for body, q in two if not any(m.get("tool_call_id") == "spawn" for m in body["messages"])]
                ctx.check("the task and its worker each have a request", len(own) == 1 and len(worker) == 1)
                reply(own[0], calls=[call("hold", "wait", {"for": [{"seconds": 3600}]})])
                d.until(lambda: d.rows("SELECT 1 FROM work_waits WHERE state='armed'"))
                time.sleep(1)
                shared = "the status goes on while another turn of the chat runs"
                ctx.equal(shared, shape(start), [(200, 1)])
                reply(worker[0], "做完了")
                stopped(start)
                last = "the last of the overlapping turns stops it, once"
                ctx.equal(last, shape(start), [(200, 1), (200, 0)])
                ctx.witness(NODE + "overlapping_turns_share_status_until_the_last_turn_exits", shared, last)
        return {"frames": len(line.frames)}

    return [("qq-typing", typing), ("qq-typing-answers", answers)]


def answers(ctx, s):
    """A Bot named in `[qq]`, whose platform is slow to answer its statuses, or refuses them."""
    d = Deployment(ctx, "qq-typing-answers", TYPING_KEY=KEY, ONEBOT_ACCESS_TOKEN="")

    def until(check):
        return d.until(check, 40)

    def op(*args, name):
        return d.svc.command("operator", *map(str, args), name=name)

    with d.running():
        bot = op("account", "open", "qq", "qq", "100", 1, "--start", 1, name="the Bot is opened")["assignment"]
        person = "00000000-0000-4000-8000-000000000730"
        op("person", "create", person, name="the person is created")
        op("account", "open", "qq", "qq", "200", 1, "--person", person, "--start", 1, name="the person's account is opened")
    log = ctx.working / "qq-typing-answers.log"
    with Recorder() as model, log.open("w", encoding="utf-8") as errors:
        with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url) + '\n[qq]\nnamespace="qq"\ndesignated_ingress="100"\n'
                         f'[[qq.bots]]\nself_id="100"\nstage={json.dumps(bot)}\ntoken_env="TYPING_KEY"\n'
                         "typing_private=true\n")
        with d.svc.running(environment=d.environment, log=errors), closing(Peer(d.svc.address, "100", KEY)) as peer:
            until(lambda: op("qq", "status", "100", name="the Bot's connection is read")["online"])
            line = Line(peer)

            def told(start):
                return [status for _, status in line.since(start)[0]]

            def shape(start):
                """The statuses since, a refresh of the same one left out."""
                statuses = told(start)
                return [one for n, one in enumerate(statuses) if n == 0 or statuses[n - 1] != one]

            def ended(start, count):
                until(lambda: len(shape(start)) >= count and shape(start)[-1] == 0)

            def ask(words):
                """A private message, and the model's request for it, still open."""
                packet = d.packet(words)
                peer.send(packet)
                return packet, model.receive(timeout=30)[1]

            def finish(packet, q):
                reply(q, "NO_REPLY")
                until(lambda: d.rows("SELECT 1 FROM executions x JOIN events e ON e.id=x.source WHERE e.source_key=? "
                                       "AND x.state='completed'", str(packet["message_id"])))

            def lease(event, holder, begin):
                op("qq", "typing", event, holder, "true" if begin else "false",
                   name=f"another turn of the chat {'begins' if begin else 'ends'}: {holder}")

            def failures():
                rows = log.read_text(encoding="utf-8").split("\n")[:-1]
                rows = [json.loads(row) for row in rows if "typing status failed" in row]
                return [(failure["phase"], failure["reason"]) for failure in rows]

            def answered(phase, steps):
                """What the steps saw, with the answer they give to a start or a stop coming while it is waited for. The
                core waits four seconds: when it says that it had given this one up, the runner was too slow for the
                question the steps are about, and they are taken again."""
                for _ in range(12):
                    before = failures().count((phase, "unanswered"))
                    seen = steps()
                    if failures().count((phase, "unanswered")) == before:
                        return seen
                raise AssertionError(f"no {phase} was answered within the time it is waited for")

            def slow_start():
                line.withheld = (1,)
                start = len(line.frames)
                first = ask("第一次请求")
                until(lambda: told(start))
                finish(*first)
                second = ask("第二次请求")
                entered = told(start)
                line.give()
                until(lambda: len(shape(start)) >= 3)
                begun = shape(start)[:3]
                finish(*second)
                ended(start, 4)
                return entered, begun, shape(start), told(start).count(0)

            seen = answered("start", slow_start)
            entered = "a start the platform has not answered delays neither the model's request nor the end of the turn"
            ctx.equal(entered, seen[0], [1])
            order = "the next status starts when the one before has been started and stopped"
            ctx.equal(order, seen[1], [1, 0, 1])
            once = "each status is stopped once"
            ctx.equal(once, seen[2:], ([1, 0, 1, 0], 2))
            ctx.witness(NODE + "route_and_start_network_never_delay_main_entry", entered, once)
            ctx.witness(NODE + "slow_stop_never_delays_main_completion_or_the_next_model_request[start]", entered, order, once)

            def slow_stop():
                line.withheld = (0,)
                start = len(line.frames)
                first = ask("第三次请求")
                until(lambda: told(start))
                finish(*first)
                until(lambda: len(shape(start)) >= 2)
                second = ask("第四次请求")
                time.sleep(0.4)
                entered = shape(start)
                line.give()
                until(lambda: len(shape(start)) >= 3)
                finish(*second)
                ended(start, 4)
                return entered, shape(start), told(start).count(0), second[0]

            *seen, packet = answered("stop", slow_stop)
            entered = "a stop the platform has not answered delays no request, and nothing is started before its answer"
            ctx.equal(entered, seen[0], [1, 0])
            order = "the next status starts after the answer to the stop, and is stopped once"
            ctx.equal(order, seen[1:], [[1, 0, 1, 0], 2])
            ctx.witness(NODE + "slow_stop_never_delays_main_completion_or_the_next_model_request[stop]", entered, order)
            event = d.event(packet)[0][0]

            def middle():
                line.withheld = (0,)
                start = len(line.frames)
                lease(event, "original", True)
                until(lambda: told(start))
                lease(event, "original", False)
                until(lambda: len(shape(start)) >= 2)
                lease(event, "middle", True)
                lease(event, "middle", False)
                lease(event, "third", True)
                waiting = shape(start)
                line.give()
                until(lambda: len(shape(start)) >= 3)
                lease(event, "third", False)
                ended(start, 4)
                return waiting, shape(start), told(start).count(0)

            seen = answered("stop", middle)
            waiting = "a turn that began and ended before the answer to a stop lets no later one start sooner"
            ctx.equal(waiting, seen[0], [1, 0])
            after = "the third turn starts after the answer to the first one's stop, and the middle one never did"
            ctx.equal(after, seen[1:], ([1, 0, 1, 0], 2))
            ctx.witness(NODE + "cancelled_middle_session_keeps_the_original_stop_before_a_third_start[True]", waiting, after)

            line.withheld = (1,)
            start, before = len(line.frames), len(failures())
            running = ask("第五次请求")
            until(lambda: len(told(start)) >= 2)
            bounded = "a start that is never answered is given up and stopped once while the turn runs"
            ctx.equal(bounded, (told(start), ("start", "unanswered") in failures()[before:]), ([1, 0], True))
            finish(*running)
            ctx.witness(NODE + "start_and_stop_are_bounded_by_the_native_ui_refresh_lifetime[start]", bounded)
            line.withheld, line.unanswered = (0,), []
            start, before = len(line.frames), len(failures())
            finish(*ask("第六次请求"))
            until(lambda: len(shape(start)) >= 2)
            following = ask("第七次请求")
            until(lambda: len(shape(start)) >= 3)
            bounded = "a stop that is never answered is given up, and the next status starts"
            ctx.equal(bounded, (shape(start), ("stop", "unanswered") in failures()[before:]), ([1, 0, 1], True))
            line.give()
            finish(*following)
            ended(start, 4)
            ctx.witness(NODE + "start_and_stop_are_bounded_by_the_native_ui_refresh_lifetime[stop]", bounded)

            for refused, phase in ((1, "start"), (2, "refresh")):
                start, before = len(line.frames), len(failures())
                line.refused, line.spared = (1,), refused - 1
                running = ask(f"第{refused}次被拒绝")
                until(lambda: told(start)[-1:] == [0])
                event = d.event(running[0])[0][0]
                lease(event, "beside", True)
                time.sleep(4.5)
                lease(event, "beside", False)
                finish(*running)
                time.sleep(0.3)
                name = f"a refused {phase} ends the status, which is stopped once and not tried again while turns run"
                ctx.equal(name, (told(start), (phase, "refused") in failures()[before:], SECRET in log.read_text(encoding="utf-8")),
                          ([1] * refused + [0], True, False))
                ctx.witness(NODE + "failed_start_or_refresh_ends_status_without_retry_or_sensitive_logging[%d]" % refused, name)
                if refused == 1:
                    ctx.witness(ADAPTER + "qq_typing_failure_is_not_retried_by_the_adapter", name)
            line.refused = ()
            start = len(line.frames)
            finish(*ask("最后一次请求"))
            ended(start, 2)
            ctx.equal("a later turn shows typing again", shape(start), [1, 0])

            start = len(line.frames)
            lease(event, "erased", True)
            until(lambda: told(start))
            with closing(sqlite3.connect(d.svc.data / "core.sqlite", timeout=5)) as db, db:
                # Only the message goes: a forget would end the conversation, and its status with it. No erasure
                # request stands behind this row, so its keys are not asked for.
                db.execute("INSERT INTO invalidated_sources(source,subject,watermark) VALUES(?,?,0)", (event, person))
            lease(event, "erased", False)
            ended(start, 2)
            ctx.equal("typing begun for a message stops when it is told to, though the message was erased meanwhile",
                      shape(start), [1, 0])
    return {"frames": len(line.frames)}
