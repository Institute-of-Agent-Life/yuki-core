"""CORE-064: an adopted QQ Bot shows that it is typing while a Main turn runs in a private chat, and until it ends.
The behaviour is that of the upstream tests it witnesses in test_processing_status.py, over a real connection."""

import json
import threading
import time
from contextlib import closing

from tests.harness.adopted_bot import MAIN, Deployment, ack, prove
from tests.harness.compact import call, reply
from tests.peers.chat.recorder import Recorder

NODE = "tests/unit/test_processing_status.py::test_"


class Line:
    """The Bot's side of the connection: every action it is sent is kept and answered."""

    def __init__(self, peer):
        self.peer, self.frames = peer, []
        peer.socket.settimeout(None)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            while (frame := self.peer.receive()) is not None:
                self.frames.append(frame)
                ack(self.peer, frame, {"message_id": 95000 + len(self.frames)})
        except (OSError, ValueError):
            pass  # The scene closed the connection.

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

    return [("qq-typing", typing)]
