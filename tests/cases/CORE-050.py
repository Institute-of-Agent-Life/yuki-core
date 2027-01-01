"""Exercise installed auxiliary routes through the Rust host and physical HTTP."""

import base64
import uuid
import hashlib
import json
import subprocess
import sys
from tests.harness.json_file import read_json
import time
import io
import wave
import importlib.util
import os
import queue
from pathlib import Path
from types import SimpleNamespace
from tests.harness.compact import Owner, reply, call
from tests.harness.crash import kill_writer
from concurrent.futures import ThreadPoolExecutor
from tests.peers.chat.recorder import Recorder
from tests.harness import main_audio, memory_routes, night_commands
from tests.harness.cargo_target import cargo_binary


def install(
    ctx,
    owner,
    folder,
    sdk,
    upstream,
    entry,
    plugin="aux",
    grants=True,
    tool=False,
    dialect="chat",
):
    folder.mkdir()
    text = (
        "\n[[plugins]]\nid=" + json.dumps(plugin) + "\nnamespace=" + json.dumps(plugin)
    )
    text += "\nprogram=" + json.dumps(sys.executable)
    text += "\nargs=" + json.dumps(
        [
            str(ctx.root / "tests/peers/aux-model/peer.py"),
            str(folder),
            str(sdk / "python-install"),
        ]
    )
    permissions = ["observe.metadata", "forget.owner", "llm.complete", "llm.result"] + (
        ["tool.call"] if tool else []
    )
    text += "\ngrants=" + json.dumps(permissions) + "\n"
    if grants:
        text += (
            '\n[plugins.aux_routes.jev]\npurposes=["review"]\norigins=["event","call"]\nentries='
            + json.dumps([entry])
        )
        text += "\n[plugins.aux_routes.jev.profile]\nendpoint=" + json.dumps(
            upstream.url
        )
        text += "\nprotocol=" + json.dumps(dialect)
        text += '\nmodel="aux-fixture"\nname="Jev"\nmerge_ms=0\nroot_slots=2\nmax_input_units=100000\nmax_output=128\n'
    if tool:
        text += (
            "\n[[plugins.tools]]\nname="
            + json.dumps(plugin)
            + '\ndescription="Auxiliary scoped review"\ncacheable=false\nparallel_read=false\ncode_direct=false\nschema={type="object",properties={},additionalProperties=false}\n'
        )
    with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as f:
        f.write(text)


class Peer:
    def __init__(self, owner, folder):
        self.owner, self.folder, self.sequence = owner, folder, 0

    def submit(self, method, params):
        self.sequence += 1
        key = str(self.sequence)
        p = self.folder / ("job-" + key + ".tmp")
        p.write_text(json.dumps({"method": method, "params": params}), encoding="utf-8")
        p.replace(self.folder / ("job-" + key + ".json"))
        return key

    def receive(self, key, ok=True):
        p = self.folder / ("reply-job-" + key + ".json")
        self.owner.until(p.exists)
        result = read_json(p)
        if ok is not None:
            if ("result" in result) != ok:
                self.owner.ctx.write("aux-rpc-failure-" + key + ".json", result)
            self.owner.ctx.equal(
                "original auxiliary RPC " + key + " accepted", "result" in result, ok
            )
        return result.get("result", result)

    def call(self, method, params, ok=True):
        return self.receive(self.submit(method, params), ok)


def event(owner, source, text="original review event"):
    return owner.op(
        "ingress",
        "record",
        json.dumps(
            {
                "source": source,
                "account": owner.user["account"],
                "bot_stage": owner.bot["assignment"],
                "kind": "message",
                "observed": 20,
                "occurred": 20,
                "segments": [{"type": "text", "text": text}],
            }
        ),
    )["event"]


def run(ctx):
    # Persist phase boundaries before starting potentially slow operations. A job
    # killed by the outer deadline can still identify its last unfinished case.
    timings = []
    def start(name):
        timings.append({"name": name, "state": "running"})
        ctx.write("aux-phase-timings.json", timings)
        return time.monotonic()

    def finish(started, state):
        timings[-1].update(state=state, seconds=round(time.monotonic() - started, 3))
        ctx.write("aux-phase-timings.json", timings)

    def measured(name, fn, *args):
        started = start(name)
        try:
            value = fn(*args)
        except Exception:
            finish(started, "failed")
            raise
        finish(started, "passed")
        return value

    started = start("sdk")
    sdk = ctx.working / "sdk"
    built = subprocess.run(
        [
            sys.executable,
            str(ctx.root / "ci/publish-contract.py"),
            "build",
            "--out",
            str(ctx.output / "sdk-distributions"),
            "--verify-work",
            str(sdk),
        ],
        capture_output=True,
        text=True,
    )
    if built.returncode:
        ctx.write("sdk-failure.json", {"stderr": built.stderr})
    ctx.equal("both packaged SDKs negotiate auxiliary methods", built.returncode, 0)
    finish(started, "passed")
    started = start("normal")
    owner = Owner(ctx, "aux-normal", 29)
    with owner.svc.running():
        entry = owner.op(
            "entry", "private", owner.user["assignment"], owner.bot["assignment"]
        )["entry"]
    folder = ctx.working / "peer"
    with Recorder() as upstream:
        install(ctx, owner, folder, sdk, upstream, entry)
        with owner.svc.running():
            owner.until((folder / "ready.json").exists)
            src = event(owner, "jev-source")
            owner.until((folder / ("event-" + str(src) + ".json")).exists)
            peer = Peer(owner, folder)
            params = {
                "origin": {"event": src},
                "call_id": "review-1",
                "route": "jev",
                "purpose": "review",
                "text": "review the original event",
            }
            first = peer.submit("llm.complete", params)
            raw, q = upstream.receive()
            ctx.equal(
                "actual configured model", json.loads(raw)["model"], "aux-fixture"
            )
            repeated = peer.call("llm.complete", params)
            ctx.equal(
                "concurrent original request remains dispatched",
                repeated["state"],
                "dispatched",
            )
            q.put(
                (
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "accepted review",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 3,
                            "completion_tokens": 2,
                            "total_tokens": 5,
                        },
                    },
                    0,
                )
            )
            done = peer.receive(first)
            ctx.equal(
                "same logical request across concurrent callbacks",
                repeated["logical"],
                done["logical"],
            )
            ctx.equal("original physical response saved", done["state"], "response")
            ctx.equal(
                "available usage stays with original receipt", done["usage"]["input"], 3
            )
            ctx.equal(
                "one actual model attempt",
                owner.rows("SELECT count(*) FROM model_attempts"),
                [(1,)],
            )
            ctx.equal(
                "review does not promote the human event",
                owner.rows("SELECT count(*) FROM accepted_sources"),
                [(0,)],
            )
            page = peer.call("llm.result", {"request": done["request"], "limit": 7})
            content = bytearray(base64.b64decode(page["bytes"]))
            while page["next_offset"] is not None:
                page = peer.call(
                    "llm.result",
                    {
                        "request": done["request"],
                        "offset": page["next_offset"],
                        "limit": 7,
                    },
                )
                content.extend(base64.b64decode(page["bytes"]))
            ctx.equal(
                "original response pages retain content",
                json.loads(content)["content"],
                "accepted review",
            )
            ctx.equal(
                "original response pages retain hash",
                hashlib.sha256(content).hexdigest(),
                page["sha256"],
            )
            for field, value in [
                ("route", "forbidden"),
                ("purpose", "unapproved"),
                ("text", "changed body"),
            ]:
                peer.call("llm.complete", {**params, field: value}, False)
            peer.call("llm.complete", {**params, "profile": "forged"}, False)
            ctx.equal(
                "denied requests reserve no new slot",
                owner.rows("SELECT reserved_requests FROM root_budgets"),
                [(1,)],
            )
            ctx.check("denied requests issue no HTTP", upstream.wires.empty())
    finish(started, "passed")
    proofs = {
        "original": done,
        "page_sha256": page["sha256"],
        "consumer": "installed SDK fixture",
        "physical_attempts": 1,
        "cuts": measured("cuts", cuts, ctx, sdk),
        "failures": measured("failures", failures, ctx, sdk),
        "parent": measured("parent", parent_call, ctx, sdk),
        "segment": measured("segment", parent_call, ctx, sdk, True),
        "wires": measured("wires", protocols, ctx, sdk),
        "jev": measured("jev", jev_wire, ctx, sdk),
        "media": measured("media", media_input, ctx, sdk),
        "main_audio": measured("main_audio", main_audio.run, ctx, sdk, install, Peer),
        "changed_profile": measured("changed_profile", changed_profile, ctx, sdk),
        "night_commands": measured("night_commands", night_commands.run, ctx, sdk),
        "memory_routes": measured("memory_routes", memory_routes.run, ctx, sdk,
                                  SimpleNamespace(install=install, Peer=Peer, event=event)),
        "reflection_budget": measured("reflection_budget", reflection_budget, ctx, sdk),
    }
    proofs["binary_sha256"] = hashlib.sha256(
        (
            cargo_binary(ctx.root)
        ).read_bytes()
    ).hexdigest()
    proofs["host_idl_sha256"] = hashlib.sha256(
        (ctx.root / "sdk/rust/src/host-preview.json").read_bytes()
    ).hexdigest()
    proofs["aux_schema_sha256"] = hashlib.sha256(
        (ctx.root / "protocol/plugin/aux-model/methods.json").read_bytes()
    ).hexdigest()
    proofs["negotiated_aux_methods"] = sorted(
        m
        for m in json.loads((folder / "ready.json").read_bytes())["methods"]
        if m.startswith("llm.")
    )
    ctx.equal(
        "actual SDK negotiated both auxiliary methods",
        proofs["negotiated_aux_methods"],
        ["llm.complete", "llm.result"],
    )
    return proofs


def reflection_budget(ctx, sdk):
    owner = Owner(ctx, "aux-reflection-budget", 60)
    first_plugin, second_plugin = "reflect-first", "reflect-second"
    with owner.svc.running():
        source = owner.human("Original reflection budget source.")
        entry = owner.rows("SELECT entry_id FROM events WHERE id=?", source)[0][0]
    config = owner.svc.data / "yuki.toml"
    with config.open("a", encoding="utf-8") as out:
        out.write('\n[reflection_budget]\ntimezone="Asia/Shanghai"\nmax_daily_calls=1\nquiet_seconds=1\n')
    grants = ["maintenance.history.page", "maintenance.evidence", "maintenance.model.open",
              "maintenance.extract.preview", "maintenance.extract.apply"]
    peers = {}
    with Recorder() as upstream, Recorder() as main:
        owner.config(main)
        with config.open("a", encoding="utf-8") as out:
            for plugin in (first_plugin, second_plugin):
                folder = ctx.working / plugin
                folder.mkdir()
                peers[plugin] = Peer(owner, folder)
                args = [str(ctx.root / "tests/peers/aux-model/peer.py"), str(folder),
                        str(sdk / "python-install")]
                out.write(
                    '\n[[plugins]]\nid=' + json.dumps(plugin) + "\nnamespace=" + json.dumps(plugin)
                    + "\nprogram=" + json.dumps(sys.executable) + "\nargs=" + json.dumps(args)
                    + "\ngrants=" + json.dumps([*grants, "llm.complete", "llm.result", "forget.owner"])
                    + "\n[plugins.maintenance.scopes.own]\nactor=" + json.dumps(owner.actor)
                    + "\nentry=" + json.dumps(entry) + '\nmethods=' + json.dumps(grants)
                    + '\npurposes=["reflect"]\nroutes=["review"]\nwrite_subject={kind="self",visibility="private",entry='
                    + json.dumps(entry) + '}\n[plugins.aux_routes.review]\npurposes=["reflect"]\n'
                    + 'origins=["maintenance"]\nentries=' + json.dumps([entry])
                    + '\n[plugins.aux_routes.review.profile]\nendpoint=' + json.dumps(upstream.url)
                    + '\nmodel="quota-fixture"\nname="Quota fixture"\nmerge_ms=0\nroot_slots=1\n'
                    + 'max_input_units=100000\nmax_output=128\n'
                )
        params = {"scope": "own", "purpose": "reflect"}
        task = {
            "mode": "text_json",
            "schema": {"type": "object", "properties": {"actions": {"type": "array"}},
                       "required": ["actions"], "additionalProperties": False},
            "validation_retries": 0,
        }

        def online():
            owner.until(lambda: {
                plugin for plugin, in owner.rows("SELECT plugin FROM host_installations WHERE online")
            } == set(peers))

        def open_call(peer, key):
            original, = peer.call("maintenance.history.page", {**params, "event": source})["items"]
            inputs = [{"event": source, "version": original["version"], "role": "primary"}]
            origin = peer.call("maintenance.model.open",
                               {**params, "key": key, "route": "review", "sources": inputs})["origin"]
            return inputs, {"origin": origin, "call_id": key, "route": "review", "purpose": "reflect",
                            "text": "Original bounded input.", "task": task}

        first, second = peers[first_plugin], peers[second_plugin]
        with owner.svc.running():
            online()
            _, foreground = owner.wire(main)
            early = first.call("maintenance.history.page", {**params, "event": source}, False)
            ctx.equal("foreground yields a stable deferred reply",
                      early["error"]["message"], "reflection_deferred_for_foreground")
            ctx.check("foreground defers before reading, reserving or contacting the model",
                      upstream.wires.empty() and not owner.rows("SELECT id FROM host_aux_requests"))
            reply(foreground, "")
            owner.until(lambda: owner.rows("SELECT state FROM executions WHERE source=?", source)
                        == [("completed",)])
            time.sleep(1.1)
            inputs, allowed = open_call(first, "first-batch")
            _, blocked = open_call(second, "next-batch")
            busy = owner.human("Foreground during a prepared reflection.")
            _, foreground = owner.wire(main)
            pending = first.call("llm.complete", allowed, False)
            ctx.equal("a prepared reflection defers without a physical attempt",
                      pending["error"]["message"], "reflection_deferred_for_foreground")
            ctx.check("deferred prepared request did not contact the provider",
                      upstream.wires.empty() and not owner.rows(
                          "SELECT a.id FROM model_attempts a JOIN host_aux_requests q ON q.logical=a.logical"
                      ))
            reply(foreground, "")
            owner.until(lambda: owner.rows("SELECT state FROM executions WHERE source=?", busy)
                        == [("completed",)])
            time.sleep(1.1)
            first_job = first.submit("llm.complete", allowed)
            _, wire = upstream.receive()
            # The physical attempt is committed while the HTTP response is still held.
            second.call("llm.complete", blocked, False)
            ctx.check("parallel reflection shares one physical quota", upstream.wires.empty())
            wire.put(({"choices": [{"message": {"role": "assistant", "content": json.dumps({"actions": []})},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 8, "completion_tokens": 17, "total_tokens": 25}}, 0))
            paid = first.receive(first_job)
            ctx.equal("original attempt completed", paid["state"], "response")
            ctx.equal("blocked quota keeps just one physical attempt",
                      owner.rows("SELECT count(*) FROM model_attempts a JOIN host_aux_requests q ON q.logical=a.logical"), [(1,)])
        with owner.svc.running():
            online()
            original = first.call("llm.complete", allowed)
            ctx.equal("cold replay uses original paid request at full quota", original["request"], paid["request"])
            time.sleep(1.1)
            second.call("llm.complete", blocked, False)
            ctx.check("restart neither resets the daily quota nor buys a known attempt", upstream.wires.empty())
            preview = first.call("maintenance.extract.preview",
                                 {**params, "key": "first-batch", "request": paid["request"],
                                  "format": "edits", "sources": inputs})
            apply = {**params, "operation": "quota-finish", "preview": preview["preview"], "approved": []}
            busy = owner.human("Foreground before applying the paid reflection.")
            _, foreground = owner.wire(main)
            observed = first.call("llm.complete", allowed)
            ctx.equal("foreground preserves observation of the paid request", observed["request"], paid["request"])
            deferred = first.call("maintenance.extract.apply", apply, False)
            ctx.equal("foreground defers application of the paid preview",
                      deferred["error"]["message"], "reflection_deferred_for_foreground")
            reply(foreground, "")
            owner.until(lambda: owner.rows("SELECT state FROM executions WHERE source=?", busy)
                        == [("completed",)])
            time.sleep(1.1)
            applied = first.call("maintenance.extract.apply", apply)
            ctx.equal("paid reflection can settle after the daily limit", applied["applied"], [])
            from urllib.request import urlopen
            with urlopen("http://" + owner.svc.address + "/healthz", timeout=5) as response:
                public = json.load(response)
            ctx.equal("public reflection status excludes authorized history",
                      public["memory_self_reflection"], {"enabled": True, "running": True})
            detail, = [row for row in owner.op("control", "read", "health.read")
                       if row["name"] == "memory_self_reflection"]
            ctx.equal("cold replay and blocked requests preserve daily accounting",
                      (detail["calls_today"], detail["last_run_status"], detail["timezone"]),
                      (1, "completed", "Asia/Shanghai"))
            ctx.equal("only the original physical reflection receipt contributes usage",
                      detail["backlog"]["provider_requests"],
                      [{"attempt_kind": "initial", "status": "succeeded", "count": 1, "output_tokens": 17}])
            ctx.equal("cold full-quota ledger preserves the two logical requests and one physical attempt",
                      owner.rows("SELECT (SELECT count(*) FROM host_aux_requests),(SELECT count(*) FROM model_attempts a JOIN host_aux_requests q ON q.logical=a.logical)"),
                      [(2, 1)])
            attempts = owner.rows("SELECT a.id,a.logical,a.state,a.dispatched_at FROM model_attempts a JOIN host_aux_requests q ON q.logical=a.logical")
        # Give the previously reserved second request a slot in the same test database.
        config.write_text(config.read_text(encoding="utf-8").replace("max_daily_calls=1", "max_daily_calls=2"),
                          encoding="utf-8")
        with owner.svc.running():
            online()
            time.sleep(1.1)
            in_flight = second.submit("llm.complete", blocked)
            _, wire = upstream.receive()
            busy = owner.human("Foreground preempts the in-flight reflection.")
            _, foreground = owner.wire(main)
            preempted = second.receive(in_flight, False)
            ctx.equal("in-flight reflection stops before the provider replies",
                      preempted["error"]["message"], "reflection_deferred_for_foreground")
            held = owner.rows("SELECT a.id,a.state,a.ever_unknown,a.usage_json,a.response FROM model_attempts a "
                              "JOIN host_aux_requests q ON q.logical=a.logical WHERE q.plugin=?", second_plugin)
            ctx.equal("preemption records unknown usage on the original attempt",
                      [row[1:] for row in held], [("unknown", 1, None, None)])
            reply(wire, json.dumps({"actions": []}))
            reply(foreground, "")
            owner.until(lambda: owner.rows("SELECT state FROM executions WHERE source=?", busy) == [("completed",)])
        with owner.svc.running():
            online()
            original = second.call("llm.complete", blocked)
            replay = second.call("llm.result", {"request":original["request"],"limit":1})
            ctx.equal("cold replay observes the same unknown physical attempt",
                      replay["receipt"]["state"], "unknown")
            ctx.equal("late response and cold replay buy no additional attempt",
                      owner.rows("SELECT a.id,a.state,a.ever_unknown,a.usage_json,a.response FROM model_attempts a "
                                 "JOIN host_aux_requests q ON q.logical=a.logical WHERE q.plugin=?", second_plugin),
                      held)
            ctx.check("cold observation produces zero additional HTTP requests", upstream.wires.empty())
        with owner.svc.running(environment={**os.environ, "MEMORY_SELF_REFLECTION_ENABLED": "false",
                                            "MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS": "9"}):
            online()
            time.sleep(1.1)
            _, prepared = open_call(first, "from-environment")
            first.call("llm.complete", prepared, False)
            with urlopen("http://" + owner.svc.address + "/healthz", timeout=5) as response:
                public = json.load(response)
            ctx.equal("reflection switched off sends nothing and says it is off",
                      (upstream.wires.empty(), public["memory_self_reflection"]),
                      (True, {"enabled": False, "running": False}))
        with owner.svc.running(environment={**os.environ, "MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS": "9",
                                            "MEMORY_SELF_REFLECTION_MAX_OUTPUT_TOKENS": "77",
                                            "MEMORY_SELF_REFLECTION_TIMEOUT_SECONDS": "1"}):
            online()
            time.sleep(1.1)
            job = first.submit("llm.complete", prepared)
            raw, wire = upstream.receive()
            # Held past the limit: any reply before the ordinary 30 seconds is the timeout's.
            late = first.receive(job, None)
            reply(wire, json.dumps({"actions": []}))
            ctx.equal("a reflection request carries its own output limit and stops at its own timeout",
                      (json.loads(raw)["max_tokens"], late.get("state")), (77, "unknown"))
            first.call("llm.complete", prepared, None)
            ctx.check("a reflection that timed out is not sent again", upstream.wires.empty())
        return {"request": paid["request"], "physical_attempts": attempts, "applied": applied,
                "limit": 1, "timezone": "Asia/Shanghai", "owners_share_limit": True,
                "preempted_attempt": held[0][0], "cold_preempted_request": original["request"],
                "foreground_deferred_before_read_dispatch_and_apply": True}


def cuts(ctx, sdk):
    proofs = []
    for phase in (
        "aux-reserved-before-dispatch",
        "aux-dispatched-before-http",
        "aux-response-before-reply",
    ):
        owner = Owner(ctx, phase, 29)
        with owner.svc.running():
            entry = owner.op(
                "entry", "private", owner.user["assignment"], owner.bot["assignment"]
            )["entry"]
        folder = ctx.working / (phase + "-peer")
        with Recorder() as upstream:
            install(ctx, owner, folder, sdk, upstream, entry)
            with ThreadPoolExecutor(max_workers=1) as pool:
                killed = pool.submit(
                    kill_writer,
                    ctx,
                    owner.svc.data,
                    "work_delivery_crash_child",
                    phase,
                    {},
                )
                owner.until((folder / "ready.json").exists)
                src = event(owner, phase)
                owner.until((folder / ("event-" + str(src) + ".json")).exists)
                peer = Peer(owner, folder)
                params = {
                    "origin": {"event": src},
                    "call_id": "original-cut",
                    "route": "jev",
                    "purpose": "review",
                    "text": "retain paid original response",
                }
                key = peer.submit("llm.complete", params)
                received = 0
                if phase == "aux-response-before-reply":
                    _, q = upstream.receive()
                    received += 1
                    reply(q, "saved before kill")
                killed.result()
            original = owner.rows(
                "SELECT id,logical,request_hash FROM host_aux_requests"
            )
            ctx.equal("one original request retained at " + phase, len(original), 1)
            with owner.svc.running():
                if phase == "aux-reserved-before-dispatch":
                    _, q = upstream.receive()
                    received += 1
                    reply(q, "first physical dispatch after restart")
                answer = peer.receive(key)
                ctx.equal(
                    "cold state at " + phase,
                    answer["state"],
                    "unknown" if phase == "aux-dispatched-before-http" else "response",
                )
                ctx.equal(
                    "cold request IDs retained at " + phase,
                    owner.rows("SELECT id,logical,request_hash FROM host_aux_requests"),
                    original,
                )
                ctx.equal(
                    "cold original reservation charged once at " + phase,
                    owner.rows("SELECT reserved_requests FROM root_budgets"),
                    [(1,)],
                )
                ctx.equal(
                    "one physical attempt record at " + phase,
                    owner.rows("SELECT count(*) FROM model_attempts"),
                    [(1,)],
                )
                ctx.check(
                    "no replacement HTTP after recovery at " + phase,
                    upstream.wires.empty(),
                )
                proofs.append(
                    {"cut": phase, "request": answer, "received_http": received}
                )
    return proofs


def failures(ctx, sdk):
    proofs = []
    for kind in (
        "unknown",
        "quota",
        "revoked",
        "erased",
        "no-route",
        "withdraw",
        "context",
    ):
        owner = Owner(ctx, "aux-" + kind, 29)
        with owner.svc.running():
            entry = owner.op(
                "entry", "private", owner.user["assignment"], owner.bot["assignment"]
            )["entry"]
        folder = ctx.working / ("aux-" + kind + "-peer")
        with Recorder() as upstream:
            install(ctx, owner, folder, sdk, upstream, entry, grants=kind != "no-route")
            with owner.svc.running():
                owner.until((folder / "ready.json").exists)
                src = event(owner, kind)
                owner.until((folder / ("event-" + str(src) + ".json")).exists)
                peer = Peer(owner, folder)
                p = {
                    "origin": {"event": src},
                    "call_id": "original",
                    "route": "jev",
                    "purpose": "review",
                    "text": "private auxiliary canary",
                }
                if kind == "no-route":
                    peer.call("llm.complete", p, False)
                    ctx.equal(
                        "metadata subscription never grants a model route",
                        owner.rows("SELECT count(*) FROM model_requests"),
                        [(0,)],
                    )
                    ctx.check(
                        "metadata-only subscriber never crosses HTTP",
                        upstream.wires.empty(),
                    )
                    proofs.append({"case": kind, "requests": 0})
                    continue
                erased_source = src
                if kind == "context":
                    context_text = "retained extra source canary"
                    erased_source = event(owner, "context-source", context_text)
                    p["sources"] = [erased_source]
                    p["context"] = [context_text]
                    peer.call("llm.complete", p, False)
                    owner.op(
                        "privacy", "acquire", "aux", "prior-context-read", erased_source
                    )
                    foreign = owner.op(
                        "ingress",
                        "record",
                        json.dumps(
                            {
                                "source": "foreign-context",
                                "account": owner.user["account"],
                                "bot_stage": owner.bot["assignment"],
                                "space": "outside-aux-entry",
                                "kind": "message",
                                "observed": 21,
                                "occurred": 21,
                                "segments": [
                                    {"type": "text", "text": "outside approved entry"}
                                ],
                            }
                        ),
                    )["event"]
                    owner.op("privacy", "acquire", "aux", "other-entry-read", foreign)
                    peer.call(
                        "llm.complete",
                        {
                            **p,
                            "call_id": "foreign-context-denied",
                            "sources": [foreign],
                        },
                        False,
                    )
                    ctx.equal(
                        "unretained and foreign context reserve no request",
                        owner.rows("SELECT count(*) FROM model_requests"),
                        [(0,)],
                    )
                key = peer.submit("llm.complete", p)
                _, q = upstream.receive()
                if kind == "context":
                    ctx.equal(
                        "declared context joins actual model dependencies",
                        set(owner.rows("SELECT event FROM main_dependencies")),
                        {(src,), (erased_source,)},
                    )
                if kind == "withdraw":
                    owner.op("host", "enable", "aux", "false")
                    owner.until(
                        lambda: owner.rows(
                            "SELECT id FROM model_attempts WHERE state='unknown'"
                        )
                    )
                    reply(q, "provider response after transport owner stopped")
                    owner.op("host", "enable", "aux", "true")
                elif kind == "unknown":
                    q.put((b'{"choices":[', 100))
                elif kind == "revoked":
                    owner.op(
                        "model",
                        "cancel",
                        owner.rows("SELECT execution FROM host_aux_origins")[0][0],
                    )
                    reply(q, "known paid response after cancellation")
                elif kind in ("erased", "context"):
                    owner.op(
                        "privacy",
                        "erase",
                        "erase-aux-source",
                        owner.actor,
                        json.dumps([erased_source]),
                    )
                    reply(q, "late private auxiliary canary")
                else:
                    reply(q, "first paid response")
                done = peer.receive(
                    key, ok=None if kind in ("erased", "context") else True
                )
                if kind == "withdraw":
                    ctx.equal(
                        "plugin closure marks the dispatched attempt unknown",
                        done["state"],
                        "unknown",
                    )
                    ctx.equal(
                        "plugin restart retains one logical reservation",
                        owner.rows("SELECT reserved_requests FROM root_budgets"),
                        [(1,)],
                    )
                elif kind == "unknown":
                    ctx.equal(
                        "partial physical response stays unknown",
                        done["state"],
                        "unknown",
                    )
                    replay = peer.call("llm.complete", p)
                    ctx.equal("unknown original key reads same attempt", replay, done)
                    peer.call(
                        "llm.complete", {**p, "call_id": "fresh-after-unknown"}, False
                    )
                elif kind == "quota":
                    second = peer.submit("llm.complete", {**p, "call_id": "second"})
                    _, q = upstream.receive()
                    reply(q, "last paid slot")
                    second = peer.receive(second)
                    peer.call("llm.complete", {**p, "call_id": "third"}, False)
                    ctx.equal(
                        "original root has two consumed slots",
                        owner.rows(
                            "SELECT reserved_requests,max_requests FROM root_budgets"
                        ),
                        [(2, 2)],
                    )
                    ctx.equal(
                        "paid result remains readable after quota",
                        peer.call("llm.result", {"request": second["request"]})[
                            "receipt"
                        ]["state"],
                        "response",
                    )
                elif kind == "revoked":
                    peer.call("llm.complete", {**p, "call_id": "after-cancel"}, False)
                    ctx.equal(
                        "cancelled late response is held under original cost",
                        owner.rows("SELECT state FROM model_attempts"),
                        [("response_held",)],
                    )
                    ctx.equal(
                        "cancelled call keeps its reservation",
                        owner.rows("SELECT reserved_requests FROM root_budgets"),
                        [(1,)],
                    )
                elif kind in ("erased", "context"):
                    ctx.check(
                        "erasure returns only denial or erased receipt",
                        "error" in done or done.get("erased") is True,
                    )
                    owner.until(
                        lambda: owner.rows(
                            "SELECT id FROM model_attempts WHERE state!='dispatched'"
                        )
                    )
                    ctx.equal(
                        "late erased request preserves reservation",
                        owner.rows("SELECT reserved_requests FROM root_budgets"),
                        [(1,)],
                    )
                    ctx.check(
                        "late erased request removes request and response content",
                        all(
                            "canary" not in str(r)
                            for r in owner.rows(
                                "SELECT request_json,response FROM model_requests JOIN model_attempts ON logical=model_requests.id"
                            )
                        ),
                    )
                if kind == "context":
                    ctx.equal(
                        "primary source survives extra-context erasure",
                        owner.rows(
                            "SELECT count(*) FROM invalidated_sources WHERE source=?",
                            src,
                        ),
                        [(0,)],
                    )
                ctx.check(
                    "failure path issues no replacement HTTP", upstream.wires.empty()
                )
                proofs.append(
                    {
                        "case": kind,
                        "primary_source": src,
                        "erased_source": erased_source
                        if kind in ("erased", "context")
                        else None,
                        "dependencies": owner.rows(
                            "SELECT execution,event FROM main_dependencies ORDER BY execution,event"
                        ),
                        "attempts": owner.rows(
                            "SELECT id,logical,state,ever_unknown FROM model_attempts"
                        ),
                        "requests": owner.rows("SELECT id,root FROM model_requests"),
                    }
                )
    return proofs


def parent_call(ctx, sdk, segment=False):
    tag = "aux-segment" if segment else "aux-parent"
    owner = Owner(ctx, tag, 29)
    with owner.svc.running():
        entry = owner.op(
            "entry", "private", owner.user["assignment"], owner.bot["assignment"]
        )["entry"]
    a, b = ctx.working / (tag + "-a"), ctx.working / (tag + "-b")
    with Recorder() as model, Recorder() as upstream:
        owner.config(model)
        if segment:
            with (owner.svc.data / "yuki.toml").open("a") as f:
                f.write("\n[work_segments]\nmodel_requests=3\nresume_delay_ms=2000\n")
        install(ctx, owner, a, sdk, upstream, entry, plugin="aux_a", tool=True)
        install(ctx, owner, b, sdk, upstream, entry, plugin="aux_b", tool=True)
        with owner.svc.running():
            owner.until((a / "ready.json").exists)
            owner.until((b / "ready.json").exists)
            source = owner.human("call the original plugin")
            _, q = owner.wire(model)
            if segment:
                reply(
                    q,
                    calls=[
                        call(
                            "accept",
                            "manage_task",
                            {"action": "start", "goal": "original aux segment"},
                        )
                    ],
                )
                _, q = owner.wire(model)
            reply(q, calls=[call("original", "aux_a", {})])
            owner.until(lambda: list(a.glob("call-*.json")))
            frame = json.loads(next(a.glob("call-*.json")).read_bytes())
            handle = frame["params"]["handle"]
            pa, pb = Peer(owner, a), Peer(owner, b)
            params = {
                "origin": {"handle": handle},
                "call_id": "original-parent-review",
                "route": "jev",
                "purpose": "review",
                "text": "review inside original caller",
            }
            pb.call("llm.complete", params, False)
            key = pa.submit("llm.complete", params)
            _, q = upstream.receive()
            reply(q, "original root child result")
            answer = pa.receive(key)
            pb.call("llm.result", {"request": answer["request"]}, False)
            ctx.equal(
                "auxiliary call consumes the original parent root",
                owner.rows("SELECT count(*),sum(reserved_requests) FROM root_budgets"),
                [(1, 3 if segment else 2)],
            )
            ctx.equal(
                "auxiliary origin retains original parent",
                owner.rows("SELECT parent_execution FROM host_aux_origins"),
                owner.rows("SELECT id FROM executions WHERE source=?", source),
            )
            (a / ("finish-" + handle + ".json")).write_text("{}")
            _, q = owner.wire(model)
            if segment:
                # The retired segment limit is read and ignored: the Work runs on its root budget.
                ctx.equal(
                    "auxiliary request counts in the original Work with no segment cut",
                    owner.rows("SELECT count(*) FROM main_segments"),
                    [(0,)],
                )
            reply(q, "done")
            owner.finished(source)
            pa.call("llm.complete", {**params, "call_id": "late-new-call"}, False)
            ctx.equal(
                "paid original result readable after parent completion",
                pa.call("llm.result", {"request": answer["request"]})["receipt"][
                    "state"
                ],
                "response",
            )
            ctx.equal(
                "Main and auxiliary share three original purchases",
                owner.rows("SELECT reserved_requests FROM root_budgets"),
                [(4 if segment else 3,)],
            )
            ctx.check(
                "other plugin and closed parent send no new request",
                upstream.wires.empty(),
            )
            return {
                "parent": frame["params"]["operation"],
                "receipt": answer,
                "root_requests": 4 if segment else 3,
            }


def protocols(ctx, sdk):
    proofs = []
    for dialect in (
        "openai_responses",
        "deepseek_responses_legacy",
        "deepseek_responses",
        "anthropic_messages",
        "gemini",
    ):
        owner = Owner(ctx, "aux-wire-" + dialect, 29)
        with owner.svc.running():
            entry = owner.op(
                "entry", "private", owner.user["assignment"], owner.bot["assignment"]
            )["entry"]
        folder = ctx.working / ("aux-wire-peer-" + dialect)
        path = (
            "/v1/messages"
            if dialect == "anthropic_messages"
            else "/v1beta/models/aux-fixture:generateContent"
            if dialect == "gemini"
            else "/v1/responses"
        )
        with Recorder(path) as upstream:
            install(ctx, owner, folder, sdk, upstream, entry, dialect=dialect)
            with owner.svc.running():
                owner.until((folder / "ready.json").exists)
                src = event(owner, dialect)
                owner.until((folder / ("event-" + str(src) + ".json")).exists)
                peer = Peer(owner, folder)
                params = {
                    "origin": {"event": src},
                    "call_id": "wire",
                    "route": "jev",
                    "purpose": "review",
                    "text": "read the original request only",
                }
                key = peer.submit("llm.complete", params)
                raw, q = upstream.receive()
                wire = json.loads(raw)
                if dialect == "gemini":
                    ctx.equal(
                        "auxiliary Gemini sends actual native parts",
                        wire["contents"][-1]["parts"][0]["text"],
                        params["text"],
                    )
                    response = {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": "auxiliary native result"}],
                                },
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 3,
                            "candidatesTokenCount": 2,
                            "totalTokenCount": 5,
                        },
                    }
                elif dialect == "anthropic_messages":
                    ctx.equal(
                        "auxiliary Messages sends actual native blocks",
                        wire["messages"][-1]["content"][0]["text"],
                        params["text"],
                    )
                    response = {
                        "type": "message",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [
                            {"type": "text", "text": "auxiliary native result"}
                        ],
                        "usage": {"input_tokens": 3, "output_tokens": 2},
                    }
                else:
                    ctx.check(
                        "auxiliary Responses sends original input " + dialect,
                        params["text"] in json.dumps(wire["input"]),
                    )
                    response = {
                        "id": "response-original",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": "auxiliary native result",
                                    }
                                ],
                            }
                        ],
                        "usage": {
                            "input_tokens": 3,
                            "output_tokens": 2,
                            "total_tokens": 5,
                        },
                    }
                q.put((response, 0))
                answer = peer.receive(key)
                ctx.equal(
                    "native auxiliary response complete " + dialect,
                    answer["state"],
                    "response",
                )
                page = peer.call("llm.result", {"request": answer["request"]})
                body = base64.b64decode(page["bytes"]).decode()
                ctx.check(
                    "native auxiliary original result readable " + dialect,
                    "auxiliary native result" in body,
                )
                ctx.equal(
                    "native auxiliary original usage " + dialect,
                    answer["usage"][
                        "uncached_input" if dialect == "anthropic_messages" else "input"
                    ],
                    3,
                )
                if dialect == "anthropic_messages":
                    ctx.check(
                        "missing cache usage remains unknown",
                        "input" not in answer["usage"],
                    )
                proofs.append(
                    {
                        "dialect": dialect,
                        "request": wire,
                        "response": response,
                        "receipt": answer,
                    }
                )
    return proofs


def jev_wire(ctx, sdk):
    owner = Owner(ctx, "aux-jev", 62)
    open_space, paused_space = (
        json.dumps(["qq", "compact", group], separators=(",", ":")) for group in ("720", "721")
    )
    with owner.svc.running():
        original, paused = [
            owner.op("entry", "group", space)["entry"]
            for space in (open_space, paused_space)
        ]

    env = {**os.environ, "YUKI_JEV_FIXTURE_KEY": "fixture-bearer"}
    folder = ctx.working / "aux-jev-peer"
    with Recorder("/systemone") as upstream:
        config = owner.svc.data / "yuki.toml"
        with config.open("a", encoding="utf-8") as output:
            output.write(
                '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n'
                '[qq.groups]\n"720"="open"\n"721"="paused"\n'
                '[[qq.bots]]\nself_id="100"\nstage=' + json.dumps(owner.bot["assignment"])
                + '\ntoken_env="YUKI_JEV_FIXTURE_KEY"\n'
            )
        install(ctx, owner, folder, sdk, upstream, original, grants=False)
        with config.open("a", encoding="utf-8") as output:
            output.write(
                '\n[plugins.participation]\nentries=' + json.dumps([original, paused])
                + '\n[plugins.aux_routes.jev]\npurposes=["review"]\norigins=["event"]\nentries='
                + json.dumps([original, paused])
                + '\n[plugins.aux_routes.jev.profile]\nendpoint=' + json.dumps(upstream.url)
                + '\nmodel="jev-request-fixture"\nname="Jev"\nmerge_ms=0\n'
                + 'root_slots=3\nmax_input_units=100000\nmax_output=128\n'
                + 'key_env="YUKI_JEV_FIXTURE_KEY"\n'
                + '[plugins.aux_routes.jev.jev]\nresponse_model="jev-response-fixture"\ntimeout_seconds=12.0\n'
            )

        peer = Peer(owner, folder)
        with owner.svc.running(environment=env):
            owner.until((folder / "ready.json").exists)
            def record(key, space):
                return owner.op("ingress", "record", json.dumps({
                    "source": key, "account": owner.user["account"],
                    "bot_stage": owner.bot["assignment"], "kind": "message",
                    "space": space, "observed": 721, "occurred": 720,
                    "segments": [{"type": "text", "text": "雨停了嗎？"}],
                }))["event"]

            src = record("jev-native", open_space)
            unavailable = record("jev-paused", paused_space)
            lost_source = record("jev-native-lost", open_space)
            owner.until((folder / ("event-" + str(src) + ".json")).exists)
            request = {
                "state": {"focus": {"event_id": str(src), "text": "雨停了嗎？"}, "context": []},
                "questions": {"floor_state": {"type": "choice", "instructions": "誰應當回應？",
                                              "criteria": {"yuki": "Yuki", "unknown": "未知"}}},
            }
            params = {"origin": {"event": src}, "call_id": "jev-original", "route": "jev",
                      "purpose": "review", "jev": request}
            peer.call("llm.complete", {**params, "origin": {"event": unavailable}}, False)
            peer.call("llm.complete", {**params, "jev": {**request, "model": "different"}}, False)
            peer.call("llm.complete", {**params, "text": "different dialect"}, False)
            peer.call("llm.complete", {**params, "jev": {**request, "questions": {}}}, False)
            peer.call("llm.complete", {**params, "text": "chat only", "jev": None}, False)
            ctx.equal("invalid Jev requests reserve no budget", owner.rows("SELECT count(*) FROM model_requests"), [(0,)])
            ctx.check("paused or malformed Jev issues no HTTP", upstream.wires.empty())

            key = peer.submit("llm.complete", params)
            try:
                raw, channel = upstream.receive(timeout=4)
            except queue.Empty:
                ctx.write("jev-before-dispatch.json", {
                    "reply": peer.receive(key, None),
                    "events": owner.rows("SELECT id,entry_id,observed_generation FROM events ORDER BY id"),
                    "reserved": owner.rows("SELECT id,root FROM model_requests"),
                    "attempts": owner.rows("SELECT id,state FROM model_attempts"),
                })
                raise
            ctx.equal("Jev sends exactly the native three-field envelope", json.loads(raw),
                      {**request, "model": "jev-request-fixture"})
            ctx.equal("Jev uses the installed bearer credential", upstream.header_shapes[-1]["bearer"], True)
            pending = peer.call("llm.complete", params)
            ctx.equal("same-key Jev does not buy a second attempt", pending["state"], "dispatched")
            response = {
                "model": "jev-response-fixture",
                "answers": {"floor_state": {"type": "choice",
                            "probabilities": {"yuki": 0.95, "unknown": 0.05}, "choice": "yuki"}},
                "usage": {"input_tokens": 13, "output_tokens": 2},
            }
            channel.put((response, 0))
            receipt = peer.receive(key)
            ctx.equal("Jev records the physical response", receipt["state"], "response")
            ctx.equal("Jev retains known usage without filling missing totals", receipt["usage"],
                      {"input": 13, "output": 2})
            ctx.equal("Jev reuses original logical identity during dispatch",
                      pending["logical"], receipt["logical"])
            page = peer.call("llm.result", {"request": receipt["request"]})
            ctx.equal("result returns the native answer and provider usage",
                      json.loads(base64.b64decode(page["bytes"])), response)
            ctx.equal("Jev review does not admit Main", owner.rows("SELECT count(*) FROM accepted_sources"), [(0,)])

            wrong_key = peer.submit("llm.complete", {**params, "call_id": "jev-wrong-model"})
            _, wrong_request = upstream.receive()
            wrong_request.put(({**response, "model": "unexpected-model"}, 0))
            wrong = peer.receive(wrong_key)
            ctx.equal("wrong Jev model holds content with usage", (wrong["state"], wrong["usage"]),
                      ("response_held", receipt["usage"]))
            bad_page = peer.call("llm.result", {"request": wrong["request"]})
            ctx.equal("wrong Jev model returns no content", bad_page["size"], 0)

            peer.call("llm.complete", {**params, "call_id": "after-invalid"}, False)
            lost_params = {**params, "origin": {"event": lost_source}, "call_id": "jev-lost"}
            lost_key = peer.submit("llm.complete", lost_params)
            _, lost_request = upstream.receive()
            lost_request.put((b"partial", 10))
            lost = peer.receive(lost_key)
            ctx.equal("incomplete Jev response is unknown", (lost["state"], lost["usage"]), ("unknown", None))
            peer.call("llm.complete", {**lost_params, "call_id": "after-unknown"}, False)
            ctx.equal("each logical request reserves its root once",
                      owner.rows("SELECT reserved_requests FROM root_budgets ORDER BY reserved_requests"), [(1,), (2,)])

        (folder / "ready.json").unlink()
        with owner.svc.running(environment=env):
            owner.until((folder / "ready.json").exists)
            ctx.equal("cold Jev replay returns the first receipt", peer.call("llm.complete", params), receipt)
            ctx.equal("cold Jev replay returns the original unknown", peer.call("llm.complete", lost_params), lost)
            ctx.equal("cold replay still has three physical attempts",
                      owner.rows("SELECT count(*) FROM model_attempts"), [(3,)])
            ctx.check("cold Jev replay issues no HTTP", upstream.wires.empty())
    return {"request": json.loads(raw), "response": response, "receipt": receipt,
            "wrong_response_model": wrong, "unknown": lost, "physical_attempts": 3}


def media_input(ctx, sdk):
    spec = importlib.util.spec_from_file_location(
        "original_media_case", ctx.root / "tests/cases/CORE-038.py"
    )
    media = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(media)
    audio = io.BytesIO()
    with wave.open(audio, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(bytes(160))
    proofs = []
    for kind, raw, mime in [
        ("image", media.png(bytes([1, 2, 3])), "image/png"),
        ("audio", audio.getvalue(), "audio/wav"),
        ("converted-audio", audio.getvalue(), "audio/wav"),
    ]:
        owner = Owner(ctx, "aux-media-" + kind, 29)
        with owner.svc.running():
            entry = owner.op(
                "entry", "private", owner.user["assignment"], owner.bot["assignment"]
            )["entry"]
        folder = ctx.working / ("aux-media-peer-" + kind)
        purpose = "inspect" if kind == "image" else "transcript"
        with Recorder() as upstream:
            install(ctx, owner, folder, sdk, upstream, entry)
            config = owner.svc.data / "yuki.toml"
            text = config.read_text().replace(
                '"forget.owner"',
                '"forget.owner", "media.open", "media.process", "media.publish"',
            )
            text = text.replace(
                'purposes=["review"]',
                "purposes="
                + json.dumps([purpose])
                + "\nmedia="
                + json.dumps(["image" if kind == "image" else "audio"]),
            )
            if kind == "image":
                text = text.replace(
                    "max_output=128", "max_output=128\nvision_input=true"
                )
            config.write_text(text)
            inputs = owner.svc.data / "media-inputs"
            inputs.mkdir(exist_ok=True)
            source_bytes = (
                b"#!AMR\noriginal opaque audio input"
                if kind == "converted-audio"
                else raw
            )
            (inputs / "selected.bin").write_bytes(source_bytes)
            with owner.svc.running():
                owner.until((folder / "ready.json").exists)
                frame = {
                    "source": "aux-" + kind,
                    "account": owner.user["account"],
                    "bot_stage": owner.bot["assignment"],
                    "kind": "message",
                    "observed": 20,
                    "occurred": 20,
                    "segments": [
                        {
                            "type": "media",
                            "kind": "image" if kind == "image" else "record",
                            "reference": "original-media",
                        }
                    ],
                }
                src = owner.op("ingress", "record", json.dumps(frame), "--accept")[
                    "event"
                ]
                execution = owner.op("ingress", "claim", src)["execution"]
                cached = owner.op(
                    "media",
                    "cache-file",
                    execution,
                    owner.actor,
                    src,
                    0,
                    owner.bot["assignment"],
                    "original-media",
                    "selected.bin",
                )
                ctx.equal(
                    "original selected media cached " + kind,
                    cached["digest"],
                    hashlib.sha256(source_bytes).hexdigest(),
                )
                with ThreadPoolExecutor(max_workers=1) as pool:
                    operation = pool.submit(
                        owner.op,
                        "host",
                        "process",
                        "aux",
                        execution,
                        owner.actor,
                        "process-" + kind,
                        json.dumps({"event": src, "slot": 0}),
                        purpose,
                    )
                    owner.until(lambda: list(folder.glob("call-*.json")))
                    call_frame = json.loads(
                        next(folder.glob("call-*.json")).read_bytes()
                    )
                    handle = call_frame["params"]["handle"]
                    peer = Peer(owner, folder)
                    params = {
                        "origin": {"handle": handle},
                        "call_id": "media-model",
                        "route": "jev",
                        "purpose": purpose,
                        "text": "read only the selected original",
                        "selected_media": True,
                    }
                    if kind == "converted-audio":
                        published = peer.call(
                            "media.publish",
                            {
                                "handle": handle,
                                "key": "converted",
                                "filename": "converted.wav",
                                "kind": "file",
                                "mime": "audio/wav",
                                "digest": hashlib.sha256(raw).hexdigest(),
                                "size": len(raw),
                                "offset": 0,
                                "bytes": base64.b64encode(raw).decode(),
                            },
                        )
                        reference = {
                            "artifact_id": published["artifact_id"],
                            "version": published["version"],
                        }
                        params.pop("selected_media")
                        params["media"] = reference
                        peer.call(
                            "llm.complete",
                            {**params, "media": {**reference, "version": "0" * 64}},
                            False,
                        )
                    request = peer.submit("llm.complete", params)
                    wire, q = upstream.receive()
                    body = json.loads(wire)
                    part = body["messages"][-1]["content"][0]
                    encoded = (
                        part["image_url"]["url"].split(",", 1)[1]
                        if kind == "image"
                        else part["input_audio"]["data"]
                    )
                    ctx.equal(
                        "actual model receives exact original media " + kind,
                        base64.b64decode(encoded),
                        raw,
                    )
                    reply(
                        q,
                        "authorized original transcript"
                        if kind == "audio"
                        else "authorized image reading",
                    )
                    answer = peer.receive(request)
                    ctx.equal(
                        "selected media shares original root " + kind,
                        owner.rows("SELECT root FROM model_requests"),
                        [(execution,)],
                    )
                    (folder / ("finish-" + handle + ".json")).write_text(
                        json.dumps(
                            {
                                "ok": True,
                                "data": {"text": "authorized original transcript"},
                            }
                        )
                    )
                    try:
                        result = operation.result()
                    except Exception:
                        ctx.write("aux-media-failure-" + kind + ".json", {
                            "calls":owner.rows("SELECT handle,method,state,result FROM host_calls"),
                            "operations":owner.rows("SELECT operation_id,state,result FROM operations"),
                            "finish_present":(folder / ("finish-" + handle + ".json")).exists(),
                        })
                        raise
                    ctx.equal(
                        "original selected processing succeeds " + kind,
                        result["state"],
                        "confirmed",
                    )
                    if kind != "image":
                        ctx.equal(
                            "authorized transcript binds original event",
                            owner.rows("SELECT source,text FROM history_transcripts"),
                            [(src, "authorized original transcript")],
                        )
                        replay = pool.submit(
                            owner.op, "host", "process", "aux", execution, owner.actor,
                            "another-host-call", json.dumps({"event": src, "slot": 0}), purpose,
                        )
                        paths = owner.until(lambda: [
                            p for p in folder.glob("call-*.json") if p.stem != "call-" + handle
                        ])
                        again = read_json(paths[0])["params"]["handle"]
                        second = {
                            **params, "origin": {"handle": again}, "call_id": "another-aux-key",
                        }
                        if kind == "converted-audio":
                            converted = peer.call("media.publish", {
                                "handle": again, "key": "converted", "filename": "converted.wav",
                                "kind": "file", "mime": "audio/wav", "size": len(raw), "offset": 0,
                                "digest": hashlib.sha256(raw).hexdigest(),
                                "bytes": base64.b64encode(raw).decode(),
                            })
                            second["media"] = {
                                "artifact_id": converted["artifact_id"], "version": converted["version"],
                            }
                            ctx.check("conversion in another handle has its own reference",
                                      second["media"]["artifact_id"] != params["media"]["artifact_id"])
                        key = peer.submit("llm.complete", second)
                        owner.until(lambda: (folder / ("reply-job-" + key + ".json")).exists()
                                    or not upstream.wires.empty())
                        # Release an unexpected second physical request so the red case can
                        # preserve its receipt and fail on the actual accounting difference.
                        if not upstream.wires.empty():
                            _, extra = upstream.receive()
                            reply(extra, "unexpected second purchase")
                        same = peer.receive(key)
                        ctx.equal("distinct host call observes original paid receipt", same, answer)
                        ctx.equal("original source reserves only once", owner.rows(
                            "SELECT reserved_requests FROM root_budgets WHERE root=?", execution,
                        ), [(1,)])
                        ctx.equal("original source dispatches only once",
                                  owner.rows("SELECT count(*) FROM model_attempts"), [(1,)])
                        peer.call("llm.complete", {**second, "text": "changed request"}, False)
                        key = peer.submit("llm.complete", {**second, "call_id": "changed-key",
                                                           "text": "changed request"})
                        peer.receive(key, False)
                        (folder / ("finish-" + again + ".json")).write_text(json.dumps(
                            {"ok": True, "data": {"text": "authorized original transcript"}},
                        ))
                        ctx.equal("separate receipt settles without a new model purchase",
                                  replay.result()["state"], "confirmed")
                    proofs.append(
                        {
                            "kind": kind,
                            "source": src,
                            "digest": cached["digest"],
                            "receipt": answer,
                        }
                    )
    return proofs


def changed_profile(ctx, sdk):
    owner = Owner(ctx, "aux-changed-profile", 29)
    with owner.svc.running():
        entry = owner.op(
            "entry", "private", owner.user["assignment"], owner.bot["assignment"]
        )["entry"]
    folder = ctx.working / "aux-changed-profile-peer"
    with Recorder() as upstream:
        install(ctx, owner, folder, sdk, upstream, entry)
        with ThreadPoolExecutor(max_workers=1) as pool:
            death = pool.submit(
                kill_writer,
                ctx,
                owner.svc.data,
                "work_delivery_crash_child",
                "aux-reserved-before-dispatch",
                {},
                sample="changed-profile",
            )
            owner.until((folder / "ready.json").exists)
            src = event(owner, "changed-profile")
            owner.until((folder / ("event-" + str(src) + ".json")).exists)
            peer = Peer(owner, folder)
            params = {
                "origin": {"event": src},
                "call_id": "old-profile",
                "route": "jev",
                "purpose": "review",
                "text": "keep original paid contract",
            }
            key = peer.submit("llm.complete", params)
            death.result()
        original = owner.rows("SELECT id,logical FROM host_aux_requests")
        config = owner.svc.data / "yuki.toml"
        config.write_text(
            config.read_text().replace(
                'model="aux-fixture"', 'model="different-profile"'
            )
        )
        with owner.svc.running():
            state=owner.op('control','read','plugin.get','{"plugin_id":"aux"}')
            ctx.equal('changed auxiliary route requires original operator approval',state['status'],'discovered')
            ctx.equal('unapproved replacement profile cannot dispatch retained request',owner.rows('SELECT count(*) FROM model_attempts'),[(0,)])
            owner.op('control','write','plugin.approve',json.dumps({'plugin_id':'aux','request_id':str(uuid.uuid4()),'expected_revision':state['revision']}))
            owner.op('host','enable','aux','true')
            peer.receive(key, False)
            ctx.equal(
                "changed Profile retains original request",
                owner.rows("SELECT id,logical FROM host_aux_requests"),
                original,
            )
            ctx.equal(
                "changed Profile retains original root reservation",
                owner.rows("SELECT reserved_requests FROM root_budgets"),
                [(1,)],
            )
            ctx.equal(
                "changed Profile has no physical attempt",
                owner.rows("SELECT count(*) FROM model_attempts"),
                [(0,)],
            )
            ctx.check(
                "changed Profile cannot silently dispatch old logical identity",
                upstream.wires.empty(),
            )
        return {"request": original, "dispatches": 0}
