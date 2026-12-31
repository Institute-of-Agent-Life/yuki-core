"""Drive a paid tool chain, read the same private artifact after restart, and revoke its original actor."""

import json
import hashlib
import os
import subprocess
import sys
import sqlite3
import time
from contextlib import closing
from tests.harness.service import Service, previous_schema
from tests.peers.chat.recorder import Recorder
from tests.harness.cargo_target import cargo_binary
from tests.harness import outcome


def run(ctx):
    original_views=json.loads((ctx.root/"fixtures/tool-results/v4-tool-views.json").read_bytes())
    views = []
    barriers = []
    evidence = []
    text = "雪🥝𠮷ß" * 80 + "漢\\\n" * 32
    sequence = ["x" * 1500, "b", "c"]

    def call(name, id, args):
        return {
            "type": "function",
            "id": id,
            "function": {
                "name": name,
                "arguments": json.dumps(args, ensure_ascii=False),
            },
        }

    def answer(calls=None):
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls" if calls else "stop",
                    "message": {
                        "role": "assistant",
                        "content": None if calls else "internal",
                        **({"tool_calls": calls} if calls else {}),
                    },
                }
            ]
        }

    # Contract 41 retired Code projection, so its mode is gone.
    for mode in ("direct", "quota"):
        svc = Service(ctx, ctx.working / mode)
        previous_schema(ctx, svc.data, 11)
        (svc.data / "SOUL.md").write_bytes(
            (ctx.root / "character/SOUL.md").read_bytes()
        )
        ctx.check(
            "previous database upgrades additively",
            svc.command("migrate")["schema_version"] >= 12,
        )

        def op(*args, ok=True):
            return svc.command("operator", *map(str, args), accepted=ok)

        def rows(sql, *args):
            with closing(
                sqlite3.connect(
                    (svc.data / "core.sqlite").as_uri() + "?mode=ro", uri=True
                )
            ) as db:
                return db.execute(sql, args).fetchall()

        def wait(run):
            until = time.monotonic() + 10
            while rows("SELECT state FROM executions WHERE id=?", run) != [
                ("completed",)
            ]:
                if time.monotonic() > until:
                    raise AssertionError("tool turn did not complete")
                time.sleep(0.03)

        with svc.running():
            if mode == "direct":
                ctx.write("sqlite-build.json", op("database-info"))
            actor = "00000000-0000-4000-8000-000000000015"
            op("person", "create", actor)
            a = op(
                "account",
                "open",
                "qq",
                "tools",
                "200",
                1,
                "--person",
                actor,
                "--start",
                1,
            )["assignment"]
            b = op("account", "open", "qq", "tools", "100", 1, "--start", 1)[
                "assignment"
            ]
            entry = op("entry", "private", a, b)["entry"]
        with Recorder() as peer:
            config = f'\n[main]\nendpoint="{peer.url}"\nmodel="offline"\nname="Yuki"\nmerge_ms=0\nroot_slots=7\nmax_input_units=500000\nmax_output=128\nbinding_endpoint="{peer.url.removesuffix('/v1/chat/completions')}/binding"\nresult_page_budget=680\nresult_storage_bytes={0 if mode == "quota" else 65536}\n'
            with (svc.data / "yuki.toml").open("a") as f:
                f.write(config)

            def trigger(key):
                return op("main", "trigger", "origin", key, json.dumps({"text": key}))[
                    "execution"
                ]

            def receive():
                raw, q = peer.receive()
                return json.loads(raw), q

            def receipts(w):
                return [
                    json.loads(m["content"])
                    for m in w["messages"]
                    if m["role"] == "tool"
                ]

            def page(run, h, path, offset=0, limit=8000, ok=True):
                return op(
                    "tools",
                    "read-artifact",
                    run,
                    "origin",
                    json.dumps(
                        {
                            "handle": h["handle"],
                            "version": h["version"],
                            "path": path,
                            "offset": offset,
                            "limit": limit,
                        }
                    ),
                    ok=ok,
                )

            with svc.running():
                op("main", "register", "plugin", "origin", entry)
                run = trigger("open")
                wire, q = receive()
                view = op("tools", "views", run, "origin")
                views.append(view)
                ctx.equal(
                    "actual paid declarations match frozen direct view",
                    wire["tools"],
                    view["direct"],
                )
                names = [t["function"]["name"] for t in wire["tools"]]
                ctx.equal("tool order is deterministic", names, sorted(names))
                ctx.check(
                    "direct loads no VM and declares no retired tool",
                    not {"execute_code", "lookup_tools", "get", "put", "complete"} & set(names),
                )
                for name in names:
                    ctx.equal('native Main declares '+name+' as contract 41 pins it',next(t['function'] for t in wire['tools'] if t['function']['name']==name),outcome.declaration(name))
                # Contract 41 retired get and put; a Manager command through the binding returns the
                # same nested value, small first and oversized second.
                peer.binding_reply = lambda c: (
                    {"value": {"value": {"text": text, "array": sequence}}}
                    if c["arguments"].get("command") == "emit"
                    else {"output": "before"}
                )
                calls = [
                    call("run_command", "before", {"command": "echo before"}),
                    call("run_command", "write", {"command": "emit"}),
                ]
                q.put((answer(calls), 0))
                w, q = receive()
                r = receipts(w)
                ctx.equal(
                    "paired IDs remain in original order",
                    [m["tool_call_id"] for m in w["messages"] if m["role"] == "tool"],
                    ["before", "write"],
                )
                ctx.check(
                    "an oversized command result is truncated",
                    r[-1].get("truncated") is True and r[0].get("output") == "before",
                )
                ctx.equal(
                    "no cache alias for command results",
                    rows("SELECT count(*) FROM tool_aliases WHERE execution=?", run),
                    [(0,)],
                )
                barriers.append(
                    {
                        "mode": mode,
                        "original_ids": ["before", "write"],
                        "before": r[0],
                        "after": r[-1],
                    }
                )
                ctx.check(
                    "serialized complete receipt respects page budget",
                    all(
                        len(m["content"]) <= 680
                        for m in w["messages"]
                        if m["role"] == "tool"
                    ),
                )
                if mode == "quota":
                    ctx.check(
                        "full store exposes a preview without handle",
                        # capabilities/results.py:286-296, :355: what fits is `data`, and the failed store is named.
                        "read_more" not in r[-1]
                        and "artifact_handle" not in r[-1]
                        and bool(r[-1].get("data"))
                        and r[-1].get("artifact_error") == "tool_artifact_capacity",
                    )
                    ctx.equal(
                        "no artifact was promised",
                        rows("SELECT count(*) FROM tool_artifacts"),
                        [(0,)],
                    )
                    q.put((answer(), 0))
                    wait(run)
                    evidence.append(r[-1])
                    continue
                handle = r[-1]["artifact_handle"]
                h = {"handle": handle, "version": rows("SELECT version FROM tool_artifacts WHERE handle=?", handle)[0][0]}
                path = "/value/value/text"
                parts = []
                ofs = 0
                while True:
                    p = page(run, h, path, ofs, 32)
                    parts.append(p)
                    if p["next_offset"] is None:
                        break
                    ofs = p["next_offset"]
                ctx.equal(
                    "Unicode pages reconstruct the original string",
                    "".join(p["value"] for p in parts),
                    text,
                )
                ctx.equal(
                    "equal first and final page lengths do not predict continuation",
                    (parts[0]["length"], parts[-1]["length"], parts[-1]["next_offset"]),
                    (32, 32, None),
                )
                arr = page(run, h, "/value/value/array")
                ctx.equal(
                    "first oversized array item remains whole",
                    [arr["value"], arr["next_offset"], arr["reason"]],
                    [[], 0, "item_exceeds_budget"],
                )
                one = page(run, h, "/value/value/array/0", limit=10)
                ctx.equal(
                    "nested path resumes the original oversize scalar",
                    one["value"],
                    "x" * 10,
                )
                q.put(
                    (
                        answer(
                            [
                                call(
                                    "read_result",
                                    "follow",
                                    {"handle":h["handle"], "path":["value","value","text"], "cursor":"32","limit":32},
                                ),
                                call(
                                    "set_short_note",
                                    "remember",
                                    {"slot": 1, "text": " transient marker "},
                                ),
                            ]
                        ),
                        0,
                    )
                )
                w, q = receive()
                tail = receipts(w)[-2:]
                ctx.equal(
                    "original read-more parameters have no internal version dependency",
                    # capabilities/results.py:398-402: one read_result call for each place that goes on.
                    [set(item) == {"handle", "path", "cursor"} and item["handle"] == h["handle"]
                     and item["cursor"].isdigit() for item in r[-1]["read_more"]],
                    [True] * len(r[-1]["read_more"]),
                )
                def original_page(operation, **extra):
                    return op("tools","read-artifact",run,"origin",json.dumps({"handle":h["handle"],"operation":operation,**extra}))
                structure=original_page("inspect",path=["value","value"],limit=1)
                ctx.equal("original inspect returns complete first child shape",structure["children"],[{"key":"array","type":"array","length":3}])
                found=original_page("search",path=["value","value"],query="b")
                ctx.equal("original search returns whole matching scalar and real array path",found["matches"],[{"path":["value","value","array",1],"matched_path":["value","value","array",1],"value":"b"}])
                raw_body=rows("SELECT body FROM tool_artifacts WHERE handle=?",h["handle"])[0][0]
                raw_page=original_page("text",offset=1,limit=12)
                ctx.equal("text preserves raw archive character offsets",raw_page["content"],raw_body[1:13])
                ctx.equal("JSON artifacts cannot masquerade as native image",original_page("image")["error_code"],"artifact_not_image")
                ctx.equal(
                    "native model continuation reads same original version",
                    tail[0]["value"],
                    parts[1]["value"],
                )
                ctx.equal(
                    "short-state write records its original content",
                    tail[1]["text"],
                    "transient marker",
                )
                q.put((answer(), 0))
                wait(run)
                first_expiry = rows(
                    "SELECT revision,expires FROM short_state WHERE slot=1"
                )
                again = trigger("next activation")
                v, q = receive()
                ctx.check(
                    "new activation sees live cross-turn state",
                    any("transient marker" in m["content"] for m in v["messages"]),
                )
                ctx.equal(
                    "reading cross-turn state never refreshes expiry",
                    rows("SELECT revision,expires FROM short_state WHERE slot=1"),
                    first_expiry,
                )
                q.put(
                    (
                        answer(
                            [
                                call(
                                    "set_short_note",
                                    "clear",
                                    {"slot": 1, "text": ""},
                                )
                            ]
                        ),
                        0,
                    )
                )
                v, q = receive()
                q.put((answer(), 0))
                wait(again)
                cleared = trigger("after clear")
                v, q = receive()
                ctx.check(
                    "cleared slot is absent from later activation",
                    all("transient marker" not in m["content"] for m in v["messages"]),
                )
                q.put((answer(), 0))
                wait(cleared)
            with svc.running():
                paid = rows("SELECT COUNT(*) FROM model_attempts")[0][0]
                ctx.equal(
                    "immutable artifact survives restart",
                    page(again, h, path, 0, 32)["value"],
                    parts[0]["value"],
                )
                op("main", "revoke", "origin")
                page(again, h, path, ok=False)
                ctx.equal(
                    "revoked continuation buys no model request",
                    rows("SELECT count(*) FROM model_attempts")[0][0],
                    paid,
                )
                evidence.append(
                    {
                        "handle": h,
                        "pages": parts,
                        "oversize": arr,
                        "retained_partial": rows(
                            "SELECT o.state FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.execution=? AND i.call_id='write'",
                            run,
                        ),
                    }
                )
    ctx.write("read-barriers.json", {"cases": {"H12": barriers}})
    ctx.write("frozen-views.json", {"cases": {"H09": views}})
    ctx.write('original-tool-views.json',{'original_source_commit':original_views['source_commit'],'oracle_sha256':hashlib.sha256((ctx.root/'fixtures/tool-results/v4-tool-views.json').read_bytes()).hexdigest(),'golden_cases':len(original_views['cases']),'native_views':views,'host_code_lookup_unchanged':True})
    from tests.harness.tool_call_isolation import run as isolated_calls
    ctx.write('tool-call-isolation.json',isolated_calls(ctx))
    built=subprocess.run([sys.executable,str(ctx.root/"ci/publish-contract.py"),"build","--out",str(ctx.output/"sdk-distributions"),"--verify-work",str(ctx.working/"artifact-sdk")],capture_output=True,text=True,timeout=120)
    ctx.write("artifact-sdk-build.json",{"exit_code":built.returncode,"stderr":built.stderr})
    ctx.equal("artifact candidate has independently verified SDK packages",built.returncode,0)
    binary=cargo_binary(ctx.root)
    return {
        "binary_sha256":hashlib.sha256(binary.read_bytes()).hexdigest(),
        "host_idl_sha256":hashlib.sha256((ctx.root/"sdk/rust/src/host-preview.json").read_bytes()).hexdigest(),
        "artifact_declaration_sha256":hashlib.sha256((ctx.root/"fixtures/tool-results/v4-original-declaration.json").read_bytes()).hexdigest(),
        "oracle_sha256":hashlib.sha256((ctx.root/"fixtures/tool-results/v4-original-pages.json").read_bytes()).hexdigest(),
        "validated_operations":["get","inspect","search","text","image-json-refusal"],
        "real_extension_consumers":False,
        "cases": {"H15": evidence},
        "source": "original SQLite and Rust owner with physical loopback tool calls",
    }
