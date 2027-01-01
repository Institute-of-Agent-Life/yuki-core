"""Exercise EXT-029 over installed SDK stdio, with independent model and provider wires."""

import json
import sys
import uuid
from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.harness.json_file import read_json
from tests.harness.terminal_work import Peer
from tests.peers.chat.recorder import Recorder


def install(ctx, name, tool, peer, sdk, endpoint):
    args = [
        str(ctx.root / "tests/peers/terminal/consumer.py"),
        str(peer.folder),
        str(sdk),
    ]
    return f'''
[[plugins]]
id="{name}"
namespace="{name}"
program={json.dumps(sys.executable)}
args={json.dumps(args)}
grants=["tool.call","forget.owner","search.external"]
[plugins.external_search]
tool="{tool}"
provider="tavily"
purpose="web_search"
endpoint={json.dumps(endpoint)}
[[plugins.tools]]
name="{tool}"
description="Fixture search"
cacheable=false
parallel_read=false
code_direct=false
schema={{type="object",required=["query"],properties={{query={{type="string"}}}},additionalProperties=false}}
'''


def search_readiness(ctx, owner, model, provider, folder):
    permissions = {"search.external", "tool.call", "forget.owner"}

    def offered(prompt):
        event = owner.human(prompt)
        wire, response = owner.wire(model)
        return event, {t["function"]["name"] for t in wire["tools"]}, response

    def refused(event, response, label):
        reply(response, calls=[call("search", "tavily_search", {"query": label})])
        wire, response = owner.wire(model)
        result = json.loads(
            next(
                m["content"]
                for m in wire["messages"]
                if m.get("tool_call_id") == "search"
            )
        )
        ctx.equal(label, outcome.state(result), "failed")
        reply(response, "")
        owner.finished(event)
        return result

    def approve(selected):
        state = owner.op("control", "read", "plugin.get", '{"plugin_id":"search"}')
        body = {
            "plugin_id": "search",
            "expected_revision": state["revision"],
            "request_id": str(uuid.uuid4()),
            "permissions": sorted(selected),
        }
        owner.op("control", "write", "plugin.approve", json.dumps(body))
        owner.op("host", "enable", "search", "true")

    owner.until(lambda: (folder / "pre-handshake.json").is_file())
    ev, tools, q = offered("before search handshake")
    ctx.check(
        "new view excludes offline and online external search",
        "tavily_search" not in tools and "other_search" not in tools,
    )
    (folder / "withhold-handshake").unlink()
    owner.op("host", "restart", "search")
    refused(ev, q, "handshake cannot widen the original model view")

    ev, tools, q = offered("before disconnect")
    ctx.check("ready external search remains retired", "tavily_search" not in tools)
    owner.op("host", "enable", "search", "false")
    error = refused(ev, q, "disconnect after pinning prevents dispatch")
    ctx.equal(
        "unavailable original peer has an explicit reason",
        error.get("error"),
        "tool_not_declared",
    )
    owner.op("host", "enable", "search", "true")

    ev, tools, q = offered("before revocation")
    ctx.check("restored external search remains retired", "tavily_search" not in tools)
    approve(permissions - {"forget.owner"})
    refused(ev, q, "frozen view never grants a newly revoked dispatch")
    for missing in ("forget.owner", "tool.call", "search.external"):
        if missing != "forget.owner":
            approve(permissions - {missing})
        ev, tools, q = offered("missing " + missing)
        ctx.check(
            "partial approval omits search without " + missing,
            "tavily_search" not in tools and "other_search" not in tools,
        )
        reply(q, "")
        owner.finished(ev)
    ctx.equal(
        "unavailable search makes no provider requests", len(provider.header_shapes), 0
    )
    ctx.equal(
        "unavailable search makes no paid attempts",
        owner.rows(
            "SELECT count(*) FROM model_attempts WHERE logical LIKE 'external-search:%'"
        ),
        [(0,)],
    )
    approve(permissions)
    return {
        "new_views_without_all_grants": len(permissions),
        "physical_http": 0,
        "frozen_view_extended_after_handshake": False,
        "original_disconnect": error["error"],
    }


def exercise(ctx, sdk, profile="ci"):
    owner = Owner(ctx, "search-owner", 54, profile)
    plugin = Peer(owner, ctx.working / "external-search-peer")
    foreign = Peer(owner, ctx.working / "other-search-peer")
    receipts = {}
    paid = {"provider": "tavily", "purpose": "web_search"}
    with (
        Recorder() as model,
        Recorder("/v1/responses") as native,
        Recorder("/search") as provider,
    ):
        cfg = f"""
[search]
mode="both"
strategy="bridge"
connection_id="native-fixture"
credential_namespace="native-fixture"
[search.connection]
protocol="openai_responses"
endpoint={json.dumps(native.url)}
model="fixture"
name="Native"
merge_ms=0
max_output=128
root_slots=8
max_input_units=4000000
native_web_search=true
"""
        cfg += install(ctx, "search", "tavily_search", plugin, sdk, provider.url)
        cfg += install(ctx, "other", "other_search", foreign, sdk, provider.url)
        owner.config(model, cfg)
        conf = owner.svc.data / "yuki.toml"

        def ready(p, old=None):
            owner.until(
                lambda: (p.folder / "ready.json").is_file()
                and read_json(p.folder / "ready.json")["pid"] != old
            )

        def retired(query):
            event = owner.human(query)
            wire, response = owner.wire(model)
            ctx.check("no external search in the original model wire",
                      not any(t["function"]["name"] in ("tavily_search", "other_search")
                              for t in wire["tools"]))
            reply(response, calls=[call("external", "tavily_search", {"query": query})])
            wire, response = owner.wire(model)
            result = json.loads(next(m["content"] for m in wire["messages"]
                                      if m.get("tool_call_id") == "external"))
            ctx.equal("retired search fails before provider dispatch", result.get("error"), "tool_not_declared")
            reply(response, "")
            owner.finished(event)
            return owner.rows("SELECT m.root FROM executions x JOIN budget_members m "
                              "ON m.execution=x.id WHERE x.source=?", event)[0][0]

        # An installed peer can be unavailable while the rest of Main is ready.
        hold = plugin.folder / "withhold-handshake"
        hold.write_text("offline", encoding="utf-8")
        with owner.svc.running():
            ready(foreign)
            receipts["readiness"] = search_readiness(
                ctx, owner, model, provider, plugin.folder
            )
            ev = owner.human("native only")
            _, q = owner.wire(model)
            reply(q, calls=[call("native", "web_search", {"query": "no fallback"})])
            _, nq = native.receive()
            nq.put(({"error": "unavailable"}, 0, 503))
            wire, q = owner.wire(model)
            ctx.check(
                "native refusal reaches the original model",
                any(m.get("tool_call_id") == "native" for m in wire["messages"]),
            )
            reply(q, "")
            owner.finished(ev)
            ctx.equal(
                "native failure sends zero external HTTP requests",
                len(provider.header_shapes),
                0,
            )
            receipts["native_failure"] = {
                "native_http": len(native.header_shapes),
                "external_http": 0,
            }

            h = {"handle": str(uuid.uuid4())}
            args = {**h, **paid}
            for scenario in ("success", "rate_limit", "lost_response", "disconnect"):
                root = retired(scenario)
                before = owner.rows("SELECT reserved_requests FROM root_budgets WHERE root=?", root)
                foreign.rpc("search.begin", args, False)
                plugin.rpc("search.begin", {**args, "purpose": "other"}, False)
                plugin.rpc("search.begin", {**args, "handle": "guessed"}, False)
                plugin.rpc("search.begin", args, False)
                ctx.equal("retirement blocks the first permit", owner.rows(
                    "SELECT count(*) FROM main_origins WHERE ref LIKE 'external-search:%'"), [(0,)])
                plugin.rpc("search.begin", args, False)
                ctx.equal("repetition never creates a model attempt", owner.rows(
                    "SELECT count(*) FROM model_attempts WHERE logical LIKE 'external-search:%'"), [(0,)])
                ctx.equal("no slot charged for retired external search",
                          owner.rows("SELECT reserved_requests FROM root_budgets WHERE root=?", root), before)
                foreign.rpc("search.status", h, False)
                ctx.equal("peer never receives a query", list(plugin.folder.glob("call-*.json")), [])
                if scenario == "disconnect":
                    break
                record = {**h, "attempt": str(uuid.uuid4()), "outcome": "unknown"}
                plugin.rpc("search.finish", {**record, "attempt": "other"}, False)
                plugin.rpc("search.finish", record, False)
                plugin.rpc("search.finish", record, False)
                ctx.equal("duplicate completion cannot insert a physical receipt", owner.rows(
                    "SELECT count(*) FROM model_attempts WHERE logical LIKE 'external-search:%'"), [(0,)])
                plugin.rpc("search.finish", {**record, "outcome": "response", "status": 200,
                                             "response_sha256": "a"*64}, False)
                ctx.equal("no external cost or response in ledger", owner.rows(
                    "SELECT count(*) FROM model_requests WHERE id LIKE 'external-search:%'"), [(0,)])
                ctx.equal("no outer reply can claim provider success", owner.rows(
                    "SELECT count(*) FROM host_calls WHERE plugin IN ('search','other') AND method='tool.call'"),
                    [(0,)])
                plugin.rpc("search.begin", args, False)
                ctx.equal("denied attempt cannot be dispatched again", len(provider.header_shapes), 0)
                usage = owner.op("model", "usage", root)["physical_receipts"]
                ctx.check("root billing has no external attempt",
                          all(r.get("provider") != "tavily" for r in usage))
                ctx.equal("retired search creates no paid child", owner.rows(
                    "SELECT count(*) FROM executions WHERE origin LIKE 'external-search:%'"), [(0,)])
                receipts[scenario] = {"external_http": 0, "reserved": 0}

            previous = [read_json(p.folder / "ready.json")["pid"] for p in (plugin, foreign)]
        with owner.svc.running():
            ready(plugin, previous[0])
            ready(foreign, previous[1])
            plugin.rpc("search.status", h, False)
            ctx.equal("cold restart grants no fabricated receipt", owner.rows(
                "SELECT count(*) FROM model_attempts WHERE logical LIKE 'external-search:%'"), [(0,)])
            plugin.rpc("search.begin", args, False)
            ctx.equal("duplicate begin after restart cannot send again", list(plugin.folder.glob("call-*.json")), [])
            ctx.equal("observed provider requests after cold restart", len(provider.header_shapes), 0)
            ctx.equal("no disconnected paid child exists", owner.rows(
                "SELECT count(*) FROM executions WHERE origin LIKE 'external-search:%'"), [(0,)])
            plugin.rpc("tool.status", h, False)
            ctx.equal("generic tool reader returns no provider payload", owner.rows(
                "SELECT count(*) FROM host_calls WHERE handle=?", h["handle"]), [(0,)])
            for method in ("search.status", "tool.status"):
                foreign.rpc(method, h, False)
            foreign.rpc("search.begin", args, False)
            receipts["disconnect"] = {"external_http": 0}

        # A fresh execution after a mode change cannot select the installed paid tool.
        conf.write_text(conf.read_text().replace('mode="both"', 'mode="native"'))
        with owner.svc.running():
            ev = owner.human("deployment removed external search")
            wire, q = owner.wire(model)
            ctx.check(
                "native-only deployment excludes paid external tools",
                not any(
                    t["function"]["name"] in ("tavily_search", "other_search")
                    for t in wire["tools"]
                ),
            )
            reply(q, "")
            owner.finished(ev)
        conf.write_text(
            conf.read_text()
            .replace('mode="native"', 'mode="tavily"')
            .replace("root_slots=8", "root_slots=1")
        )
        with owner.svc.running():
            owner.until(
                lambda: owner.rows(
                    "SELECT online FROM host_installations WHERE plugin='search'"
                )
                == [(1,)]
            )
            ev = owner.human("exhausted original root")
            wire, response = owner.wire(model)
            ctx.check("no external search in the original model wire",
                      not any(t["function"]["name"] in ("tavily_search", "other_search")
                              for t in wire["tools"]))
            reply(response, "")
            owner.finished(ev)
            plugin.rpc("search.begin", {**h, **paid}, False)
            plugin.rpc("search.status", h, False)
            ctx.equal(
                "budget denial rolls back the entire provider admission",
                owner.rows(
                    "SELECT count(*) FROM main_origins WHERE ref=?",
                    "external-search:" + h["handle"],
                ),
                [(0,)],
            )
            ctx.equal(
                "exhaustion creates no physical request", len(provider.header_shapes), 0
            )
            receipts["exhausted"] = {"reserved": 0, "new_http": 0}
        report = {
            "methods": ["search.begin", "search.finish", "search.status"],
            "physical_http": len(provider.header_shapes),
            "paid_calls": 0,
            "cases": receipts,
        }
        ctx.write("external-search-ledger.json", report)
        return report
