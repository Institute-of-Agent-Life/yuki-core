"""A later explicit approval, never a model/tool/quote, authorizes own erasure."""

import json
import uuid
from tests.harness import forget_mentions
from tests.harness.compact import Owner


def run(ctx):
    o = Owner(ctx, "forgetme", 22)
    outsider = str(uuid.uuid4())
    canary = "private-source-" + str(uuid.uuid4())

    def record(key, text, user=None, extra=None):
        parts = [{"type": "text", "text": text}]
        if extra:
            parts.append(extra)
        return o.op("ingress", "record", json.dumps({
            "source": key, "account": (user or o.user)["account"], "bot_stage": o.bot["assignment"],
            "observed": 200, "occurred": 200, "kind": "message", "segments": parts,
        }), "--accept")

    with o.svc.running():
        o.op("person", "create", outsider)
        other = o.op("account", "open", "qq", "compact", "900", 1, "--person", outsider, "--start", 1)
        original = o.human(canary)
        o.op("privacy", "owner", "sleeping", "true")
        o.op("privacy", "acquire", "sleeping", "cached-preview", original)
        o.op("privacy", "owner", "sleeping", "false")
        record("inline", "/ai forgetme 确认 1")
        ctx.equal("inline arguments cannot preview or delete", o.rows("SELECT * FROM own_erasure_previews"), [])
        preview = record("preview", "/ai forgetme")
        n = preview["forgetme"]["number"]
        ctx.equal("preview returns only its own stable request number", preview["forgetme"], {"state": "preview", "number": preview["event"]})
        ctx.equal("redelivery cannot mint another approval", record("preview", "/ai forgetme")["event"], n)
        ctx.check("preview keeps the live source", canary in o.rows("SELECT envelope FROM events WHERE id=?", original)[0][0])
        record("bad-number", "确认 " + str(n + 1))
        record("other-actor", "确认 " + str(n), other)
        record("quote", "", extra={"type": "reply", "native_id": "missing", "snapshot": {"text": "确认 " + str(n)}})
        ctx.equal("no deletion for a wrong id another actor or a quote", o.rows("SELECT * FROM forgotten_people"), [])
        done = record("confirm", "确认 " + str(n))
        ctx.equal("same actor confirms in a later event", done["forgetme"], {"state": "revoked"})
        report = o.op("privacy", "forget-status", f"self-forget:{n}")
        ctx.equal("offline owner remains an outstanding obligation", report["owners_pending"], ["sleeping"])
        ctx.check("only the original requester is disabled", o.rows("SELECT enabled FROM persons WHERE id=?", o.actor) == [(0,)]
                  and o.rows("SELECT enabled FROM persons WHERE id=?", outsider) == [(1,)])
        ctx.equal("the confirmation does not create a post-erasure send", o.rows(
            "SELECT count(*) FROM operations o JOIN executions x ON x.id=o.namespace WHERE x.source=? AND o.target='send'", done["event"]), [(0,)])
        ctx.equal("consumed preview does not remain live", o.rows("SELECT * FROM own_erasure_previews"), [])
    with o.svc.running():
        ctx.equal("source body remains revoked after restart", o.rows(
            "SELECT count(*) FROM events WHERE instr(envelope,?)>0", canary), [(0,)])
        ctx.equal("one durable deletion receipt survives restart",
                  o.op("privacy", "forget-status", f"self-forget:{n}")["watermark"], report["watermark"])
        o.op("privacy", "owner", "sleeping", "true")
        o.svc.command("operator", "privacy", "read", "sleeping", "cached-preview", str(original), accepted=False)
        o.svc.command("operator", "privacy", "acquire", "sleeping", "late-preview", str(original), accepted=False)
        ctx.equal("late attempt cannot read an erased event", o.rows(
            "SELECT count(*) FROM events e WHERE id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)", original), [(0,)])
    ctx.write("offline-owner-obligations.json", {"pending": report["owners_pending"]})
    ctx.write("late-callback-denials.json", {"revoked_event": original, "watermark": report["watermark"]})
    ctx.write("forgotten-mentions.json", forget_mentions.exercise(ctx))
    return report
