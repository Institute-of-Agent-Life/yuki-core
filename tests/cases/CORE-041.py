"""Stopped snapshot identity, evidence closure, replay and rollback."""
from tests.harness.handoff import Snapshot


def run(ctx):
    s = Snapshot(ctx)
    s.run(ok=False, digest="0" * 64)
    original = s.run()
    ctx.equal("observed Alembic revision is the import authority", original["revision"], "0187")
    ctx.equal("preserve original event time", s.item("chat_events", 1)[1]["occurred_at"], "2025-11-01T00:11:22Z")
    ctx.equal("the unavailable reply reference stays separate", s.item("chat_events", 3)[0], "orphan_reply")
    ctx.equal("an invalidated supporting event hides the derived fact", s.item("memory_facts", 2), ("orphan_evidence", None))
    ctx.equal("kept facts and episodes stay identifiable", [s.item("memory_facts", n)[1]["kind"] for n in (1, 3)], ["episode", "fact"])
    ctx.equal("a known skill version survives as history", s.item("skill_versions", 9)[1]["version"], 2)
    ctx.equal("pending distillation has no queue authority", s.item("memory_distill_pending", 1)[0], "not_queued")
    ctx.check("obsolete work never becomes executable", not set(original["rows"]).intersection(
        {"memory_jobs", "memory_rebuild_runs", "legacy_group_scores"}))
    again = s.run(forgotten=False)
    ctx.check("reimport cannot resurrect an erased owner", again["replayed"] and again["rows"] == original["rows"]
              and not s.rows("SELECT 1 FROM history WHERE payload LIKE '%private-canary%' OR payload LIKE '%forgotten-account%'"))
    s.run(ok=False, watermark=6)
    s.extend("UPDATE account_assignments SET account_id='absent' WHERE id='x';")
    s.run(ok=False, watermark=8)
    ctx.equal("a broken identity map rolls back downstream rows", s.rows("SELECT watermark FROM source_import"), [(7,)])
    ctx.write("schema-0187-reconciliation.json", original)
    return {"first": original, "second": again}
