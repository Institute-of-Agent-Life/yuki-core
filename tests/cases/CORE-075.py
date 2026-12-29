"""Exercise the original-author proof and item-level staging boundaries."""

import json
from tests.harness.compact import Owner


def run(ctx):
    o = Owner(ctx, "distill", 22)
    with o.svc.running():
        words = "我一直偏好在早上喝茶"
        event = o.human(words)
        ex = o.op("ingress", "claim", event)["execution"]
        o.op("model", "root", ex, 20, 100000)
        episode = {
            "action": "add", "subject": {"kind": "person", "person": o.actor},
            "fact_key": "morning", "body": "今天记下了一条长期习惯",
            "metadata": {"kind": "episode", "importance": 3},
            "evidence": [{"kind": "event", "id": event, "quote": words}],
        }
        created = o.op("memory", "edit", ex, o.actor, "source-episode", json.dumps(episode))
        number, = o.rows("SELECT number FROM memory_distill_pending WHERE id=?", created["fact"])[0]
        candidate = {"kind": "preference", "subject": "person_1", "importance": 4,
                     "content": "本人习惯早上喝茶", "evidence": ["event_1"]}

        def review(n, proposal=None, apply=None, ok=True):
            args = ["operator", "memory", "distill", ex, o.actor, str(n)]
            if proposal is not None:
                args += ["--proposal", json.dumps(proposal)]
            if apply:
                args += ["--apply", apply]
            return o.svc.command(*args, accepted=ok)

        for changes in ({"subject": "person_2"}, {"evidence": ["event_99"]},
                        {"evidence": []}, {"kind": "episode"}, {"importance": 10},
                        {"this_group_only": True}, {"updates": number}, {"ignored": 1}):
            review(number, candidate | changes, ok=False)
        review(number, ok=False)
        plan = review(number, candidate)
        ctx.equal("review without apply keeps the ledger unchanged", o.rows("SELECT count(*) FROM memory_facts"), [(1,)])
        ctx.equal("episode yields a single proposed action", (plan["action"], plan["applied"]), ("add", False))
        review(number, candidate | {"content": "另一种意思"}, plan["review"], ok=False)
        accepted = review(number, candidate, plan["review"])
        new_id = accepted["result"]["fact"]
        fact = o.rows("SELECT number FROM memory_facts WHERE id=?", new_id)[0][0]
        ctx.equal("new fact retains the speaker and original message", o.rows(
            "SELECT author,event,quote FROM memory_evidence WHERE fact=?", new_id), [(o.actor, event, words)])
        ctx.equal("replay does not duplicate an applied proposal", review(number, candidate, plan["review"])["action"], "duplicate")
        ctx.equal("the completed revision leaves the pending view", o.rows("SELECT number FROM memory_distill_pending"), [])
        old_review = review(fact)
        revised = candidate | {"updates": fact, "content": "本人长期习惯早上喝茶"}
        change = review(number, revised)
        review(number, revised, change["review"])
        review(fact, apply=old_review["review"], ok=False)
        ctx.equal("a stale reviewer cannot retract a newer revision", o.rows(
            "SELECT status,revision FROM memory_facts WHERE id=?", new_id), [("active", 2)])
        current_review = review(fact)
        review(fact, apply=current_review["review"])
        ctx.equal("per-item quality review cannot touch the original episode", o.rows(
            "SELECT status FROM memory_facts WHERE id IN(?,?) ORDER BY number", created["fact"], new_id), [("active",), ("retracted",)])
        ctx.equal("input validation and retries never start model purchases", o.rows("SELECT count(*) FROM model_attempts"), [(0,)])
    ctx.write("reviewed-quality-plan.json", {"stale": old_review, "applied": current_review})
    ctx.write("schema-retry-bounds.json", {"mode": "operator", "model_attempts": 0})
    return {"dry_run": plan, "created": accepted, "corrected": change}
