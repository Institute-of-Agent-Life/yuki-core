"""Tool contract 41 on the real Rust owner: the 27 pinned tools on the paid wire, old names and
shapes refused before dispatch, two equal calls kept as two effects, the copy direction, and
retired Code history that stays readable and never runs."""

import hashlib
import importlib.util
import json
import os
import select
import shutil
import sqlite3
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.harness.service import Service, previous_schema
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))
UNDECLARED = {"ok": False, "error": "undeclared_tool", "message": "本轮没有声明这个工具，未执行。"}
# Names an earlier surface declared, each with arguments its own schema accepted. Upstream keeps the
# first 23 in the read-only RECORDED_TOOL_NAMES map; the rest left without a successor.
OLD_CALLS = [
    ("send_message", {"text": "旧名发送"}),
    ("web_read", {"url": "https://example.com/"}),
    ("recall_own_message", {"event_id": 1}),
    ("query_chat_history", {}),
    ("find_conversations", {"query": "Alice"}),
    ("get_group_members", {}),
    ("read_memory", {"view": "fact", "fact_id": 1}),
    ("memory_change", {"operation": "create", "new_content": "旧名写入"}),
    ("update_short_state", {"slot": 1, "text": "旧名短记"}),
    ("workspace_inspect", {"path": "a.png"}),
    ("inspect_conversation_attachment", {"event_id": 1, "attachment_index": 0}),
    ("save_conversation_attachment_to_workspace", {"event_id": 1, "attachment_index": 0}),
    ("read_tool_artifact", {"handle": "h"}),
    ("terminal_exec", {"command": "true"}),
    ("terminal_read", {"run_id": "r"}),
    ("terminal_control", {"run_id": "r", "action": "cancel"}),
    ("environment_status", {}),
    ("task_control", {"action": "list"}),
    ("subagent_start", {"goal": "旧名子任务"}),
    ("subagent_control", {"action": "list"}),
    ("automation_query", {}),
    ("automation_manage", {"action": "create"}),
    ("external_agent", {}),
    ("use_coding_agent", {}),
    ("get_coding_agents", {}),
    ("local_device", {}),
    ("run_python", {"code": "print(1)"}),
    ("environment_service", {}),
    ("execute_code", {"code": "send(text='x')"}),
    ("lookup_tools", {"query": "send"}),
    ("get_my_capabilities", {}),
    ("time_get_current", {}),
    ("history_query", {}),
    ("history_directory", {}),
    ("get", {"target": "k"}),
    ("put", {"target": "k", "value": 1}),
    ("complete", {"summary": "done"}),
]
CODE_INDEXES = ["sqlite_autoindex_code_children_1", "sqlite_autoindex_code_children_2",
                "sqlite_autoindex_code_children_3"]


def lever(ctx):
    spec = importlib.util.spec_from_file_location("tool_contract", ctx.root / "ci/v4/tool_contract.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def contract(ctx):
    """The contract read from the pinned upstream bytes, checked against CORE-062's oracle."""
    tool_contract = lever(ctx)
    ctx.equal("every upstream snapshot is the blob the A1 tree pins", tool_contract.verify_sources(), [])
    tampered = ctx.working / "tampered-sources"
    shutil.copytree(tool_contract.BASE, tampered)
    social = tampered / "sources/src/yuki/social/tools.py"
    social.write_bytes(social.read_bytes().replace(b"\"maxProperties\": 1", b"\"maxProperties\": 2", 1))
    ctx.equal("a changed upstream byte is refused", tool_contract.verify_sources(tampered),
              ["src/yuki/social/tools.py: blob " + tool_contract.git_blob(social.read_bytes())
               + " is not the pinned " + json.loads((tampered / "sources.lock.json").read_bytes())
               ["files"]["src/yuki/social/tools.py"]["blob_sha"]])
    pinned = tool_contract.extract()
    oracle = json.loads((ctx.root / "baseline/v4/delta-oracles/feature-parity-baseline.json").read_bytes())
    facts = {f["id"]: f for f in oracle["facts"]}
    ctx.equal("the extracted names are CORE-062's 27 built-in tools",
              sorted(t["name"] for t in pinned["tools"]), sorted(facts["builtin_tools"]["value"]))
    ctx.equal("the extracted contract is version 41", pinned["version"], facts["tool_contract_version"]["value"])
    golden = json.loads((ctx.root / "src/tools/contract-41.json").read_bytes())
    ctx.equal("the owner's packaged contract is the extraction", golden, pinned)
    return pinned


def qq_config(owner, model, *, web):
    owner.config(model, binding=False)
    extra = ('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n'
             f'[[qq.bots]]\nself_id="100"\nstage={json.dumps(owner.bot["assignment"])}\ntoken_env="CORE063_QQ"\n')
    if web:
        extra += ('\n[search]\nmode="native"\nstrategy="bridge"\nconnection_id="separate-model"\n'
                  'credential_namespace="search"\nmax_results=5\n[search.connection]\nprotocol="openai_responses"\n'
                  f'endpoint="{model.url.removesuffix("/v1/chat/completions")}/v1/responses"\nmodel="fixture"\n'
                  'name="Native"\nmerge_ms=0\nroot_slots=8\nmax_input_units=400000\nmax_output=1024\nnative_web_search=true\n')
    with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
        cfg.write(extra)


def results(wire, ids):
    found = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") in ids}
    order = [m["tool_call_id"] for m in wire["messages"] if m.get("tool_call_id") in ids]
    return found, order


def quiet(qq, seconds=0.4):
    return select.select([qq.socket], [], [], seconds)[0] == []


def wire_tools(wire):
    return {t["function"]["name"]: t["function"] for t in wire["tools"]}


def live(ctx, pinned):
    """QQ owner with web configured: the wire, two equal sends, and every refused shape."""
    owner = Owner(ctx, "kernel", 63)
    expected = {t["name"]: {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}
                for t in pinned["tools"]}
    evidence = {}
    with Recorder() as model:
        qq_config(owner, model, web=True)
        with owner.svc.running(environment={**os.environ, "CORE063_QQ": "kernel-fixture"}):
            qq = Peer(owner.svc.address, "100", "kernel-fixture")
            owner.until(lambda: owner.op("qq", "status", "100")["online"])
            event = owner.human("看一下工具", group=GROUP)
            wire, answer = owner.wire(model)
            declared = wire_tools(wire)
            ctx.equal("the paid wire declares exactly the pinned 27 tools", sorted(declared), sorted(expected))
            for name in sorted(expected):
                ctx.equal("the wire declaration of " + name + " is the pinned name, description and parameters",
                          declared[name], expected[name])
            for name in ["execute_code", "lookup_tools", "use_coding_agent", "get_coding_agents", "external_agent"]:
                ctx.check("the wire never declares " + name, name not in declared)
            evidence["wire"] = {"names": sorted(declared), "equal_to_pinned": True}

            # Two calls with the same arguments are two operations and two deliveries, paired in order.
            same = {"text": "同一句话"}
            reply(answer, calls=[call("same-1", "send", same), call("same-2", "send", same)])
            packets = []
            for index in range(2):
                packet = qq.receive()
                packets.append(packet)
                qq.send({"status": "ok", "retcode": 0, "data": {"message_id": 6300 + index}, "echo": packet["echo"]})
            ctx.equal("both equal sends reach QQ", [("同一句话" in json.dumps(p["params"], ensure_ascii=False)) for p in packets],
                      [True, True])
            wire, answer = owner.wire(model)
            sent, order = results(wire, {"same-1", "same-2"})
            ctx.equal("both results are paired in call order", order, ["same-1", "same-2"])
            ctx.check("both equal sends succeed as business data", all(r.get("ok") is not False for r in sent.values()))
            ctx.check("the two results are two deliveries, not one copied twice", sent["same-1"] != sent["same-2"])
            rows = owner.rows("SELECT o.operation_id,o.state,o.payload FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution"
                              " AND o.operation_id=i.operation_id WHERE i.call_id IN ('same-1','same-2') ORDER BY i.ordinal")
            ctx.equal("two confirmed operations with the same arguments", [(r[1], json.loads(r[2])) for r in rows],
                      [("confirmed", same), ("confirmed", same)])
            ctx.check("the two operations have distinct identities", rows[0][0] != rows[1][0])
            evidence["equal_calls"] = {"arguments": same, "operations": [r[0] for r in rows], "results": sent}

            space = owner.rows("SELECT id FROM contact_spaces WHERE space_key=?", GROUP)[0][0]
            refused = [call("old-" + name, name, args) for name, args in OLD_CALLS]
            shapes = [
                ("mixed-target", "send", {"text": "混给两个目标", "target": {"person_id": owner.actor, "space_id": space}}, "target"),
                ("old-target", "send", {"text": "旧形参", "target": {"kind": "space", "target_id": space}}, "target"),
                ("old-search", "web_search", {"query": "tea", "topic": "news"}, "topic"),
                ("old-memory-time", "search_memory", {"query": "tea", "start_at": "2026-11-01T00:00:00+08:00"}, "start_at"),
                ("memory-two-targets", "search_memory", {"query": "tea", "target": {"person_id": owner.actor, "self": True}}, "target"),
                ("old-chat-filter", "read_chat", {"event_kind": "message"}, "event_kind"),
            ]
            refused += [call(key, name, args) for key, name, args, _ in shapes]
            refused += [call("naive-since", "read_chat", {"since": "2026-11-01T00:00:00"}),
                        call("opaque-cursor", "read_chat", {"limit": 5, "cursor": 7})]
            reply(answer, calls=refused)
            wire, answer = owner.wire(model)
            ids = {c["id"] for c in refused}
            seen, order = results(wire, ids)
            ctx.equal("every refused call is paired in call order", order, [c["id"] for c in refused])
            retired = []
            for name, args in OLD_CALLS:
                ctx.equal("old name " + name + " is an undeclared tool", seen["old-" + name], UNDECLARED)
                retired.append({"name": name, "arguments": args, "result": seen["old-" + name]})
            for key, name, args, field in shapes:
                result = seen[key]
                ctx.equal(key + " is refused by the frozen schema", (result["ok"], result["error"]),
                          (False, "tool_input_validation_failed"))
                ctx.check(key + " names the offending parameter", field in result["message"])
            ctx.equal("a time without a zone is refused before reading",
                      (seen["naive-since"]["ok"], seen["naive-since"]["error"]), (False, "time_requires_timezone"))
            ctx.equal("a cursor must be the opaque string a result returned",
                      (seen["opaque-cursor"]["ok"], seen["opaque-cursor"]["error"]), (False, "tool_input_validation_failed"))
            states = owner.rows("SELECT o.state,json_extract(o.result,'$.dispatched') FROM model_tool_intents i JOIN operations o"
                                " ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.call_id IN (%s)"
                                % ",".join("?" * len(ids)), *sorted(ids))
            ctx.equal("no refused call was dispatched", sorted(set(states)), [("failed", 0)])
            ctx.check("no refused call reached QQ, under an old name or a successor", quiet(qq))
            reply(answer, "done")
            owner.finished(event)
            evidence["refused_shapes"] = {key: seen[key] for key, _, _, _ in shapes}
            evidence["time_and_cursor"] = {"naive-since": seen["naive-since"], "opaque-cursor": seen["opaque-cursor"]}
            qq.close()
    return evidence, retired


COPY_CASES = [
    ("copy-yuki", {"path": "notes/a.txt", "destination": "/workspace/b.txt"},
     {"source": {"path": "notes/a.txt"}, "destination": {"path": "/workspace/b.txt"}}),
    ("copy-from-device", {"path": "C:/Users/owner/a.txt", "device": "dev-1", "destination": "/workspace/a.txt"},
     {"source": {"path": "C:/Users/owner/a.txt", "device": "dev-1"}, "destination": {"path": "/workspace/a.txt"}}),
    ("copy-to-device", {"path": "/workspace/a.txt", "destination": "D:/inbox/a.txt", "to_device": "dev-2"},
     {"source": {"path": "/workspace/a.txt"}, "destination": {"path": "D:/inbox/a.txt", "device": "dev-2"}}),
    ("copy-device-to-device", {"path": "/tmp/a", "device": "dev-1", "destination": "/tmp/b", "to_device": "dev-2"},
     {"source": {"path": "/tmp/a", "device": "dev-1"}, "destination": {"path": "/tmp/b", "device": "dev-2"}}),
    ("copy-artifact", {"artifact_id": "art-1", "destination": "/workspace/x", "to_device": "dev-2"},
     {"source": {"artifact_id": "art-1"}, "destination": {"path": "/workspace/x", "device": "dev-2"}}),
    ("copy-attachment", {"event_id": 3, "attachment": 0, "destination": "/workspace/y"},
     {"source": {"event_id": 3, "attachment": 0}, "destination": {"path": "/workspace/y"}}),
]
COPY_REFUSED = [
    ("two-sources", {"path": "a", "artifact_id": "art-1", "destination": "b"}, "choose_one_source"),
    ("event-without-attachment", {"event_id": 3, "destination": "b"}, "choose_one_source"),
    ("attachment-without-event", {"attachment": 0, "destination": "b"}, "choose_one_source"),
    ("device-without-path", {"artifact_id": "art-1", "device": "dev-1", "destination": "b"}, "choose_one_source"),
    ("no-source", {"destination": "b"}, "choose_one_source"),
    ("old-destination-device", {"path": "a", "destination": "b", "destination_device": "dev-2"}, "tool_input_validation_failed"),
]
SANDBOX_CASES = [
    ("run-on-device", "run_command", {"command": "ls -la", "device": "dev-1", "tty": True},
     "terminal_exec", {"command": "ls -la", "device_id": "dev-1", "tty": True}),
    ("read-run", "read_command", {"id": "run-7", "cursor": "12", "wait_seconds": 1},
     "terminal_read", {"run_id": "run-7", "cursor": 12, "wait_seconds": 1}),
]


def effects(ctx):
    """An owner without web and with the synthetic effect peer: the copy direction and RPC methods."""
    owner = Owner(ctx, "effects", 63)
    with Recorder() as model:
        owner.config(model)
        with owner.svc.running():
            event = owner.human("复制文件")
            wire, answer = owner.wire(model)
            names = sorted(wire_tools(wire))
            pinned = [t["name"] for t in json.loads((ctx.root / "src/tools/contract-41.json").read_bytes())["tools"]]
            ctx.equal("without web the wire declares the other 25", names,
                      sorted(n for n in pinned if n not in ("web_search", "read_webpage")))
            calls = [call(key, "copy_file", args) for key, args, _ in COPY_CASES]
            calls += [call(key, "copy_file", args) for key, args, _ in COPY_REFUSED]
            calls += [call(key, name, args) for key, name, args, _, _ in SANDBOX_CASES]
            calls.append(call("bad-cursor", "read_command", {"id": "run-7", "cursor": "next"}))
            reply(answer, calls=calls)
            wire, answer = owner.wire(model)
            seen, _ = results(wire, {c["id"] for c in calls})
            delivered = {d["operation"]: d for d in model.deliveries}
            operation = dict(owner.rows("SELECT i.call_id,i.operation_id FROM model_tool_intents i WHERE i.call_id IN (%s)"
                                        % ",".join("?" * len(calls)), *[c["id"] for c in calls]))
            cases = []
            for key, args, typed in COPY_CASES:
                sent = delivered.get(operation[key])
                ctx.equal(key + " reaches the effect provider as copy_file", sent and sent["tool"], "copy_file")
                ctx.equal(key + " keeps device on the source and to_device on the destination", sent["arguments"], typed)
                ctx.check(key + " result is business data", seen[key].get("ok") is not False)
                cases.append({"case": key, "arguments": args, "typed_request": sent["arguments"], "result": seen[key]})
            for key, args, error in COPY_REFUSED:
                ctx.equal(key + " is refused as " + error, (seen[key]["ok"], seen[key]["error"]), (False, error))
                ctx.check(key + " never reaches the effect provider", operation[key] not in delivered)
                cases.append({"case": key, "arguments": args, "result": seen[key]})
            methods = []
            for key, name, args, method, wire_args in SANDBOX_CASES:
                sent = delivered.get(operation[key])
                ctx.equal(name + " runs as the Manager method " + method, sent and sent["tool"], method)
                ctx.equal(name + " translates its arguments to the method's wire", sent["arguments"], wire_args)
                methods.append({"tool": name, "method": method, "arguments": args, "wire_arguments": sent["arguments"]})
            ctx.equal("a cursor that is not a returned one is refused",
                      (seen["bad-cursor"]["ok"], seen["bad-cursor"]["error"]), (False, "invalid_cursor"))
            ctx.check("a refused cursor never reaches the provider", operation["bad-cursor"] not in delivered)
            reply(answer, "done")
            owner.finished(event)
    return cases, methods


def code_history(ctx):
    """A reader-63 store holding Code composition state upgrades without losing a fact, and never runs it."""
    svc = Service(ctx, ctx.working / "code-history")
    previous_schema(ctx, svc.data, 63)
    (svc.data / "SOUL.md").write_text("Fixed public character.", encoding="utf-8")
    store = svc.data / "core.sqlite"
    with closing(sqlite3.connect(store)) as db:
        db.executescript("""
            INSERT INTO executions(id,source,original_actor,state) VALUES('x-code',9001,'p-code','held');
            INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)
              VALUES('x-code','op-parent','external','execute_code','{"code":"send(text=\\"历史\\")"}','unknown',NULL);
            INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state,result)
              VALUES('x-code','op-child-0','external','send','{"text":"历史子调用"}','op-parent',0,'confirmed','{"state":"confirmed"}');
            INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state,result)
              VALUES('x-code','op-child-1','external','send','{"text":"未进入的历史子调用"}','op-parent',1,'intent',NULL);
            INSERT INTO host_calls(handle,plugin,revision,generation,execution,operation,method,args,state)
              VALUES('h-code','code_a','r1','g1','x-code','op-parent','code.run','{}','unknown');
            INSERT INTO code_parents(handle,execution,operation,contract,checkpoint,next_ordinal,feed_index,snapshot)
              VALUES('h-code','x-code','op-parent','opaque-conformance-v1',1,2,0,'snap-1');
            INSERT INTO code_snapshots(handle,id,sha256,size,codec,complete,bytes)
              VALUES('h-code','snap-1','00',2,'opaque',1,x'0102');
            INSERT INTO code_children(handle,ordinal,execution,operation,feed_index,engine_call_id,snapshot,checkpoint,admitted_at,receipt)
              VALUES('h-code',0,'x-code','op-child-0',0,'engine-0','snap-1',1,1,'{"state":"confirmed"}');
            INSERT INTO code_children(handle,ordinal,execution,operation,feed_index,engine_call_id,snapshot,checkpoint,admitted_at,receipt)
              VALUES('h-code',1,'x-code','op-child-1',0,'engine-1','snap-1',1,2,NULL);
        """)
        db.commit()

    def facts():
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
            return {table: db.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
                    for table in ("operations", "host_calls", "code_parents", "code_snapshots", "code_children")}

    before = facts()
    migrated = svc.command("migrate")
    ctx.equal("the store upgrades past reader 63", migrated["schema_version"] > 63, True)
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
        indexes = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='code_children' ORDER BY name")]
        trigger = db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name='erase_code_sources'").fetchone()[0]
        generic = db.execute("SELECT count(*) FROM sqlite_master WHERE type='index' AND name='sqlite_autoindex_operations_2'").fetchone()[0]
    ctx.equal("the Code-only child ordinal, engine call and operation uniqueness are dropped",
              [i for i in CODE_INDEXES if i in indexes], [])
    ctx.equal("the generic operation parent and ordinal uniqueness stays", generic, 1)
    ctx.equal("every historical Code fact survives the upgrade unchanged", facts(), before)
    ctx.equal("the Code privacy reader stays", trigger, 1)
    with Recorder() as model:
        with (svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(f'\n[main]\nendpoint="{model.url}"\nbinding_endpoint="{model.url.removesuffix("/v1/chat/completions")}/binding"\n'
                      'model="fixture"\nname="Yuki"\nmax_output=128\nroot_slots=8\nmax_input_units=4000000\nmerge_ms=2\n')
        with svc.running():
            health = svc.command("operator", "database-info")
            ctx.check("the upgraded store opens for service", health["schema_version"] == migrated["schema_version"])
        ctx.equal("a running owner never dispatches a historical Code child", model.deliveries, [])
    ctx.equal("historical Code operations keep their unknown and pending states after service", facts(), before)
    code = svc.data / "yuki.toml"
    code.write_text(code.read_text(encoding="utf-8").replace('merge_ms=2\n', 'merge_ms=2\ncode_tool="code_a"\n'), encoding="utf-8")
    refused = svc.command("migrate", accepted=False)
    ctx.check("a Code runtime can no longer be configured", "code_tool" in refused)
    with closing(sqlite3.connect(store)) as db:
        db.execute("INSERT INTO invalidated_sources(source,subject,watermark) VALUES(9001,'p-code',1)")
        db.commit()
        erased = (db.execute("SELECT bytes FROM code_snapshots").fetchall(), db.execute("SELECT receipt FROM code_children ORDER BY ordinal").fetchall())
    ctx.equal("erasing the source still clears retained Code snapshots and receipts", erased, ([(None,)], [(None,), (None,)]))
    return {"reader": migrated["schema_version"], "retained": {k: len(v) for k, v in before.items()},
            "dropped_indexes": CODE_INDEXES, "remaining_indexes": indexes, "dispatched": model.deliveries,
            "states": [r[7] for r in before["operations"]], "code_tool_refusal": refused}


def review(ctx):
    path = ctx.root / "baseline/v4/tool-kernel-41/domain-source-review.json"
    body = json.loads(path.read_bytes())
    rulings = (ctx.root / "docs/taskbook/v4.1/上游差異與重構裁決表-v4.1.md").read_text(encoding="utf-8")
    numbers = [p["number"] for p in body["pull_requests"]]
    ctx.equal("the review covers every PR the card names", numbers, [576, 579, 580, 583, 600, 717])
    for pr in body["pull_requests"]:
        ctx.check(f"#{pr['number']} merge commit is the one the rulings pin", pr["merge_commit"] in rulings)
        for finding in pr["findings"]:
            ctx.check(f"#{pr['number']} finding has a verified or pending status with its reason",
                      finding["status"] == "verified" or (finding["status"] == "pending" and finding.get("reason")))
    lock = json.loads((ctx.root / "baseline/v4/upstream-0171.lock.json").read_bytes())
    pinned = {m["version"]: m["blob_sha"] for m in lock["migrations"]}
    ctx.equal("the reviewed migration is the pinned 0167", body["migrations"][0]["blob_sha"], pinned["0167"])
    return body


def run(ctx):
    pinned = contract(ctx)
    evidence, retired = live(ctx, pinned)
    copies, methods = effects(ctx)
    history = code_history(ctx)
    source = review(ctx)
    ctx.write("tool-contract-41.json", {
        "version": pinned["version"], "source": pinned["source"], "assumed": pinned["assumed"],
        "sha256": hashlib.sha256(json.dumps(pinned, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        "tools": [{k: t[k] for k in ("name", "namespace", "effect", "result_cacheable")} for t in pinned["tools"]],
        "observed": evidence})
    ctx.write("tool-name-retirement.json", {"undeclared": retired, "manager_methods": methods,
                                             "retired_code_history": history})
    ctx.write("copy-direction-cases.json", {"cases": copies})
    ctx.write("domain-source-review.json", source)
