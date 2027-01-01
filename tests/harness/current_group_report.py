"""Original event -> paid save_memory -> persisted group claim and scoped reader."""

import hashlib
import json
from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.harness.group_attribution import provenance
from tests.peers.chat.recorder import Recorder


def run(ctx):
    path = ctx.root / "fixtures/memory/v4-current-group-report.json"
    oracle = json.loads(path.read_bytes())
    owner = Owner(ctx, "current-group", 54)
    results = {}
    numbers = []
    original_events = []
    first_effect = None
    space = None
    with Recorder() as model:
        owner.config(model)
        with owner.svc.running():
            for name, group, ref, scope in [
                ("group", "3001", "current_group", "group"),
                ("same", "3001", "current_group", "group"),
                ("conflict", "3001", "current_group", "group"),
                ("private", None, "current_group", "group"),
                ("wrong_scope", "3001", "current_group", "person"),
                ("speaker_as_group", "3001", "current_speaker", "group"),
            ]:
                text = (
                    "本群每周三讨论音乐" if name == "conflict" else "本群每周三讨论摄影"
                )
                event = owner.human(text, group)
                _, q = owner.wire(model)
                if space is None:
                    space = outcome.space(owner, event)
                # The v4 subject reference becomes the ID it named: the group's space_id, or the
                # speaker's person_id; a person scope names the group as a person.
                named = space if ref == "current_group" else owner.actor
                args = {
                    "target": {"space_id" if scope == "group" else "person_id": named},
                    "content": text,
                    "quote": text,
                }
                reply(q, calls=[call("record", "save_memory", args)])
                wire, q = owner.wire(model)
                answer = json.loads(
                    next(
                        m["content"]
                        for m in wire["messages"]
                        if m.get("tool_call_id") == "record"
                    )
                )
                want = oracle["cases"][name]
                ctx.equal(
                    name + " original mutation decision",
                    outcome.settled(owner, "record", answer) == "confirmed",
                    want["ok"],
                )
                if want["ok"]:
                    number = answer["fact_id"]
                    numbers.append(number)
                    original_events.append(event)
                    if first_effect is None:
                        first_effect = (
                            owner.rows(
                                "SELECT id FROM executions WHERE source=?", event
                            )[0][0],
                            answer,
                        )
                    reply(
                        q,
                        calls=[
                            call(
                                "read",
                                "search_memory",
                                {"fact_id": number},
                            )
                        ],
                    )
                    wire, q = owner.wire(model)
                    (shown,) = json.loads(
                        next(
                            m["content"]
                            for m in wire["messages"]
                            if m.get("tool_call_id") == "read"
                        )
                    )["memories"]
                    # The model's row leaves the provenance out, as upstream's does.
                    fact = provenance(owner, "read", shown["fact_id"])
                    evidence = owner.rows(
                        "SELECT e.relation,e.event,e.author FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE f.number=?",
                        number,
                    )
                    ctx.equal(
                        name + " binds original event and human author",
                        evidence,
                        [("group_statement", event, owner.actor)],
                    )
                    got = {
                        "ok": True,
                        "operation": "create",
                        "reason": answer["reason_code"],
                        "actual_scope": fact["kind"],
                        "person_bound": fact.get("person") is not None,
                        "space_bound": fact.get("space") is not None,
                        "authority": fact["authority"],
                        "source_type": fact["source_type"],
                        "evidence": [evidence[0][0]],
                    }
                    ctx.equal(
                        name + " matches fixed v4 claim and provenance", got, want
                    )
                    results[name] = got
                else:
                    results[name] = {
                        "ok": False,
                        "rust_error": answer.get("error"),
                        "original_reason": want["reason"],
                    }
                reply(q, "")
                owner.finished(event)
            ctx.equal(
                "same-key statements create independent facts", len(set(numbers)), 3
            )
            ctx.equal(
                "refused calls create no facts",
                owner.rows("SELECT count(*) FROM memory_facts"),
                [(3,)],
            )
            event = owner.human("另一群的消息", "4001")
            _, q = owner.wire(model)
            forged = dict(
                args,
                target={"space_id": outcome.space(owner, event)},
                evidence=original_events[0],
            )
            reply(q, calls=[call("foreign-source", "save_memory", forged)])
            wire, q = owner.wire(model)
            foreign = json.loads(
                next(
                    m["content"]
                    for m in wire["messages"]
                    if m.get("tool_call_id") == "foreign-source"
                )
            )
            ctx.equal(
                "a source from another group cannot anchor the claim",
                outcome.state(foreign),
                "failed",
            )
            reply(q, "")
            owner.finished(event)
        with owner.svc.running():
            ctx.equal(
                "source, relation and group scope survive cold open",
                owner.rows(
                    "SELECT count(*) FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE f.kind='group' AND e.relation='group_statement' AND f.person IS NULL AND e.quote IS NOT NULL"
                ),
                [(3,)],
            )
            execution, original = first_effect
            cold = owner.op(
                "effect", "read", execution, outcome.effect(owner, execution, "record"), owner.actor
            )
            ctx.equal(
                "original group receipt is readable after restart",
                outcome.data(cold["result"]),
                original,
            )
            owner.op(
                "privacy",
                "erase",
                "forget-group-statement",
                owner.actor,
                json.dumps([original_events[0]]),
            )
            ctx.equal(
                "forgetting the statement clears its body and quote",
                owner.rows(
                    "SELECT f.status,v.body,e.quote FROM memory_facts f JOIN memory_versions v ON v.fact=f.id JOIN memory_evidence e ON e.fact=f.id WHERE f.number=?",
                    numbers[0],
                ),
                [("erased", None, None)],
            )
    return {
        "oracle_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "source_commit": oracle["source_commit"],
        "cases": results,
    }
