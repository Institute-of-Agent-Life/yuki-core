"""What upstream's tool and output variables change: how much of a result the model sees, how long the rest is
kept, and whether and how many subtasks run."""
import json
import queue
import time
from contextlib import closing

from tests.harness.adopted_bot import MAIN, Deployment, prove
from tests.harness.compact import call, reply
from tests.peers.chat.recorder import Recorder

LONG = "述" * 900


def scenes(ctx):
    d = Deployment(ctx, "tool-settings")

    def result(raw, name):
        return next(m["content"] for m in json.loads(raw)["messages"] if m.get("tool_call_id") == name)

    def ask(answer, *calls):
        reply(answer, calls=[call(*item) for item in calls])
        return model.receive(timeout=12)

    def final(event):
        """What a finished turn keeps as its text."""
        rows = d.until(lambda: d.rows(
            "SELECT t.result FROM main_turns t JOIN main_inputs i ON i.execution=t.execution JOIN events e ON e.id=i.event "
            "WHERE e.source_key=? AND t.result IS NOT NULL", str(event["message_id"])))
        kept = json.loads(rows[0][0])
        return kept if isinstance(kept, str) else kept.get("content") or kept.get("text")

    def said(peer, text):
        packet = d.packet(text)
        peer.send(packet)
        raw, answer = model.receive(timeout=12)
        return packet, raw, answer

    with Recorder() as model:
        with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url))
        with d.running(AGENT_TOOL_RESULT_MAX_CHARACTERS="600", TOOLING_RESULT_ARTIFACT_RETENTION_SECONDS="2",
                       SUBAGENTS_ENABLED="false", MAX_OUTPUT_CHARACTERS="5"), closing(d.connect()) as peer:
            prove(peer, "100")
            packet, _, answer = said(peer, LONG)
            reply(answer, "abcdefghij")
            ctx.equal("MAX_OUTPUT_CHARACTERS bounds a turn's final text", final(packet), "abcde")
            _, _, answer = said(peer, "what did I say")
            raw, answer = ask(answer, ("page", "read_chat", {}))
            page = result(raw, "page")
            handle = json.loads(page)["artifact_handle"]
            ctx.check("AGENT_TOOL_RESULT_MAX_CHARACTERS bounds what the model sees", len(json.dumps(
                json.loads(page), ensure_ascii=False, separators=(",", ":"))) <= 600 and LONG not in page)
            raw, answer = ask(answer, ("soon", "read_result", {"handle": handle}))
            ctx.check("the rest is stored", "unavailable" not in result(raw, "soon"))
            time.sleep(3.1)
            raw, answer = ask(answer, ("late", "read_result", {"handle": handle}))
            ctx.check("a stored result is gone after its retention", "unavailable" in result(raw, "late"))
            _, answer = ask(answer, ("start", "manage_task", {"action": "start", "goal": "主任务"}))
            raw, answer = ask(answer, ("child", "start_subtask", {"goal": "子任务"}))
            ctx.check("SUBAGENTS_ENABLED=false refuses a subtask", "subagent_admission_disabled" in result(raw, "child"))
            ctx.equal("a refused subtask is not stored",
                      d.rows("SELECT count(*) FROM work_nodes WHERE parent IS NOT NULL"), [(0,)])
            reply(answer, calls=[call("done", "manage_task", {"action": "finish", "result": "完成"})])
            d.until(lambda: d.rows("SELECT 1 FROM work_nodes WHERE status='completed'"))

        with d.running(AGENT_TOOL_RESULT_MAX_CHARACTERS="64000", TOOLING_RESULT_ITEM_LIMIT="1",
                       TOOLING_RESULT_ARTIFACT_ENABLED="false", SUBAGENT_CONCURRENCY="1"), closing(d.connect()) as peer:
            prove(peer, "100")
            packet, _, answer = said(peer, "again")
            raw, answer = ask(answer, ("page", "read_chat", {"order": "oldest"}))
            page = json.loads(result(raw, "page"))
            # capabilities/results.py:205-215 and :435-487: the limit counts an object's keys as well.
            ctx.equal("TOOLING_RESULT_ITEM_LIMIT shortens a list that would fit",
                      (page["truncated"], len(page["data"])), (True, 1))
            ctx.check("without stored results there is nothing more to read", "read_more" not in page)
            reply(answer, "abcdefghij")
            ctx.equal("a turn's final text is whole within the limit", final(packet), "abcdefghij")

            _, _, answer = said(peer, "do two things")
            _, answer = ask(answer, ("start", "manage_task", {"action": "start", "goal": "两件事"}))
            reply(answer, calls=[call("a", "start_subtask", {"goal": "子任务甲"}),
                                 call("b", "start_subtask", {"goal": "子任务乙"})])
            runs = {row[0] for row in d.until(lambda: (
                lambda rows: rows if len(rows) == 2 else None)(d.rows(
                    "SELECT r.execution FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE w.parent IS NOT NULL")))}

            def started():
                return sum(1 for (run,) in d.rows("SELECT DISTINCT execution FROM activations") if run in runs)

            d.until(lambda: started() == 1)
            time.sleep(0.6)
            ctx.equal("SUBAGENT_CONCURRENCY keeps the second subtask waiting", started(), 1)
            # The parent's own request and the first subtask's come in either order.
            requests = [model.receive(timeout=12) for _ in range(2)]
            requests.sort(key=lambda request: any(m.get("tool_call_id") == "b" for m in json.loads(request[0])["messages"]))
            (_, first), (_, parent) = requests
            reply(first, calls=[call("end", "manage_task", {"action": "finish", "result": "甲完成"})])
            ctx.check("the second subtask starts once the first has ended", d.until(lambda: started() == 2))
            reply(parent)
            try:
                while True:
                    reply(model.receive(timeout=1)[1])
            except queue.Empty:
                pass
        with d.running(AGENT_TOOL_RESULT_MAX_CHARACTERS="32000"), closing(d.connect()) as peer:
            prove(peer, "100")
            _, _, answer = said(peer, "once more")
            raw, answer = ask(answer, ("page", "read_chat", {"order": "oldest"}))
            ctx.check("a larger limit shows the whole message", LONG in result(raw, "page"))
            reply(answer, "")
    return {"subtasks": len(runs)}
