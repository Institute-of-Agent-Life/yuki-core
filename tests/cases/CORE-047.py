"""Regression checks for blocking release decisions. No real candidate is authorized here."""
import hashlib
import json

from bench.release_decision import OWNERS, UPSTREAM, evaluate, gaps, review


def run(ctx):
    candidate = dict(CORE="a"*40, EXT="b"*40, DESK="c"*40)
    index = ctx.working / "index.json"
    data = dict(upstream=UPSTREAM, candidate=candidate, results={}, collection={}, budget={})
    expected = {"T0144": dict(owner="CORE-047", expected="passed", native_agent="codex")}
    data["results"]["T0144"] = dict(candidate=candidate, upstream=UPSTREAM, owner="CORE-047", status="passed")
    ctx.equal("native status alone cannot close a case", len(list(gaps(expected, data, candidate))), 1)
    ctx.rejects("desktop drift blocks the tuple", ValueError,
                lambda: list(review(index, data, dict(candidate, DESK="e"*40), dict)))
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    data["reviews"] = {}
    ctx.equal("missing reviews retain owners", {r["id"]: r["owner"] for r in review(index, data, candidate, dict)},
              OWNERS)
    for kind, owner in OWNERS.items():
        path = ctx.working / (kind + ".json")
        raw = json.dumps(dict(kind=kind, owner=owner, upstream=UPSTREAM, candidate=candidate,
                              scope_sha256=digest, observations=["fixture"], unresolved=[], status="passed")).encode()
        path.write_bytes(raw)
        data["reviews"][kind] = dict(file=path.name, sha256=hashlib.sha256(raw).hexdigest())
    ctx.equal("consistent synthetic reviews bind to one index", list(review(index, data, candidate, dict)), [])
    data["budget"]["continuous"] = False
    ctx.equal("budget change invalidates every review", len(list(review(index, data, candidate, dict))), len(OWNERS))
    path.write_bytes(b"{}")
    ctx.rejects("mutated receipt rejected", ValueError, lambda: list(review(index, data, candidate, dict)))
    index.write_text(json.dumps(dict(upstream=UPSTREAM, candidate=candidate, results={}, collection={}, budget={})))
    rejected = evaluate(index, candidate)
    missing = rejected["missing"]
    ctx.check("empty candidate has no switch recommendation", not rejected["switch_recommended"])
    ctx.equal("each ledger item remains assigned", len(missing), 7912 + len(OWNERS) + 1)
    ctx.equal("native definitions stay separate", sum(bool(item.get("native_agent")) for item in missing), 21)
    ctx.write("full-feature-verdict.json", rejected)
    ctx.write("public-feature-results.json", {"switch_recommended": False, "fixture": True,
                                               "pending_items": 7912})
    return {"switch_recommended": False, "deployed": False, "reason": "fixture only"}
