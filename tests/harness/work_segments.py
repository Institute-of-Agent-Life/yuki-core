"""Recover the original paid chain across a segment yield, without resetting its root."""

import json
import time
import uuid
from urllib.request import Request, urlopen
from concurrent.futures import ThreadPoolExecutor

from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.peers.chat.recorder import Recorder


def run(ctx):
    proofs = []
    # The segment limit is retired (CORE-064): a Work cut by a crash after its pairing continues on
    # its one root budget, with no segment yield and no second purchase.
    o = Owner(ctx, "segment-cut-0", 25)
    with o.svc.running():
        original = o.human("preserve this Work across the original segment")
    with Recorder() as peer:
        o.config(peer)
        with (o.svc.data / "yuki.toml").open("a") as cfg:
            cfg.write("\n[work_segments]\nmodel_requests=1\nresume_delay_ms=2000\n")
        with ThreadPoolExecutor(max_workers=1) as pool:
            death = pool.submit(kill_writer, ctx, o.svc.data, "work_delivery_crash_child",
                                "paired-before-normal-observation", {})
            _, q = o.wire(peer)
            reply(q, calls=[call("accept", "manage_task", {"action": "start", "goal": "original segment Work"})])
            death.result()
        work, exec = o.rows("SELECT id,owner_execution FROM work_nodes")[0]
        original_requests = o.rows("SELECT id,activation,root FROM model_requests ORDER BY rowid")
        ctx.equal("first request reserves original root once", o.rows("SELECT reserved_requests FROM root_budgets"), [(1,)])
        with o.svc.running():
            body, q = o.wire(peer)
            ctx.check("cold original accept receipt survives", any(m.get("tool_call_id") == "accept" for m in body["messages"]))
            reply(q, calls=[call("once", "send", {"text": "one segment delivery"})])
            _, q = o.wire(peer)
            reply(q, calls=[call("read", "find_contacts", {"target": {"person_id": o.actor}})])
            body, q = o.wire(peer)
            read = json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == "read"))
            ctx.equal("the Work runs past the retired limit and sees the exact original contact", read["items"][0]["id"], o.actor)
            reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "original task finished"})])
            o.finished(original)
            ctx.equal("terminal proposal settles before another request", o.rows("SELECT reserved_requests FROM root_budgets"), [(4,)])
            ctx.equal("same Work and original execution complete", o.rows("SELECT id,owner_execution,status FROM work_nodes"), [(work, exec, "completed")])
            ctx.equal("first paid identity remains exact", o.rows("SELECT id,activation,root FROM model_requests ORDER BY rowid LIMIT 1"), original_requests)
            ctx.equal("one physical delivery across the restart", len(peer.deliveries), 1)
            ctx.equal("no segment is ever opened", o.rows("SELECT count(*) FROM main_segments"), [(0,)])
            proofs.append({"cut": "paired-before-normal-observation", "work": work, "execution": exec,
                           "requests": o.rows("SELECT id,activation,root FROM model_requests ORDER BY rowid"),
                           "deliveries": peer.deliveries})

    for failure in ("unknown", "root_exhausted"):
        o = Owner(ctx, "segment-" + failure, 25)
        with o.svc.running():
            event = o.human("retain original failure at segment boundary")
        with Recorder() as peer:
            o.config(peer)
            config = o.svc.data / "yuki.toml"
            config.write_text(config.read_text().replace("root_slots=8", "root_slots=2") + "\n[work_segments]\nmodel_requests=1\nresume_delay_ms=1\n")
            with o.svc.running():
                _, q = o.wire(peer)
                reply(q, calls=[call("accept", "manage_task", {"action": "start", "goal": "keep root"})])
                _, q = o.wire(peer)
                if failure == "unknown":
                    q.put((b'{"choices":[', 10))
                else:
                    reply(q, calls=[call("read", "find_contacts", {"target": {"person_id": o.actor}})])
                o.until(lambda: o.rows("SELECT id FROM executions WHERE source=? AND state='held'", event))
                before = o.rows("SELECT id,state FROM model_attempts ORDER BY rowid")
                ctx.equal("two original reservations at failure", o.rows("SELECT reserved_requests FROM root_budgets"), [(2,)])
            with o.svc.running():
                time.sleep(0.1)
                ctx.equal("cold failure keeps original attempts", o.rows("SELECT id,state FROM model_attempts ORDER BY rowid"), before)
                ctx.check("no unknown or root exhaustion repurchase", peer.wires.empty())
                proofs.append({"failure": failure, "attempts": before, "root": o.rows("SELECT max_requests,reserved_requests FROM root_budgets")})
    return {"original_sha": "329ca7c487414d2f54ddd98ff4727446ed2446cd", "cuts": proofs}
