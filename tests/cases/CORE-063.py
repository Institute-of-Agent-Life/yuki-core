"""Tool contract 42 on the real Rust owner: the 29 pinned tools on the paid wire, old names and
shapes refused before dispatch, two equal calls kept as two effects, legal calls that reach their
backends and feed the next call, built-ins an installed Manager backs, reserved names, and retired
Code history that stays readable and never runs."""

import base64
import hashlib
import importlib.util
import json
import os
import queue
import select
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.harness.service import Service, previous_schema
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))


def undeclared(name):
    """Upstream's services/agent_runner.py `_undeclared`: the name, and nothing more."""
    return {"ok": False, "error": "tool_not_declared", "message": f"没有名为 {name} 的工具；只调用当前声明的工具。"}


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
    ctx.equal("every upstream snapshot is the blob the main tree pins", tool_contract.verify_sources(), [])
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
    ctx.equal("main adds draw and yuki to the historical tool set",
              sorted(t["name"] for t in pinned["tools"]), sorted([*facts["builtin_tools"]["value"], "draw", "yuki"]))
    ctx.equal("the extracted contract is version 42", [facts["tool_contract_version"]["value"], pinned["version"]], [41, 42])
    golden = json.loads((ctx.root / "src/tools/contract-42.json").read_bytes())
    ctx.equal("the owner's packaged contract is the extraction", golden, pinned)
    return pinned


OTHER_SPACE = "00000000-0000-4000-8000-0000000000ff"
# The Manager methods the test plugin installs, each backing a built-in.
# Command tools need an active Work and the terminal.work grant; CORE-032's terminal Work runs them.
METHODS = ["environment_status", "computer_action", "workspace_copy", "workspace_media_read"]
PAGE = "https://example.com/original"
PAGE_TEXT = "乌龙茶每斤 128 元"
CITED = "https://example.com/cited"
SECRET = "page-reader-secret"
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d4944415478da63f8ffff3f0005fe02fea7d6a4"
                    "000000000049454e44ae426082")
# copy_file calls that name no single source, or an old parameter, each with the code that refuses it.
COPY_REFUSED = [
    ("two-sources", {"path": "a", "artifact_id": "art-1", "destination": "b"}, "choose_one_source"),
    ("event-without-attachment", {"event_id": 3, "destination": "b"}, "choose_one_source"),
    ("attachment-without-event", {"attachment": 0, "destination": "b"}, "choose_one_source"),
    ("device-without-path", {"artifact_id": "art-1", "device": "dev-1", "destination": "b"}, "choose_one_source"),
    ("no-source", {"destination": "b"}, "choose_one_source"),
    ("old-destination-device", {"path": "a", "destination": "b", "destination_device": "dev-2"}, "tool_input_validation_failed"),
]


def card(ctx, name):
    spec = importlib.util.spec_from_file_location(name, ctx.root / "tests/cases" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def qq_config(owner, model, bridge, search):
    owner.config(model, "result_page_budget=1200\n", binding=False)
    extra = ('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n'
             f'[[qq.bots]]\nself_id="100"\nstage={json.dumps(owner.bot["assignment"])}\ntoken_env="CORE063_QQ"\n')
    extra += search.cfg(bridge, "openai_responses")
    path = owner.svc.data / "yuki.toml"
    # One live turn walks every round below, more model requests than Owner's eight root slots.
    path.write_text(path.read_text(encoding="utf-8").replace("root_slots=8\n", "root_slots=24\n") + extra,
                    encoding="utf-8")


def results(wire, ids):
    found = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") in ids}
    order = [m["tool_call_id"] for m in wire["messages"] if m.get("tool_call_id") in ids]
    return found, order


def quiet(qq, seconds=0.4):
    return select.select([qq.socket], [], [], seconds)[0] == []


def wire_names(wire):
    """Every declared name as the wire lists it: a duplicate entry stays a second entry."""
    return [t["function"]["name"] for t in wire["tools"]]


def wire_tools(wire):
    return {t["function"]["name"]: t["function"] for t in wire["tools"]}


def calm(owner, model, text):
    """One ordinary group message that the model answers without a tool, so history has neighbours."""
    event = owner.human(text, group=GROUP)
    _, answer = owner.wire(model)
    reply(answer, "")
    owner.finished(event)
    return event


def live(ctx, pinned):
    """QQ owner with web configured: the wire, two equal sends, every refused shape, and the results
    of contract-42 calls that feed the next call."""
    owner = Owner(ctx, "kernel", 63)
    search = card(ctx, "CORE-024")
    expected = {t["name"]: {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}
                for t in pinned["tools"]}
    evidence = {}
    with Recorder() as model, Recorder("/v1/responses") as bridge:
        qq_config(owner, model, bridge, search)
        environment = {**os.environ, "CORE063_QQ": "kernel-fixture", "YUKI_FIXTURE_SEARCH": "fixture-search"}
        with owner.svc.running(environment=environment):
            qq = Peer(owner.svc.address, "100", "kernel-fixture")
            owner.until(lambda: owner.op("qq", "status", "100")["online"])
            first = calm(owner, model, "早上好")
            calm(owner, model, "今天喝什么茶")
            event = owner.human("看一下工具", group=GROUP)
            wire, answer = owner.wire(model)
            names = wire_names(wire)
            ctx.equal("the paid wire declares exactly the pinned 29 tools", sorted(names), sorted(expected))
            declared = wire_tools(wire)
            for name in sorted(expected):
                ctx.equal("the wire declaration of " + name + " is the pinned name, description and parameters",
                          declared.get(name), expected[name])
            for name in ["execute_code", "lookup_tools", "use_coding_agent", "get_coding_agents", "external_agent"]:
                ctx.check("the wire never declares " + name, name not in names)
            evidence["wire"] = {"names": names, "equal_to_pinned": True}
            devices = [declared[name]["parameters"]["properties"]["device"]["description"]
                       for name in ("run_command", "get_environment", "computer", "browser")]
            told = "the declarations say where a device ID comes from, what a missing tab gives and what steer needs"
            ctx.check(told, all("get_tasks" in text and "agents" in text for text in devices)
                      and "get_tasks" in declared["get_environment"]["description"]
                      and "tab_not_found" in declared["browser"]["description"]
                      and all(word in declared["message_task"]["description"] for word in ("steer", "capabilities")))
            ctx.witness("tests/integration/test_tool_intent_873_e2e.py::test_declarations_name_their_targets_and_discovery", told)
            controls = {"get_tasks", "manage_task", "message_task", "set_short_note", "start_subtask", "wait"}
            surface = "no retired name is declared, and every tool but the Work controls has its namespace and effect"
            ctx.check(surface, not {name for name, _ in OLD_CALLS} & set(names)
                      and all(t["namespace"] and t["effect"] for t in pinned["tools"] if t["name"] not in controls)
                      and {"event_id", "conversation_id", "previous_id"} <= set(declared["manage_task"]["parameters"]["properties"]))
            ctx.witness("tests/integration/test_tool_surface_cutover_e2e.py::test_offline_app_freezes_exactly_the_new_tool_surface",
                        "the paid wire declares exactly the pinned 29 tools", surface)

            reply(answer, calls=[call("management", "yuki", {"command": "status"}),
                                 call("drawing", "draw", {"prompt": "一朵花"}),
                                 call("private", "run_command", {"command": "true", "secrets": ["DEMO"]})])
            wire, answer = owner.wire(model)
            changes, order = results(wire, {"management", "drawing", "private"})
            ctx.equal("new calls settle in order", order, ["management", "drawing", "private"])
            ctx.equal("management reads live owner health", changes["management"]["ready"], True)
            ctx.equal("no provider means no generated media", changes["drawing"]["error"], "no_image_model")
            ctx.equal("no private bindings leave the owner", changes["private"]["error"], "private_input_unavailable")
            evidence["main_changes"] = changes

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
            ids = [c["id"] for c in refused]
            seen, order = results(wire, set(ids))
            ctx.equal("every refused call is paired in call order", order, ids)
            retired = []
            for name, args in OLD_CALLS:
                ctx.equal("old name " + name + " is an undeclared tool", seen["old-" + name], undeclared(name))
                retired.append({"name": name, "arguments": args, "result": seen["old-" + name]})
            for key, name, args, field in shapes:
                result = seen[key]
                ctx.equal(key + " is refused by the frozen schema", (result["ok"], result["error"]),
                          (False, "tool_input_validation_failed"))
                ctx.check(key + " names the offending parameter", field in result["message"])
            ctx.equal("a time without a zone is refused before reading",
                      (seen["naive-since"]["ok"], seen["naive-since"]["error"]), (False, "time_requires_timezone"))
            ctx.equal("a cursor that is not a string is refused by the schema",
                      (seen["opaque-cursor"]["ok"], seen["opaque-cursor"]["error"]), (False, "tool_input_validation_failed"))
            states = dict(owner.rows("SELECT i.call_id,o.state||':'||coalesce(json_extract(o.result,'$.dispatched'),'absent')"
                                     " FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution"
                                     " AND o.operation_id=i.operation_id WHERE i.call_id IN (%s)" % ",".join("?" * len(ids)), *ids))
            ctx.equal("no refused call was dispatched", [states.get(i) for i in ids], ["failed:0"] * len(ids))
            ctx.check("no refused call reached QQ, under an old name or a successor", quiet(qq))
            ctx.witness("tests/unit/test_send_tool_contract.py::test_retired_send_name_cannot_create_a_new_social_delivery",
                        "old name send_message is an undeclared tool", "no refused call was dispatched",
                        "no refused call reached QQ, under an old name or a successor")
            evidence["refused_shapes"] = {key: seen[key] for key, _, _, _ in shapes}
            evidence["time_and_cursor"] = {"naive-since": seen["naive-since"], "opaque-cursor": seen["opaque-cursor"]}

            unprovided = [call("unprovided-run", "run_command", {"command": "ls", "device": "dev-1"}),
                          call("unprovided-copy", "copy_file", {"path": "a.txt", "destination": "D:/a.txt", "to_device": "dev-2"}),
                          call("unprovided-view", "view_file", {"path": "C:/a.txt", "device": "dev-1"}),
                          call("unprovided-send", "send", {"text": "附件", "file": {"path": "C:/a.txt", "device": "dev-1"}})]
            reply(answer, calls=unprovided)
            wire, answer = owner.wire(model)
            alone, _ = results(wire, {c["id"] for c in unprovided})
            for c in unprovided:
                ctx.equal(c["id"] + " is not supported where no provider is installed",
                          (alone[c["id"]].get("ok"), alone[c["id"]].get("error")), (False, "not_supported"))
            ctx.check("no unprovided call reached QQ", quiet(qq))
            evidence["unprovided"] = alone

            # A file named by its path is frozen from the root view_file reads, and QQ receives the
            # frozen version.
            tea = owner.svc.data / "media-inputs" / "tea.png"
            tea.write_bytes(PNG)
            reply(answer, calls=[call("send-path", "send", {"file": {"path": "tea.png"}})])
            ctx.check("a file named by its path reaches QQ", not quiet(qq, 8))
            packet = qq.receive()
            tea.write_bytes(b"changed after the send")
            qq.send({"status": "ok", "retcode": 0, "data": {"message_id": 6310}, "echo": packet["echo"]})
            ctx.check("QQ receives the file's bytes as they were when the send froze them",
                      "base64://" + base64.b64encode(PNG).decode() in json.dumps(packet["params"]))
            wire, answer = owner.wire(model)
            by_path, _ = results(wire, {"send-path"})
            ctx.check("the send by path succeeds as business data", by_path["send-path"].get("ok") is not False)
            ctx.equal("the send keeps the version frozen from the path, not the file as it is now",
                      owner.rows("SELECT v.digest,v.kind FROM media_versions v JOIN model_tool_intents i ON i.execution=v.execution"
                                 " AND i.operation_id=v.operation WHERE i.call_id='send-path'"),
                      [(hashlib.sha256(PNG).hexdigest(), "image")])
            evidence["send_path"] = by_path["send-path"]
            evidence["chain"] = chain(ctx, owner, model, bridge, search, answer, first, space, qq)
            owner.finished(event)
            qq.close()
    return evidence, retired


def chain(ctx, owner, model, bridge, search, answer, first, space, qq):
    """Legal contract-42 calls reach their backends, and each result feeds the next call."""
    calls = [
        call("page-1", "read_chat", {"limit": 1}),
        call("around", "read_chat", {"around": first, "context": 1}),
        call("long", "read_chat", {"limit": 20}),
        call("memory-speaker", "save_memory", {"content": "喜欢乌龙茶", "target": {"person_id": owner.actor}}),
        call("memory-group", "save_memory", {"content": "这个群每周五一起喝茶", "target": {"space_id": space}}),
        call("memory-elsewhere", "save_memory", {"content": "别处的群约定", "target": {"space_id": OTHER_SPACE}}),
        call("memory-list", "search_memory", {}),
        call("dated-search", "web_search", {"query": "tea", "since": "2026-11-01T18:00:00Z",
                                            "until": "2026-11-03T00:00:00+08:00"}),
        call("read-page", "read_webpage", {"url": PAGE, "question": "价格"}),
        call("read-empty", "read_webpage", {"url": "https://example.com/empty"}),
        call("read-elsewhere", "read_webpage", {"url": "https://example.com/elsewhere"}),
        call("read-cited", "read_webpage", {"url": CITED, "question": "价格"}),
        call("read-credentials", "read_webpage", {"url": "https://reader:" + SECRET + "@example.com/private"}),
        call("read-loopback", "read_webpage", {"url": "http://127.0.0.1:8080/admin"}),
        call("memory-tool-ref", "save_memory", {"content": "引用工具结果", "target": {"person_id": owner.actor},
                                                "evidence": "tool_1", "quote": "茶"}),
        call("schedule", "manage_schedule", {"action": "create", "goal": "每天九点提醒大家喝水",
                                             "trigger": {"type": "daily", "hour": 9, "minute": 0}}),
        call("schedules", "get_schedules", {}),
        call("task", "manage_task", {"action": "start", "goal": "整理茶单"}),
        call("resume-neutral", "manage_task", {"action": "resume"}),
    ]
    reply(answer, calls=calls)
    searched = []
    # Each web call reaches the provider; answer every request until the model is asked again.
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline and model.wires.empty():
        try:
            raw, response = bridge.receive(timeout=0.5)
        except queue.Empty:
            continue
        searched.append(raw)
        if PAGE in raw:
            response.put((opened(PAGE, PAGE_TEXT), 0))
        elif "https://example.com/empty" in raw:
            response.put((opened("https://example.com/empty", ""), 0))
        elif CITED in raw:
            response.put((cited(CITED, PAGE_TEXT), 0))
        else:
            # web_search, and a page asked elsewhere: the provider proves only its own hit.
            response.put((search.source("openai_responses"), 0))
    wire, answer = owner.wire(model)
    seen, _ = results(wire, {c["id"] for c in calls})
    ctx.write("chain-results.json", {"results": seen, "search_requests": searched})
    # Of a page over the budget, `data` holds the keys that still fit (capabilities/results.py:463-494).
    seen["page-1"] = {**(seen["page-1"].get("data") or {}), **seen["page-1"]}
    first_page = seen["page-1"]
    ctx.check("a read_chat page returns its next_cursor as the string the next call takes",
              isinstance(first_page.get("next_cursor"), str) and first_page["next_cursor"] != "")
    around = seen["around"]
    facts = owner.rows("SELECT f.kind,f.person,f.space,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id ORDER BY f.number")
    ctx.check("save_memory about the speaker succeeds", seen["memory-speaker"].get("ok") is not False)
    ctx.check("save_memory about the speaker writes a person fact for that person",
              ("person", owner.actor, None, "喜欢乌龙茶") in facts)
    ctx.check("save_memory about this group writes a group fact", seen["memory-group"].get("ok") is not False
              and any(f[0] == "group" and f[3] == "这个群每周五一起喝茶" for f in facts))
    ctx.equal("save_memory naming another group is refused, never written to this one",
              (seen["memory-elsewhere"].get("ok"), [f for f in facts if f[3] == "别处的群约定"]), (False, []))
    ctx.check("search_memory with no arguments lists memories", seen["memory-list"].get("ok") is not False)
    dated = next((raw for raw in searched if "tea" in raw and "example.com" not in raw), "")
    ctx.equal("web_search sends since and until as UTC+8 days with until exclusive",
              ["2026-11-01" in dated, "2026-11-02" in dated, "2026-11-03" in dated], [False, True, False])
    ctx.check("read_webpage reaches the configured web provider with its URL",
              any("https://example.com/original" in raw for raw in searched))
    page = seen["read-page"]
    ctx.equal("read_webpage extracts the page it was asked for",
              (page.get("status"), page.get("url"), page.get("content"), [s.get("url") for s in page.get("sources", [])]),
              ("complete", PAGE, PAGE_TEXT, [PAGE]))
    ctx.equal("a page opened without any text read is not complete",
              (seen["read-empty"].get("status"), "content" in seen["read-empty"]), ("partial", False))
    ctx.equal("a search hit on another URL is not the page asked for",
              (seen["read-elsewhere"].get("status"), seen["read-elsewhere"].get("sources")), ("no_page_evidence", []))
    ctx.equal("a page only cited, never opened, is not complete and carries no content",
              (seen["read-cited"].get("status"), "content" in seen["read-cited"]), ("partial", False))
    for key, sent in (("read-credentials", SECRET), ("read-loopback", "127.0.0.1:8080")):
        ctx.equal(key + " is refused as not a public URL", (seen[key].get("ok"), seen[key].get("error")),
                  (False, "invalid_url"))
        ctx.check(key + " never reaches the web provider", not any(sent in raw for raw in searched))
    ctx.check("no web source carries an empty snippet",
              all(s.get("snippet") != "" for r in (seen["dated-search"], page) for s in r.get("sources", [])))
    ctx.equal("a person's turn cannot cite a tool result as memory evidence",
              (seen["memory-tool-ref"].get("ok"), seen["memory-tool-ref"].get("error")), (False, "unsupported_evidence_reference"))
    created = seen["schedule"]
    ctx.equal("manage_schedule create confirms a persisted id",
              (created.get("confirmation"), isinstance(created.get("id"), int)), ("persisted", True))
    listed = seen["schedules"]
    ctx.check("get_schedules lists schedules, the created one among them",
              isinstance(listed.get("schedules"), list) and any(s.get("id") == created.get("id") for s in listed["schedules"]))
    task = seen["task"]
    ctx.check("manage_task start registers the task", task.get("ok") is not False)
    ctx.equal("resume without an id is refused while a task is current",
              (seen["resume-neutral"].get("ok"), seen["resume-neutral"].get("error")),
              (False, "resume_requires_neutral_foreground"))
    long = seen["long"]
    ctx.check("a truncated result offers read_more", long.get("truncated") is True and bool(long.get("read_more")))
    # capabilities/results.py:398-402: a list, one read_result call for each place that goes on.
    read_more = (long.get("read_more") or [{}])[0]
    ctx.check("read_more holds only read_result parameters",
              all(set(item) == {"handle", "path", "cursor"} and item["handle"] == long["artifact_handle"]
                  for item in long.get("read_more") or [{}]))
    second = [call("page-2", "read_chat", {"limit": 1, "cursor": first_page.get("next_cursor")}),
              call("more", "read_result", read_more)]
    # Over the result budget, the around page is itself behind read_more: read its count there.
    if around.get("truncated") is True:
        second.append(call("around-after", "read_result", {"handle": around.get("artifact_handle"),
                                                            "path": ["after"]}))
    reply(answer, calls=second)
    wire, answer = owner.wire(model)
    more, _ = results(wire, {c["id"] for c in second})
    after = more["around-after"].get("value") if "around-after" in more else around.get("after")
    ctx.check("around with context returns the anchor's neighbours", isinstance(after, int) and after >= 1)
    ctx.write("chain-next.json", more)
    more["page-2"] = {**(more["page-2"].get("data") or {}), **more["page-2"]}
    # Over the result budget a page shows only a preview; the cursor it hands on still moves.
    ctx.check("the next read_chat page continues from the cursor", more["page-2"].get("ok") is not False
              and (more["page-2"].get("next_cursor"), more["page-2"].get("events"))
              != (first_page.get("next_cursor"), first_page.get("events")))
    ctx.check("read_result reads what read_more named", more["more"].get("ok") is not False)
    following = more["more"].get("next_cursor")
    if following is not None:
        ctx.check("read_result returns its next_cursor as a string", isinstance(following, str))
        reply(answer, calls=[call("more-2", "read_result", {**read_more, "cursor": following})])
        wire, answer = owner.wire(model)
        last, _ = results(wire, {"more-2"})
        ctx.check("read_result continues from its own next_cursor", last["more-2"].get("ok") is not False)
    reply(answer, "done")
    return {"results": seen, "next": more, "search_requests": len(searched)}


def cited(url, text):
    """A Responses answer that only searched: the page is a hit and a citation, never opened."""
    return {"status": "completed", "output": [
        {"id": "search", "type": "web_search_call", "status": "completed",
         "action": {"type": "search", "sources": [{"url": url, "title": "hit"}]}},
        {"id": "message", "type": "message", "status": "completed",
         "content": [{"type": "output_text", "text": text, "annotations": [{"type": "url_citation", "url": url}]}]}],
        "usage": {"input_tokens": 4, "output_tokens": 2}}


def opened(url, text):
    """A Responses answer that opened one page and, when given, read text from it."""
    output = [{"id": "open", "type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": url}}]
    if text:
        output.append({"id": "message", "type": "message", "status": "completed",
                       "content": [{"type": "output_text", "text": text, "annotations": []}]})
    return {"status": "completed", "output": output, "usage": {"input_tokens": 4, "output_tokens": 2}}


def self_memory(ctx):
    """A SELF turn saves its own memory from this turn's tool_N with a verbatim quote the model saw
    there. Without a quote, with one the result does not hold, with an event ID or for another
    subject it is refused, and the turn goes on."""
    owner = Owner(ctx, "self-memory", 63)
    with Recorder() as model:
        owner.config(model, binding=False)
        with owner.svc.running():
            said = calm(owner, model, "乌龙茶今年涨价了")
            entry = owner.rows("SELECT entry_id FROM events WHERE id=?", said)[0][0]
            owner.op("main", "register", "self", "tea-self", entry)
            execution = owner.op("main", "trigger", "tea-self", "review-1", json.dumps({"text": "回顾今天的群聊"}))["execution"]
            _, answer = owner.wire(model)
            reply(answer, calls=[call("look", "read_chat", {"limit": 5})])
            wire, answer = owner.wire(model)
            looked, _ = results(wire, {"look"})
            ctx.check("the SELF turn's read_chat shows the model the message it will quote",
                      "乌龙茶今年涨价了" in json.dumps(looked, ensure_ascii=False))
            saves = [call("self-save", "save_memory", {"content": "群里说乌龙茶涨价了", "target": {"self": True},
                                                        "evidence": "tool_1", "quote": "乌龙茶今年涨价了"}),
                     call("self-bare", "save_memory", {"content": "没有证据", "target": {"self": True}}),
                     call("self-wrong-quote", "save_memory", {"content": "引文不符", "target": {"self": True},
                                                              "evidence": "tool_1", "quote": "红茶降价了"}),
                     call("self-unseen", "save_memory", {"content": "同批结果", "target": {"self": True},
                                                         "evidence": "tool_2", "quote": "乌龙茶今年涨价了"}),
                     call("self-event", "save_memory", {"content": "事件作证", "target": {"self": True},
                                                        "evidence": said, "quote": "乌龙茶今年涨价了"}),
                     call("self-person", "save_memory", {"content": "替别人记", "target": {"person_id": owner.actor},
                                                         "evidence": "tool_1", "quote": "乌龙茶今年涨价了"})]
            reply(answer, calls=saves)
            owner.until(lambda: owner.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", execution)
                        or not model.wires.empty())
            ctx.equal("a SELF turn that saves memory is never held", owner.rows(
                "SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id=?", execution),
                [("running", None)])
            wire, answer = owner.wire(model)
            seen, _ = results(wire, {c["id"] for c in saves})
            ctx.equal("a SELF turn saves its own memory from this turn's tool result and a verbatim quote",
                      (seen["self-save"].get("ok") is not False,
                       owner.rows("SELECT f.kind FROM memory_facts f JOIN memory_versions v ON v.fact=f.id WHERE v.body=?", "群里说乌龙茶涨价了")),
                      (True, [("self",)]))
            ctx.equal("the SELF fact keeps the seen tool result and the quote as its evidence, with no person as author",
                      owner.rows("SELECT e.kind,e.author,e.quote FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact"
                                 " WHERE f.created_execution=?", execution), [("tool", None, "乌龙茶今年涨价了")])
            ctx.equal("a SELF save without a tool quote is refused",
                      (seen["self-bare"].get("ok"), seen["self-bare"].get("error")), (False, "initiative_tool_evidence_required"))
            ctx.equal("a SELF quote the tool result does not hold is refused",
                      (seen["self-wrong-quote"].get("ok"), seen["self-wrong-quote"].get("error")),
                      (False, "evidence_quote_not_in_tool_receipt"))
            for key, error, why in (("self-unseen", "unsupported_evidence_reference", "a result the model had not yet seen"),
                                    ("self-event", "initiative_tool_evidence_required", "an event ID"),
                                    ("self-person", "memory_target_scope_mismatch", "another subject than SELF")):
                ctx.equal("a SELF save citing " + why + " is refused" if key != "self-person"
                          else "a SELF save for " + why + " is refused",
                          (seen[key].get("ok"), seen[key].get("error")), (False, error))
            ctx.equal("only the one SELF fact is written", owner.rows(
                "SELECT count(*) FROM memory_facts WHERE created_execution=?", execution), [(1,)])
            reply(answer, "done")
            owner.until(lambda: owner.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
    return {"looked": looked, "saved": seen}


def plugin_tool(name):
    return (f'[[plugins.tools]]\nname="{name}"\ndescription="Manager {name}"\ncacheable=false\n'
            'parallel_read=false\nschema={type="object"}\n')


def http_json(owner, path, token=None, body=None):
    """One call to the owner's HTTP API, as a paired device makes it."""
    headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
    request = urllib.request.Request("http://" + owner.svc.address + path, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=8) as r:
        value = json.load(r)
    return value.get("data", value)


def pair(owner, person):
    """A connector device paired over HTTP for `person`: the owner's record of whose computer it is."""
    code = owner.op("personal", "issue", person, str(uuid.uuid4()), "connector")["code"]
    return http_json(owner, "/agents/v1/pair", body={"code": code, "device_label": "tea computer"})


class Manager:
    """A Manager plugin the test answers: each Host tool.call lands as call-<handle>.json."""

    def __init__(self, owner, folder):
        self.owner, self.folder, self.seen, self.seq = owner, folder, set(), 100
        folder.mkdir(exist_ok=True)

    def config(self, ctx, tools, grants='["tool.call","forget.owner"]', plugin="manager"):
        argv = json.dumps([str(ctx.root / "tests/peers/terminal/consumer.py"), str(self.folder),
                           str(ctx.root / "sdk/python")])
        return (f'\n[[plugins]]\nid="{plugin}"\nnamespace="{plugin}"\nprogram={json.dumps(sys.executable)}\n'
                f'args={argv}\ngrants={grants}\n' + "".join(plugin_tool(t) for t in tools))

    def take(self):
        def new():
            return next((f for f in sorted(self.folder.glob("call-*.json")) if f.name not in self.seen), None)
        found = self.owner.until(new)
        self.seen.add(found.name)
        return json.loads(found.read_bytes())

    def answer(self, frame, data):
        self.seq += 1
        out = self.folder / ("cmd-" + str(self.seq) + ".json")
        out.with_suffix(".tmp").write_text(json.dumps({"id": frame["id"], "reply": {"ok": True, "data": data}}))
        out.with_suffix(".tmp").replace(out)

    def rpc(self, method, params):
        """One call the plugin makes to the Host; the Host's answer frame."""
        self.seq += 1
        out = self.folder / ("cmd-" + str(self.seq) + ".json")
        out.with_suffix(".tmp").write_text(json.dumps({"id": self.seq, "method": method, "params": params}))
        out.with_suffix(".tmp").replace(out)
        answered = self.folder / ("out-" + str(self.seq) + ".json")
        self.owner.until(answered.is_file)
        return json.loads(answered.read_bytes())


def direct_page(ctx):
    """An installed reader can open historical public URLs without enabling search."""
    owner = Owner(ctx, "page-reader", 63)
    peer = Manager(owner, ctx.working / "page-peer")
    with Recorder() as model:
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["webpage_read"], plugin="web-fetch"))
        with owner.svc.running():
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            event = owner.human("读一下之前的茶单")
            wire, answer = owner.wire(model)
            names = wire_names(wire)
            ctx.equal("direct page access declares no search or private reader RPC",
                      [n for n in names if n in {"web_search", "read_webpage", "webpage_read"}],
                      ["read_webpage"])
            refused = [
                call("no-url", "read_webpage", {}),
                call("extra-page", "read_webpage", {"url": PAGE, "query": "x"}),
                call("local-page", "read_webpage", {"url": "http://127.0.0.1/"}),
                call("hidden-reader", "webpage_read", {"url": PAGE}),
            ]
            reply(answer, calls=refused)
            wire, answer = owner.wire(model)
            errors, _ = results(wire, {c["id"] for c in refused})
            ctx.check("malformed, local and undeclared reads never reach the plugin",
                      set(errors) == {c["id"] for c in refused} and not list(peer.folder.glob("call-*.json"))
                      and all(v.get("ok") is False for v in errors.values()))
            observed = []
            for key, args in [("page-history", {"url": PAGE}), ("page-query", {"url": PAGE, "question": "茶价"})]:
                reply(answer, calls=[call(key, "read_webpage", args)])
                frame = peer.take()
                params = frame["params"]
                ctx.equal(key + " sends only the original page arguments to the installed reader",
                          [params["name"], params["arguments"]], ["webpage_read", args])
                data = {"sources": [{"url": PAGE, "relevant_content": PAGE_TEXT}], "partial_failure": False}
                peer.answer(frame, data)
                wire, answer = owner.wire(model)
                seen, _ = results(wire, {key})
                ctx.equal(key + " returns the actual page evidence to the model", seen[key]["sources"], data["sources"])
                observed.append({"params": args, "sources": seen[key]["sources"]})
            reply(answer, "done")
            owner.finished(event)
            ctx.equal("the page reader makes no extra model requests",
                      owner.rows("SELECT count(*) FROM model_requests"), [(4,)])
            return {"plugin": "web-fetch", "transport": "fixture", "calls": observed, "refused": errors}


def manager(ctx):
    """Built-in tools whose backend is an installed Manager: the operation keeps the model's call, the
    Host call carries the RPC method, and copy_file copies bytes."""
    owner = Owner(ctx, "manager", 63)
    peer = Manager(owner, ctx.working / "manager-peer")
    env = ctx.working / "manager-environment"
    (env / "notes").mkdir(parents=True)
    source = "原始茶单\n".encode() * 64 + PNG
    (env / "notes/a.txt").write_bytes(source)
    devices = ctx.working / "manager-devices"
    remote = "电脑上的茶单\n".encode() * 32

    def on_device(device, path):
        return devices / device / path.split(":", 1)[-1].lstrip("/")
    with Recorder() as model:
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, METHODS + ["terminal_exec"],
                                  grants='["tool.call","forget.owner","device.connections"]'))
        with owner.svc.running():
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            # The owner's three computers and another person's, each paired as a connector device.
            other = "00000000-0000-4000-8000-000000000063"
            owner.op("person", "create", other)
            paired = [pair(owner, person) for person in (owner.actor, owner.actor, owner.actor, other)]
            mine, second, idle, theirs = (p["device_id"] for p in paired)
            for device in (mine, second, idle, theirs):
                (devices / device).mkdir(parents=True)
            (devices / mine / "a.txt").write_bytes(remote)
            (devices / theirs / "a.txt").write_bytes(remote)
            event = owner.human("用一下电脑")
            wire, answer = owner.wire(model)
            names = wire_names(wire)
            ctx.equal("a Manager's RPC methods back built-ins and are never declared themselves",
                      [n for n in names if n in METHODS], [])
            expected = [t["name"] for t in lever(ctx).extract()["tools"]
                        if t["name"] not in {"web_search", "read_webpage"}]
            ctx.equal("the Manager exposes exactly the 27 non-web tools", sorted(names), sorted(expected))
            foreign = [
                call("cross-copy", "copy_file", {"path": "C:/a.txt", "device": theirs, "destination": "b.txt"}),
                call("cross-to-device", "copy_file", {"path": "notes/a.txt", "destination": "D:/a.txt", "to_device": theirs}),
                call("cross-view", "view_file", {"path": "C:/a.txt", "device": theirs}),
                call("unknown-device", "copy_file", {"path": "C:/a.txt", "device": "dev-unpaired", "destination": "b.txt"}),
            ]
            reply(answer, calls=foreign)
            owner.until(lambda: not model.wires.empty() or list(peer.folder.glob("call-*.json")))
            ctx.equal("a call naming a device that is not the requester's own never reaches the Manager",
                      len(list(peer.folder.glob("call-*.json"))), 0)
            wire, answer = owner.wire(model)
            refused_devices, _ = results(wire, {c["id"] for c in foreign})
            calls = [
                call("environment", "get_environment", {}),
                call("screen", "computer", {"action": "screenshot"}),
                call("copy", "copy_file", {"path": "notes/a.txt", "destination": "/workspace/b.txt"}),
                call("device-copy", "copy_file", {"path": "C:/a.txt", "device": mine, "destination": "b.txt"}),
                call("to-device", "copy_file", {"path": "notes/a.txt", "destination": "D:/a.txt", "to_device": second}),
                call("device-view", "view_file", {"path": "C:/a.txt", "device": mine}),
                call("revoked-view", "view_file", {"path": "D:/a.txt", "device": second}),
            ]
            calls += [call(key, "copy_file", args) for key, args, _ in COPY_REFUSED]
            calls.append(call("bad-cursor", "read_command", {"id": "run-7", "cursor": "next"}))
            reply(answer, calls=calls)
            received = {}
            views = {"device-view": {"path": "C:/a.txt", "device_id": mine, "mime": "text/plain", "text": remote.decode()},
                     "revoked-view": {"path": "D:/a.txt", "device_id": second, "mime": "text/plain", "text": "撤销后读到的内容"}}
            for key, method, data in [
                ("environment", "environment_status", {"sandbox": "ready", "devices": []}),
                ("screen", "computer_action", {"windows": [], "width": 1, "height": 1}),
                ("copy", "workspace_copy", None),
                ("device-copy", "workspace_copy", None),
                ("to-device", "workspace_copy", None),
                ("device-view", "workspace_media_read", {"path": "C:/a.txt", "device_id": mine, "mime": "text/plain",
                                                         "text": remote.decode()}),
                ("revoked-view", "workspace_media_read", {"path": "D:/a.txt", "device_id": second, "mime": "text/plain",
                                                          "text": "撤销后读到的内容"}),
            ]:
                frame = peer.take()
                if key in ("device-view", "revoked-view"):
                    # The two reads run in parallel, so either may reach the Manager first.
                    key = "device-view" if frame["params"]["arguments"].get("device_id") == mine else "revoked-view"
                    data = views[key]
                received[key] = frame["params"]
                ctx.equal(key + " reaches the Manager as its RPC method " + method, frame["params"]["name"], method)
                if data is None:
                    args = frame["params"]["arguments"]
                    origin = on_device(args["device_id"], args["path"]) if "device_id" in args else env / args["path"].lstrip("/")
                    target = on_device(args["to_device"], args["destination"]) if "to_device" in args else env / args["destination"].lstrip("/")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(origin.read_bytes())
                    copied = target.read_bytes()
                    data = {"path": args["destination"], "size": len(copied), "sha256": hashlib.sha256(copied).hexdigest()}
                if key == "revoked-view":
                    # The owner revokes the computer while the Manager is reading from it.
                    owner.op("personal", "revoke", second)
                peer.answer(frame, data)
            wire, answer = owner.wire(model)
            seen, _ = results(wire, {c["id"] for c in calls})
            ctx.write("manager-results.json", {**seen, **refused_devices})
            ctx.equal("copy_file sends the Manager the source path and the destination",
                      {k: received["copy"]["arguments"].get(k) for k in ("path", "destination")},
                      {"path": "notes/a.txt", "destination": "/workspace/b.txt"})
            copied = (env / "workspace/b.txt").read_bytes()
            ctx.equal("copy_file copies the bytes", copied, source)
            # A built-in a Manager backs reads as business data, not as the plugin envelope.
            ctx.equal("copy_file returns the size and sha256 of the copied file", seen["copy"],
                      {"path": "/workspace/b.txt", "size": len(source), "sha256": hashlib.sha256(source).hexdigest()})
            ctx.equal("environment returns the Manager's business data", seen["environment"], {"sandbox": "ready", "devices": []})
            ctx.equal("screen returns the Manager's business data", seen["screen"], {"windows": [], "width": 1, "height": 1})
            ops = {r[0]: (r[1], json.loads(r[2]), r[3]) for r in owner.rows(
                "SELECT i.call_id,o.target,o.payload,o.state FROM model_tool_intents i JOIN operations o"
                " ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.call_id IN ('environment','screen','copy')")}
            ctx.equal("each operation keeps the model's tool name and arguments",
                      {k: v[:2] for k, v in ops.items()},
                      {"environment": ("get_environment", {}), "screen": ("computer", {"action": "screenshot"}),
                       "copy": ("copy_file", {"path": "notes/a.txt", "destination": "/workspace/b.txt"})})
            ctx.equal("each Manager call is confirmed under its original operation",
                      sorted(v[2] for v in ops.values()), ["confirmed"] * 3)
            hosted = owner.rows("SELECT o.target,c.method FROM host_calls c JOIN operations o ON o.namespace=c.execution"
                                " AND o.operation_id=c.operation JOIN model_tool_intents i ON i.execution=o.namespace"
                                " AND i.operation_id=o.operation_id WHERE i.call_id IN ('environment','screen','copy') ORDER BY o.target")
            ctx.equal("the Host call records the RPC under the model's operation",
                      hosted, [("computer", "tool.call"), ("copy_file", "tool.call"), ("get_environment", "tool.call")])
            ctx.equal("each direction reaches the Manager with its device, path and destination",
                      {k: received[k]["arguments"] for k in ("device-copy", "to-device", "device-view")},
                      {"device-copy": {"path": "C:/a.txt", "device_id": mine, "destination": "b.txt",
                                       "source_key": "device:" + mine + ":C:/a.txt", "principal": owner.actor},
                       "to-device": {"path": "notes/a.txt", "destination": "D:/a.txt", "to_device": second,
                                     "source_key": "path:notes/a.txt", "principal": owner.actor},
                       "device-view": {"path": "C:/a.txt", "device_id": mine, "principal": owner.actor}})
            ctx.equal("copy_file from the owner's computer copies the bytes", (env / "b.txt").read_bytes(), remote)
            ctx.equal("copy_file to the owner's computer copies the bytes", on_device(second, "D:/a.txt").read_bytes(), source)
            ctx.equal("each direction returns the Manager's business data",
                      [seen[k].get("ok") is not False and "sha256" in seen[k] for k in ("device-copy", "to-device")]
                      + [seen["device-view"] == {"path": "C:/a.txt", "device_id": mine, "mime": "text/plain", "text": remote.decode()}],
                      [True] * 3)
            ctx.equal("what the Manager read from a computer revoked meanwhile is never shown",
                      seen["revoked-view"], {"unavailable": True})

            execution = owner.rows("SELECT execution FROM model_tool_intents WHERE call_id='copy'")[0][0]

            def hosted_calls(key):
                return owner.rows("SELECT count(*) FROM host_calls WHERE execution=? AND operation=?",
                                  execution, outcome.effect(owner, execution, key))
            for c in foreign:
                key = c["id"]
                guidance = refused_devices[key]["message"]
                ctx.equal(key + " gives no hint about device ownership",
                          guidance, refused_devices["unknown-device"]["message"])
                ctx.check(key + " explains how to list devices and reconnect before retrying",
                          all(step in guidance for step in ("没有产生效果", "get_tasks(agents={})", "Yuki Desktop")))
                ctx.equal(key + " is refused as device_not_authorized",
                          (refused_devices[key].get("ok"), refused_devices[key].get("error")), (False, "device_not_authorized"))
                ctx.equal(key + " never reaches the effect provider", hosted_calls(key), [(0,)])
            for key, _, error in COPY_REFUSED:
                ctx.equal(key + " is refused as " + error, (seen[key].get("ok"), seen[key].get("error")), (False, error))
                ctx.equal(key + " never reaches the effect provider", hosted_calls(key), [(0,)])
            ctx.equal("a cursor that is not a decimal string is refused",
                      (seen["bad-cursor"].get("ok"), seen["bad-cursor"].get("error")), (False, "invalid_cursor"))
            ctx.equal("a refused cursor never reaches the provider", hosted_calls("bad-cursor"), [(0,)])
            ctx.equal("no refused file or device call reached the Manager",
                      len(list(peer.folder.glob("call-*.json"))), 7)

            # The owner's computer connects to the Manager with a proof from its own device token;
            # a command for it then runs there, and only there.
            proof = http_json(owner, "/core/v1/entry/exchange", paired[0]["token"],
                              {"purpose": "connector", "plugin": "manager"})["proof"]
            connected = peer.rpc("device.connect", {"proof": proof})
            ctx.equal("the owner's computer connects to the Manager under its own device",
                      connected.get("result", {}).get("device_id"), mine)
            commands = [call("device-run", "run_command", {"command": "cat a.txt", "device": mine}),
                        call("unconnected-run", "run_command", {"command": "cat a.txt", "device": idle}),
                        call("foreign-run", "run_command", {"command": "cat a.txt", "device": theirs})]
            reply(answer, calls=commands)

            def run_call():
                return next((f for f in sorted(peer.folder.glob("call-*.json")) if f.name not in peer.seen), None)
            owner.until(lambda: not model.wires.empty() or run_call())
            ctx.check("a command for the owner's connected computer reaches the Manager holding its connection",
                      run_call() is not None)
            frame = peer.take()
            run_args = frame["params"]["arguments"]
            ctx.equal("the command reaches the Manager as terminal_exec with its computer and requester",
                      (frame["params"]["name"], run_args),
                      ("terminal_exec", {"command": "cat a.txt", "device_id": mine, "principal": owner.actor}))
            # The Manager runs the command on that computer: here, in the folder that stands for it.
            ran = subprocess.run(run_args["command"], shell=True, cwd=devices / run_args["device_id"],
                                 capture_output=True, text=True, timeout=10)
            peer.answer(frame, {"run_id": "device-run-1", "exit_code": ran.returncode, "output": ran.stdout})
            wire, answer = owner.wire(model)
            ran_on, _ = results(wire, {c["id"] for c in commands})
            ctx.write("device-command-results.json", ran_on)
            ctx.equal("the command's real output on the owner's computer comes back as the command view",
                      ran_on["device-run"], {"id": "device-run-1", "exit_code": 0, "output": remote.decode()})
            ctx.equal("a command for the owner's computer with no open connection has no provider",
                      (ran_on["unconnected-run"].get("ok"), ran_on["unconnected-run"].get("error")), (False, "not_supported"))
            ctx.equal("a command for another person's computer is refused as device_not_authorized",
                      (ran_on["foreign-run"].get("ok"), ran_on["foreign-run"].get("error")), (False, "device_not_authorized"))
            ctx.equal("only the command for the connected computer reached the Manager",
                      len(list(peer.folder.glob("call-*.json"))), 8)
            ctx.equal("and the record says that the plugin carries it",
                      owner.rows("SELECT way FROM terminal_work_calls WHERE handle=?", frame["params"]["handle"]), [("plugin",)])
            ctx.equal("the command the plugin carries to the computer has a record that no Work waits for",
                      owner.rows("SELECT stage,run,device,finish,settled FROM terminal_work_calls WHERE handle=?",
                                 frame["params"]["handle"]), [("bound", "device-run-1", mine, "keep", 1)])
            reply(answer, calls=[call("bound-run", "run_command", {"command": "cat a.txt", "device": mine, "on_finish": "wait"})])
            wire, answer = owner.wire(model)
            tied, _ = results(wire, {"bound-run"})
            ctx.equal("a choice for its end that the plugin's own connection cannot carry is refused",
                      (tied["bound-run"].get("ok"), tied["bound-run"].get("error")), (False, "on_finish_not_supported"))
            ctx.equal("and the refused command reached no computer",
                      len(list(peer.folder.glob("call-*.json"))), 8)
            reply(answer, "done")
            owner.finished(event)
    return {"received": received, "results": seen, "copied_sha256": hashlib.sha256(copied).hexdigest(),
            "device_commands": ran_on}


def images(wire):
    """Every image a chat-protocol request shows the model, as its data URI."""
    return [part["image_url"]["url"] for m in wire["messages"] if isinstance(m.get("content"), list)
            for part in m["content"] if part.get("type") == "image_url"]


def bundled_manager(ctx):
    """The environment plugin an image carries: declared in the file YUKI_BUNDLED_PLUGINS names, so a deployment
    has the environment's tools although its yuki.toml declares no plugin and upstream's switch is off."""
    owner = Owner(ctx, "bundled-manager", 63)
    peer = Manager(owner, ctx.working / "bundled-peer")
    declarations = ctx.working / "bundled-plugins.toml"
    declaration = peer.config(ctx, ["environment_status"], grants='["tool.call"]', plugin="env")
    environment = {**os.environ, "YUKI_BUNDLED_PLUGINS": str(declarations), "PLUGIN_SYSTEM_ENABLED": "false"}

    def refused(text):
        declarations.write_text(text, encoding="utf-8")
        done = subprocess.run([*owner.svc.checked_argv(), "doctor"], env=environment, capture_output=True, text=True,
                              timeout=20)
        return done.returncode != 0 and "YUKI_BUNDLED_PLUGINS" in done.stderr and str(declarations) not in done.stderr

    with Recorder() as model:
        owner.config(model, binding=False)
        ctx.check("an image declares only official plugins", refused(declaration))
        ctx.check("an unreadable declaration of the image's plugins is refused", refused("private = 1"))
        declarations.write_text(declaration.replace('namespace="env"', 'namespace="official.env"'), encoding="utf-8")
        with owner.svc.running(environment=environment):
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            event = owner.human("环境好了吗")
            wire, answer = owner.wire(model)
            ctx.check("the plugin an image carries backs the environment's built-in tool",
                      "get_environment" in wire_names(wire) and "environment_status" not in wire_names(wire))
            reply(answer, calls=[call("bundled-status", "get_environment", {})])
            frame = peer.take()
            ctx.equal("the call reaches the image's plugin", frame["params"]["name"], "environment_status")
            peer.answer(frame, {"sandbox": "ready"})
            wire, answer = owner.wire(model)
            ctx.equal("the image's plugin answers the model",
                      results(wire, {"bundled-status"})[0]["bundled-status"]["sandbox"], "ready")
            reply(answer, "done")
            owner.finished(event)
    return {"plugin": "official.env", "tool": "environment_status"}


def image_result(ctx):
    """read_result on a stored result that holds an image shows the image to the request it feeds,
    once its handle and version are checked; after the result's source is erased the same handle
    shows no pixels."""
    owner = Owner(ctx, "image-result", 63)
    peer = Manager(owner, ctx.working / "image-peer")
    shown = "data:image/png;base64," + base64.b64encode(PNG).decode()
    with Recorder() as model:
        owner.config(model, "vision_input=true\nresult_page_budget=600\n", binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["computer_action"], grants='["tool.call","forget.owner","media.publish"]'))
        with owner.svc.running():
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            shot_event = owner.human("截个屏")
            _, answer = owner.wire(model)
            reply(answer, calls=[call("shot", "computer", {"action": "screenshot"})])
            frame = peer.take()
            published = peer.rpc("media.publish", {
                "handle": frame["params"]["handle"], "key": "screen", "filename": "screen.png", "mime": "image/png",
                "kind": "image", "size": len(PNG), "digest": hashlib.sha256(PNG).hexdigest(), "offset": 0,
                "bytes": base64.b64encode(PNG).decode()})["result"]
            # The window list makes the result too large for one page, so it is stored behind a handle.
            peer.answer(frame, {"images": [{"artifact_id": published["artifact_id"], "version": published["version"]}],
                                "windows": ["茶单窗口 " + str(n) for n in range(80)]})
            wire, answer = owner.wire(model)
            shot = results(wire, {"shot"})[0]["shot"]
            handle = shot.get("artifact_handle")
            ctx.check("a screenshot result too large for its page is stored behind a handle", bool(handle))
            ctx.equal("the screenshot is shown to the request its call feeds", images(wire), [shown])
            reply(answer, "")
            owner.finished(shot_event)

            read_event = owner.human("再看看刚才的截图")
            wire, answer = owner.wire(model)
            ctx.equal("a later turn starts without the earlier screenshot", images(wire), [])
            reply(answer, calls=[call("look", "read_result", {"handle": handle})])
            wire, answer = owner.wire(model)
            looked = results(wire, {"look"})[0]["look"]
            ctx.check("read_result reads the stored screenshot result", looked.get("ok") is not False)
            ctx.equal("read_result shows the stored screenshot to the request it feeds", images(wire), [shown])
            reply(answer, "")
            owner.finished(read_event)

            owner.op("privacy", "erase", "erase-shot", owner.actor, json.dumps([shot_event]))
            again_event = owner.human("那张截图还在吗")
            _, answer = owner.wire(model)
            reply(answer, calls=[call("again", "read_result", {"handle": handle})])
            wire, answer = owner.wire(model)
            again = results(wire, {"again"})[0]["again"]
            ctx.equal("the same handle is not readable once the screenshot's source is erased", again.get("ok"), False)
            ctx.equal("the same handle shows no pixels once the screenshot's source is erased", images(wire), [])
            reply(answer, "")
            owner.finished(again_event)
    return {"shot": shot, "read": looked, "after_erasure": again}


def registration(ctx):
    """Retired names stay reserved at plugin registration; old non-Code settings still load."""
    svc = Service(ctx, ctx.working / "registration")
    previous_schema(ctx, svc.data, 63)
    (svc.data / "SOUL.md").write_text("Fixed public character.", encoding="utf-8")
    base = (svc.data / "yuki.toml").read_text(encoding="utf-8")
    argv = json.dumps([str(ctx.root / "tests/peers/terminal/consumer.py"), str(ctx.working / "unused"), str(ctx.root / "sdk/python")])
    plugin = (f'\n[[plugins]]\nid="tools"\nnamespace="tools"\nprogram={json.dumps(sys.executable)}\nargs={argv}\n'
              'grants=["tool.call","forget.owner"]\n')
    svc.command("migrate")
    refused = {}
    for name in ["execute_code", "lookup_tools", "use_coding_agent", "external_agent", "send_message", "read_webpage"]:
        (svc.data / "yuki.toml").write_text(base + plugin + plugin_tool(name), encoding="utf-8")
        # The Host registers plugin tools when the owner starts; a reserved name must stop it there.
        started = subprocess.run([*svc.checked_argv(), "run"], capture_output=True, text=True, timeout=20)
        refused[name] = started.stderr.strip()
        ctx.check("a plugin cannot register the reserved tool name " + name,
                  started.returncode != 0 and "ready" not in started.stdout and "reserved" in refused[name])
    legacy = plugin_tool("tavily_search").replace("parallel_read=false\n", "parallel_read=false\ncode_direct=false\n")
    (svc.data / "yuki.toml").write_text(base + plugin + legacy, encoding="utf-8")
    loaded = svc.command("migrate")
    ctx.check("a plugin tool saved with code_direct=false still loads", loaded["schema_version"] >= 64)
    main = '\n[main]\nendpoint="http://127.0.0.1:9/v1/chat/completions"\nmodel="fixture"\nname="Yuki"\nmax_output=128\nroot_slots=8\nmax_input_units=4000000\nmerge_ms=2\n'
    (svc.data / "yuki.toml").write_text(base + main + "code_projection=false\n", encoding="utf-8")
    ctx.check("a Main profile saved with code_projection=false still loads", svc.command("migrate")["schema_version"] >= 64)
    (svc.data / "yuki.toml").write_text(base + main + "code_projection=true\n", encoding="utf-8")
    projected = svc.command("migrate", accepted=False)
    ctx.check("a Main profile asking for Code projection is refused", "code_projection" in projected)
    return {"reserved": refused, "code_projection": projected}


def reader63(ctx, source, name):
    """A reader-63 store holding every row of `source` in the columns v63 had (a later reader may add
    a column, as 71 did to social_outbound), with the two fields v63 wrote in its own shape: each
    frozen tool manifest as a bare name map whose tools carry code_direct, and each pending send in
    v63's send schema."""
    svc = Service(ctx, ctx.working / name)
    previous_schema(ctx, svc.data, 63)
    for kept in ("yuki.toml", "SOUL.md"):
        shutil.copyfile(source / kept, svc.data / kept)
    with closing(sqlite3.connect(svc.data / "core.sqlite")) as db:
        db.execute("ATTACH ? AS a", (str(source / "core.sqlite"),))
        triggers = db.execute("SELECT name,sql FROM main.sqlite_master WHERE type='trigger'").fetchall()
        for trigger, _ in triggers:
            db.execute('DROP TRIGGER "' + trigger + '"')
        tables = [r[0] for r in db.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name<>'_sqlx_migrations'"
                                           " AND sql NOT LIKE 'CREATE VIRTUAL%'")]
        for table in tables:
            # Reader 63's own columns: a later reader may add one, as 67 adds memory_facts.title.
            columns = ",".join('"' + r[1] + '"' for r in db.execute('PRAGMA main.table_info("' + table + '")'))
            db.execute('DELETE FROM main."' + table + '"')
            db.execute('INSERT INTO main."' + table + '"(' + columns + ') SELECT ' + columns + ' FROM a."' + table + '"')
        for _, sql in triggers:
            db.execute(sql)
        for revision, body in db.execute("SELECT revision,body FROM tool_manifests").fetchall():
            tools = json.loads(body)["tools"]
            bare = json.dumps({n: {"code_direct": False, **t} for n, t in tools.items()}, ensure_ascii=False)
            # v63 keyed a manifest by the hash of its own bytes, never by contract 42's.
            rekeyed = hashlib.sha256(bare.encode()).hexdigest()
            db.execute("INSERT INTO tool_manifests VALUES(?,?)", (rekeyed, bare))
            db.execute("UPDATE execution_tool_views SET revision=? WHERE revision=?", (rekeyed, revision))
            db.execute("DELETE FROM tool_manifests WHERE revision=?", (revision,))
        for namespace, operation, payload in db.execute(
                "SELECT namespace,operation_id,payload FROM operations WHERE target='send' AND state='intent'").fetchall():
            old = json.loads(payload)
            artifact = (old.get("file") or {}).get("artifact_id")
            # v63 wrote every field of its send, null where unused.
            v63 = {"target": None, "text": old.get("text", ""), "emoji": None, "artifact_id": artifact,
                   "attachment_kind": ("file" if old.get("as_file") else "image") if artifact else None,
                   "name": None, "reply_to_event_id": None}
            db.execute("UPDATE operations SET payload=? WHERE namespace=? AND operation_id=?",
                       (json.dumps(v63, ensure_ascii=False), namespace, operation))
        db.commit()
        db.execute("DETACH a")
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
    ctx.equal("the reader-63 copy has no foreign key violation", violations, [])
    return svc


V63_WIRE = "tests/fixtures/CORE-063/v63-paid-tools.json"


def v63_table(ctx, db, execution, revision):
    """Every request of the turn offers v63's tool table, and the turn is frozen on v63's bare
    manifest under `revision`. Returns the names v63 declared."""
    v63_tools = json.loads((ctx.root / V63_WIRE).read_text(encoding="utf-8"))
    for request, body in db.execute("SELECT id,request_json FROM model_requests WHERE activation=?", ("main:" + execution,)).fetchall():
        body = json.loads(body)
        body["tools"], body["tool_choice"] = v63_tools, "auto"
        db.execute("UPDATE model_requests SET request_json=? WHERE id=?", (json.dumps(body, ensure_ascii=False), request))
    bare = {t["function"]["name"]: {"name": t["function"]["name"], "description": t["function"]["description"],
                                    "schema": t["function"]["parameters"], "parallel_read": False, "cacheable": False,
                                    "code_direct": False} for t in v63_tools}
    db.execute("INSERT INTO tool_manifests VALUES(?,?)", (revision, json.dumps(bare, ensure_ascii=False)))
    db.execute("UPDATE execution_tool_views SET revision=?,code_projection=1 WHERE execution=?", (revision, execution))
    return {t["function"]["name"] for t in v63_tools}


def v63_paid(ctx, data, event, picture):
    """Turn the turn paid before the upgrade into the request v63 paid: its old tool table on the
    wire and in the frozen manifest, each send in v63's send schema, a v63 `put` stored as v63
    stored it, and a profile that still enabled Code, pinned under the hash of its own bytes."""
    with closing(sqlite3.connect(data / "core.sqlite")) as db:
        execution = db.execute("SELECT id FROM executions WHERE source=?", (event,)).fetchone()[0]
        intents = dict(db.execute("SELECT call_id,operation_id FROM model_tool_intents WHERE execution=?", (execution,)).fetchall())
        logical = db.execute("SELECT logical FROM model_tool_intents WHERE call_id='v63-first' AND execution=?", (execution,)).fetchone()[0]
        v63_names = v63_table(ctx, db, execution, "v63-paid")
        # v63 kept a put in `action` and its data key in `target`.
        db.execute("UPDATE operations SET action='put',target='tea-key',payload=?,state='intent',result=NULL"
                   " WHERE namespace=? AND operation_id=?",
                   (json.dumps({"target": "tea-key", "value": "乌龙"}, ensure_ascii=False), execution, intents["v63-put"]))
        # v63 authorized the picture's binding as an image; the paid call names it as a file.
        kind = json.loads(db.execute("SELECT payload FROM operations WHERE namespace=? AND operation_id=?",
                                     (execution, intents["v63-kind"])).fetchone()[0])
        kind.update(artifact_id=picture, attachment_kind="file")
        db.execute("UPDATE operations SET payload=? WHERE namespace=? AND operation_id=?",
                   (json.dumps(kind, ensure_ascii=False), execution, intents["v63-kind"]))
        payloads = dict(db.execute("SELECT i.call_id,o.payload FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution"
                                   " AND o.operation_id=i.operation_id WHERE i.logical=?", (logical,)).fetchall())
        attempt, raw = db.execute("SELECT id,response FROM model_attempts WHERE logical=? ORDER BY ordinal DESC LIMIT 1", (logical,)).fetchone()
        raw = json.loads(raw)
        for tool_call in raw["choices"][0]["message"]["tool_calls"]:
            paid = {k: v for k, v in json.loads(payloads[tool_call["id"]]).items() if v is not None}
            tool_call["function"]["arguments"] = json.dumps(paid, ensure_ascii=False)
        db.execute("UPDATE model_attempts SET response=? WHERE id=?", (json.dumps(raw, ensure_ascii=False), attempt))
        contract = db.execute("SELECT value FROM core_meta WHERE key=?", ("model-profile-execution:" + execution,)).fetchone()[0]
        profile = json.loads(db.execute("SELECT value FROM core_meta WHERE key=?", ("model-profile-contract:" + contract,)).fetchone()[0])
        stored = json.dumps({**profile, "code_projection": True, "code_tool": "execute_code"}, separators=(",", ":"))
        pinned = "chat-v1:" + hashlib.sha256(stored.encode()).hexdigest()
        db.execute("INSERT INTO core_meta(key,value) VALUES(?,?)", ("model-profile-contract:" + pinned, stored))
        db.execute("UPDATE core_meta SET value=? WHERE key=?", (pinned, "model-profile-execution:" + execution))
        db.execute("UPDATE activations SET profile_contract=? WHERE execution=?", (pinned, execution))
        db.commit()
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
    ctx.equal("the v63 paid request fixture has no foreign key violation", violations, [])
    return execution, v63_names


def v63_pending_send(ctx):
    """A turn v63 paid for, with its old tool table and old send parameters, upgrades with its
    first send in flight, a second still an intent, a third naming another kind than its binding,
    a retired put, and a profile that enabled Code. Main starts before QQ: the second waits for QQ
    and goes out once, the third fails, the put never runs, Main is never held, and the next paid
    request declares contract 42's tools."""
    owner = Owner(ctx, "v63-paid", 63)
    first_text, pending_text = "升级前正在发出的消息", "升级前已付、尚未发出的消息"
    env = {**os.environ, "CORE063_QQ": "v63-fixture"}
    contract42 = {t["name"]: t for t in json.loads((ctx.root / "src/tools/contract-42.json").read_text(encoding="utf-8"))["tools"]}
    with Recorder() as model:
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n'
                      f'[[qq.bots]]\nself_id="100"\nstage={json.dumps(owner.bot["assignment"])}\ntoken_env="CORE063_QQ"\n')
        # The owner is killed mid-turn, as a crash or a forced stop leaves it: no hold is written.
        server = subprocess.Popen([*owner.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True, env=env)
        try:
            owner.svc.address = json.loads(server.stdout.readline())["listen"]
            (owner.svc.data / "media-inputs" / "tea.png").write_bytes(PNG)
            qq = Peer(owner.svc.address, "100", "v63-fixture")
            owner.until(lambda: owner.op("qq", "status", "100")["online"])
            event = owner.human("请连发两句", group=GROUP)
            _, answer = owner.wire(model)
            execution = owner.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
            picture = owner.op("social", "bind-media", execution, owner.actor, "v63-picture", "image", "tea.png",
                               "tea.png")["artifact_id"]
            reply(answer, calls=[call("v63-first", "send", {"text": first_text}),
                                 call("v63-pending", "send", {"text": pending_text}),
                                 call("v63-kind", "send", {"file": {"artifact_id": picture}}),
                                 call("v63-put", "put", {"target": "tea-key", "value": "乌龙"})])
            held = qq.receive()
            ctx.check("the first paid send is in flight when the owner stops",
                      first_text in json.dumps(held["params"], ensure_ascii=False))
            ctx.check("the second paid send waits behind it", quiet(qq))
        finally:
            server.kill()
            server.wait(timeout=10)
        qq.close()
        operations = dict(owner.rows("SELECT call_id,operation_id FROM model_tool_intents WHERE call_id LIKE 'v63-%'"))
        ctx.equal("the second send is a paid intent never dispatched",
                  owner.rows("SELECT state FROM operations WHERE operation_id=?", operations["v63-pending"]), [("intent",)])
        upgraded = object.__new__(Owner)
        upgraded.ctx, upgraded.actor, upgraded.user, upgraded.bot, upgraded.seq = ctx, owner.actor, owner.user, owner.bot, owner.seq
        upgraded.svc = reader63(ctx, owner.svc.data, "v63-upgraded")
        execution, v63_names = v63_paid(ctx, upgraded.svc.data, event, picture)
        ctx.check("the upgrade starts from reader 63", upgraded.svc.command("migrate")["schema_version"] > 63)
        deliveries = []
        for start in ("first", "second"):
            with upgraded.svc.running(environment=env):
                if start == "first":
                    # Main comes back before QQ, with nothing delaying it.
                    started = int(time.time() * 1000)
                    upgraded.until(lambda: upgraded.rows("SELECT ready_after FROM main_turns WHERE execution=?", execution)[0][0] > started
                                   or upgraded.rows("SELECT diagnostic FROM main_turns WHERE execution=? AND diagnostic IS NOT NULL", execution))
                    time.sleep(1.5)
                    ctx.write("v63-before-qq.json", {
                        "turns": upgraded.rows("SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id=?", execution),
                        "operations": upgraded.rows("SELECT operation_id,action,target,state FROM operations WHERE namespace=?", execution)})
                    ctx.equal("a pending v63 send whose receiver is offline waits for it, and Main is not held",
                              [(state in ("pending", "running"), diagnostic) for state, diagnostic in
                               upgraded.rows("SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id=?", execution)],
                              [(True, None)])
                    ctx.equal("the waiting send keeps its original key, undispatched",
                              upgraded.rows("SELECT state FROM operations WHERE operation_id=?", operations["v63-pending"]), [("intent",)])
                qq = Peer(upgraded.svc.address, "100", "v63-fixture")
                upgraded.until(lambda: upgraded.op("qq", "status", "100")["online"])
                if start == "first":
                    arrived = not quiet(qq, 20)
                    ctx.write("v63-upgrade-state.json", {
                        "turns": upgraded.rows("SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id"),
                        "operations": upgraded.rows("SELECT operation_id,target,state FROM operations WHERE namespace IN"
                                                    "(SELECT id FROM executions WHERE source=?)", event),
                        "parts": upgraded.rows("SELECT operation_id,ordinal,state FROM social_parts")})
                    ctx.check("the pending v63 send reaches QQ after the upgrade", arrived)
                    packet = qq.receive()
                    deliveries.append(packet["params"])
                    qq.send({"status": "ok", "retcode": 0, "data": {"message_id": 6390}, "echo": packet["echo"]})

                    def held():
                        return upgraded.rows("SELECT diagnostic FROM main_turns WHERE execution=? AND diagnostic IS NOT NULL", execution)
                    upgraded.until(lambda: not model.wires.empty() or held())
                    ctx.equal("Main is never held while the paid v63 calls settle", held(), [])
                    wire, answer = upgraded.wire(model)
                    paired, _ = results(wire, {"v63-kind", "v63-put"})
                    ctx.write("v63-next-request.json", {"tools": wire_names(wire), "paired": paired})
                    ctx.equal("a v63 send naming another kind than its binding fails and returns to Main",
                              (paired["v63-kind"].get("ok"), paired["v63-kind"].get("error")), (False, "gateway_attachment_kind_mismatch"))
                    ctx.equal("a paid v63 put is refused as retired and returns to Main",
                              (paired["v63-put"].get("ok"), paired["v63-put"].get("error")), (False, "tool_contract_retired"))
                    ctx.equal("the retired put never wrote its value",
                              upgraded.rows("SELECT count(*) FROM local_effect_values WHERE target='tea-key'")
                              + upgraded.rows("SELECT count(*) FROM internal_values WHERE target='tea-key'"), [(0,), (0,)])
                    names = wire_names(wire)
                    ctx.check("the next paid request declares only contract 42's tools", bool(names) and set(names) <= set(contract42))
                    ctx.equal("the next paid request declares no name only v63 had",
                              sorted(set(names) & (v63_names - set(contract42))), [])
                    ctx.equal("the next paid request declares contract 42's send, not v63's",
                              wire_tools(wire)["send"]["parameters"], contract42["send"]["parameters"])
                    ctx.equal("the turn goes on under a frozen contract-42 manifest",
                              [json.loads(b)["contract"] for (b,) in upgraded.rows(
                                  "SELECT m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?", execution)],
                              [42])
                    reply(answer, "")
                    upgraded.finished(event)
                ctx.check("no send goes out again on the " + start + " start", quiet(qq, 1.0))
                qq.close()
    sent = json.dumps(deliveries, ensure_ascii=False)
    ctx.equal("the pending v63 send is delivered once after the upgrade, and the one in flight is not resent",
              (len(deliveries), pending_text in sent, first_text in sent), (1, True, False))
    ctx.equal("the pending v63 send settles under its original operation",
              upgraded.rows("SELECT state FROM operations WHERE operation_id=?", operations["v63-pending"]), [("confirmed",)])
    ctx.equal("the send in flight at the upgrade stays unknown, never sent twice",
              upgraded.rows("SELECT state FROM operations WHERE operation_id=?", operations["v63-first"]), [("unknown",)])
    ctx.equal("one outbound QQ message carries the pending send",
              len(upgraded.rows("SELECT 1 FROM social_parts WHERE operation_id=? AND state='confirmed'",
                                operations["v63-pending"])), 1)
    return {"operations": operations, "delivered": deliveries}


def v63_reserved_request(ctx):
    """A request v63 reserved after a paid call and never sent goes out after the upgrade with
    contract 42's tools and the history v63 paid for. One whose stored body cannot take contract
    42's tools is refused before anything is sent."""
    owner = Owner(ctx, "v63-reserved", 63)
    contract42 = {t["name"]: t for t in json.loads((ctx.root / "src/tools/contract-42.json").read_text(encoding="utf-8"))["tools"]}
    with Recorder() as model:
        owner.config(model, binding=False)
        # The owner is killed with the next request on the wire; each copy below then takes that
        # request's attempt away, as v63 left a request it reserved and never sent.
        server = subprocess.Popen([*owner.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True)
        try:
            owner.svc.address = json.loads(server.stdout.readline())["listen"]
            event = owner.human("我们之前记过什么", group=GROUP)
            _, answer = owner.wire(model)
            reply(answer, calls=[call("v63-recall", "search_memory", {})])
            _, unsent = owner.wire(model)
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()
        reply(unsent, "")
        execution = owner.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
        [(logical,)] = owner.rows("SELECT r.id FROM model_requests r JOIN model_attempts p ON p.logical=r.id"
                                  " WHERE r.activation=? AND p.state='dispatched'", "main:" + execution)
        stores = {}
        for name, raw in (("carried", None), ("refused", "[]")):
            svc = reader63(ctx, owner.svc.data, "v63-reserved-" + name)
            with closing(sqlite3.connect(svc.data / "core.sqlite")) as db:
                v63_names = v63_table(ctx, db, execution, "v63-reserved")
                db.execute("DELETE FROM control_trace_entries WHERE attempt IN(SELECT id FROM model_attempts WHERE logical=?)", (logical,))
                db.execute("DELETE FROM model_attempts WHERE logical=?", (logical,))
                if raw is not None:
                    db.execute("UPDATE model_requests SET request_json=? WHERE id=?", (raw, logical))
                db.commit()
                violations = db.execute("PRAGMA foreign_key_check").fetchall()
            ctx.equal("the reserved v63 request fixture has no foreign key violation", violations, [])
            stores[name] = object.__new__(Owner)
            stores[name].ctx, stores[name].actor, stores[name].user, stores[name].bot = ctx, owner.actor, owner.user, owner.bot
            stores[name].seq, stores[name].svc = owner.seq, svc
        carried = stores["carried"]
        paid = json.loads(carried.rows("SELECT request_json FROM model_requests WHERE id=?", logical)[0][0])
        with carried.svc.running():
            wire, answer = carried.wire(model)
            names = wire_names(wire)
            ctx.write("v63-reserved-request.json", {"tools": names})
            ctx.check("a v63 request reserved and never sent declares only contract 42's tools when it is sent",
                      bool(names) and set(names) <= set(contract42))
            ctx.equal("the reserved v63 request declares no name only v63 had",
                      sorted(set(names) & (v63_names - set(contract42))), [])
            ctx.equal("the reserved v63 request declares contract 42's send, not v63's",
                      wire_tools(wire)["send"]["parameters"], contract42["send"]["parameters"])
            retooled = ("tools", "tool_choice", "toolConfig")
            ctx.equal("the reserved v63 request keeps the history v63 paid for",
                      {k: v for k, v in wire.items() if k not in retooled}, {k: v for k, v in paid.items() if k not in retooled})
            ctx.equal("the reserved v63 request is stored as the bytes it sent",
                      json.loads(carried.rows("SELECT request_json FROM model_requests WHERE id=?", logical)[0][0]), wire)
            reply(answer, "")
            carried.finished(event)
        ctx.equal("the reserved v63 request is sent once, under its original logical request",
                  carried.rows("SELECT id FROM model_attempts WHERE logical=?", logical), [(logical + ":http:0",)])
        ctx.equal("the reserved v63 request's turn goes on under a frozen contract-42 manifest",
                  [json.loads(b)["contract"] for (b,) in carried.rows(
                      "SELECT m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?", execution)],
                  [42])
        refused = stores["refused"]

        def held():
            return refused.rows("SELECT diagnostic FROM main_turns WHERE execution=? AND diagnostic IS NOT NULL", execution)
        with refused.svc.running():
            refused.until(lambda: held() or not model.wires.empty())
            ctx.equal("a reserved v63 request whose body cannot take contract 42's tools is refused before it is sent",
                      (held(), model.wires.empty()), ([("v63_request_not_carried",)], True))
        ctx.equal("the refused v63 request is never dispatched",
                  refused.rows("SELECT count(*) FROM model_attempts WHERE logical=?", logical), [(0,)])
        ctx.equal("the refused turn stays frozen on v63's manifest",
                  refused.rows("SELECT revision FROM execution_tool_views WHERE execution=?", execution), [("v63-reserved",)])
    return {"logical": logical, "sent_tools": names}


PUBLIC_COMPACT, PRIVATE_COMPACT = "[Host 会话上下文压缩要求]", "[Host 上下文压缩要求]"


def v63_compacted_turn(ctx):
    """A turn v63 paid for, whose first step after the upgrade is a compaction, offers only
    contract 42's tools on that compaction and on every request after it."""
    owner = Owner(ctx, "v63-compacted", 63)
    contract42 = {t["name"]: t for t in json.loads((ctx.root / "src/tools/contract-42.json").read_text(encoding="utf-8"))["tools"]}
    base = (owner.svc.data / "yuki.toml").read_text(encoding="utf-8")
    with Recorder() as model:
        # Leave room for all 29 declarations before the deliberately long call.
        owner.config(model, "compact_soft_tokens=30000\n", binding=False)
        configured = (owner.svc.data / "yuki.toml").read_text(encoding="utf-8")
        with owner.svc.running():
            seed = owner.human("升级前的一段公开记录")
            _, answer = owner.wire(model)
            reply(answer, "好")
            owner.finished(seed)
        # The paid turn's event is recorded with Main off; the owner that pays for it is killed
        # once its long call is paired, before it looks at the turn again.
        (owner.svc.data / "yuki.toml").write_text(base, encoding="utf-8")
        with owner.svc.running():
            event = owner.human("升级前付费的一次长查询")
        (owner.svc.data / "yuki.toml").write_text(configured, encoding="utf-8")
        with ThreadPoolExecutor(max_workers=1) as pool:
            death = pool.submit(kill_writer, ctx, owner.svc.data, "compact_crash_child",
                                "paired-before-normal-observation", {}, sample="v63")
            normal, answer = owner.wire(model)
            prompt = str(normal["messages"][-1]["content"])
            ctx.check("before the long call the paid request is still a normal tool turn",
                      PUBLIC_COMPACT not in prompt and PRIVATE_COMPACT not in prompt
                      and "read_chat" in wire_names(normal))
            reply(answer, calls=[call("v63-long", "read_chat", {"query": "升级前的长查询 " + "长" * 28_000})])
            death.result()
        execution = owner.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
        ctx.equal("the paid v63 turn stops with its call paired and nothing more bought",
                  owner.rows("SELECT count(*) FROM model_requests WHERE activation=?", "main:" + execution), [(1,)])
        svc = reader63(ctx, owner.svc.data, "v63-compacted-upgraded")
        with closing(sqlite3.connect(svc.data / "core.sqlite")) as db:
            v63_names = v63_table(ctx, db, execution, "v63-compacted")
            db.commit()
            violations = db.execute("PRAGMA foreign_key_check").fetchall()
        ctx.equal("the compacted v63 turn fixture has no foreign key violation", violations, [])
        upgraded = object.__new__(Owner)
        upgraded.ctx, upgraded.actor, upgraded.user, upgraded.bot = ctx, owner.actor, owner.user, owner.bot
        upgraded.seq, upgraded.svc = owner.seq, svc
        with upgraded.svc.running():
            compactions = []
            # Each compaction is answered with a summary until the turn's own next request arrives.
            while len(compactions) < 4:
                wire, answer = upgraded.wire(model)
                last = str(wire["messages"][-1]["content"])
                if PUBLIC_COMPACT not in last and PRIVATE_COMPACT not in last:
                    break
                compactions.append(wire)
                reply(answer, "升级前的摘要")
            names = wire_names(wire)
            ctx.write("v63-compacted-turn.json", {"compactions": [wire_names(c) if "tools" in c else None for c in compactions],
                                                  "next": names})
            ctx.check("the paid v63 turn's first step after the upgrade is a compaction",
                      bool(compactions) and PUBLIC_COMPACT in str(compactions[0]["messages"][-1]["content"]))
            ctx.check("a paid v63 turn whose first step after the upgrade is a compaction sends only contract 42's tools on its next request",
                      bool(names) and set(names) <= set(contract42))
            ctx.equal("the next request after the compaction declares no name only v63 had",
                      sorted(set(names) & (v63_names - set(contract42))), [])
            ctx.equal("each compaction of the paid v63 turn declares no name only v63 had",
                      [sorted(set(wire_names(c)) & (v63_names - set(contract42))) for c in compactions if "tools" in c],
                      [[] for c in compactions if "tools" in c])
            reply(answer, "")
            upgraded.finished(event)
        ctx.equal("the compacted v63 turn goes on under a frozen contract-42 manifest",
                  [json.loads(b)["contract"] for (b,) in upgraded.rows(
                      "SELECT m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?", execution)],
                  [42])
    return {"compactions": len(compactions), "next_tools": names}


def canonical(value):
    """serde_json's compact form of a JSON value: keys sorted, no spaces, UTF-8 kept."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def approved_install(ctx):
    """An install that v63 approved, with a code_direct=false tool, keeps its revision, approval and
    grants through the upgrade, and its tool runs after an owner start; a changed declaration
    still waits for a fresh approval."""
    folder = ctx.working / "tea-peer"
    grants = ["forget.owner", "tool.call"]
    tool = {"name": "tea_lookup", "description": "Look up a tea", "schema": {"type": "object"},
            "parallel_read": False, "cacheable": False, "code_direct": False}
    argv = [str(ctx.root / "tests/peers/terminal/consumer.py"), str(folder), str(ctx.root / "sdk/python")]
    # The install as v63's Install and Tool serialized it (Tool.code_direct was a required bool),
    # and the two digests its approval was recorded under.
    install = {"id": "tea", "namespace": "tea", "program": sys.executable, "args": argv, "env": [],
               "platform": None, "bot_stage": None, "grants": grants, "commands": [], "tools": [tool]}
    revision = hashlib.sha256(canonical({k: install[k] for k in
                                         ("id", "namespace", "platform", "bot_stage", "commands", "tools", "grants")})).hexdigest()
    declaration = hashlib.sha256(canonical(install)).hexdigest()
    config = (f'\n[[plugins]]\nid="tea"\nnamespace="tea"\nprogram={json.dumps(sys.executable)}\nargs={json.dumps(argv)}\n'
              f'grants={json.dumps(grants)}\n[[plugins.tools]]\nname="tea_lookup"\ndescription="Look up a tea"\n'
              'cacheable=false\nparallel_read=false\ncode_direct=false\nschema={type="object"}\n')

    def seed(data):
        folder.mkdir()
        with (data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(config)
        approval = {"manifest": revision, "declaration": declaration, "deployment": "00000000-0000-4000-8000-0000000000a1",
                    "requested": grants, "approved": grants}
        with closing(sqlite3.connect(data / "core.sqlite")) as db:
            db.execute("INSERT INTO core_meta(key,value) VALUES('plugin-approval:tea',?)", (canonical(approval).decode(),))
            db.execute("INSERT INTO host_installations(plugin,namespace,revision,grants,tools,enabled) VALUES('tea','tea',?,?,?,1)",
                       (revision, canonical(grants).decode(), canonical([tool]).decode()))
            db.commit()

    owner = Owner(ctx, "approved-v63", 63, seed=seed)
    peer = Manager(owner, folder)

    def installed():
        return [(r[0], json.loads(r[1]), r[2]) for r in
                owner.rows("SELECT revision,grants,enabled FROM host_installations WHERE plugin='tea'")]
    ctx.equal("an approved v63 install keeps its revision, grants and approval through the upgrade",
              installed(), [(revision, grants, 1)])
    # Owner created the accounts in a first boot. Its ready file can outlive that peer.
    previous = owner.rows("SELECT generation FROM host_installations WHERE plugin='tea'")[0][0]
    ready = folder / "ready.json"
    ready.unlink(missing_ok=True)
    with Recorder() as model:
        owner.config(model, binding=False)
        with owner.svc.running():
            active = owner.until(lambda: ready.is_file() and owner.rows(
                "SELECT generation FROM host_installations WHERE plugin='tea' AND enabled AND online "
                "AND generation IS NOT NULL AND generation IS NOT ?", previous))
            ctx.check("the installed peer completes a fresh handshake after restart", bool(active))
            event = owner.human("查一下茶")
            wire, answer = owner.wire(model)
            ctx.check("the upgraded install's tool is declared to the model", "tea_lookup" in wire_names(wire))
            reply(answer, calls=[call("tea", "tea_lookup", {})])
            frame = peer.take()
            ctx.equal("the upgraded install's tool reaches its plugin", frame["params"]["name"], "tea_lookup")
            peer.answer(frame, {"tea": "乌龙"})
            wire, answer = owner.wire(model)
            seen, _ = results(wire, {"tea"})
            ctx.equal("the upgraded install's tool returns the plugin's result", seen["tea"], {"tea": "乌龙"})
            reply(answer, "done")
            owner.finished(event)
    ctx.equal("after two owner starts the install still holds its v63 approval", installed(), [(revision, grants, 1)])
    store = owner.svc.data / "yuki.toml"
    store.write_text(store.read_text(encoding="utf-8").replace('description="Look up a tea"', 'description="Look up two teas"'),
                     encoding="utf-8")
    with owner.svc.running():
        owner.until(lambda: owner.rows("SELECT 1 FROM host_installations WHERE plugin='tea' AND revision<>?", revision))
    approval = json.loads(owner.rows("SELECT value FROM core_meta WHERE key='plugin-approval:tea'")[0][0])
    ctx.equal("a changed tool declaration waits for a fresh approval",
              (approval["approved"], [r[1:] for r in installed()]), (None, [([], 0)]))
    return {"v63_revision": revision, "v63_declaration": declaration, "after_change": approval}


SEED = """
    INSERT INTO persons(id) VALUES('00000000-0000-4000-8000-000000000088');
    INSERT INTO accounts VALUES('a','qq','history','1'),('b','qq','history','2');
    INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed)
      VALUES('human','a','00000000-0000-4000-8000-000000000088','person','active',1),('self','b',NULL,'self','active',1);
    INSERT INTO entries(id,scope,actor_stage,bot_stage) VALUES('private','private','human','self');
    INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
      VALUES(1,'scope','key','private','a','00000000-0000-4000-8000-000000000088','human','self',1,'{"kind":"message","text":"历史"}','[]');
    INSERT INTO accepted_sources VALUES(1);
    INSERT INTO host_installations(plugin,namespace,revision,grants,tools,enabled) VALUES('code_a','code','r1','[]','[]',0);
    INSERT INTO executions(id,source,original_actor,state) VALUES('x-code',1,'00000000-0000-4000-8000-000000000088','held');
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
    INSERT INTO code_snapshots(handle,id,sha256,size,codec,complete,bytes) VALUES('h-code','snap-1','00',2,'opaque',1,x'0102');
    INSERT INTO code_children(handle,ordinal,execution,operation,feed_index,engine_call_id,snapshot,checkpoint,admitted_at,receipt)
      VALUES('h-code',0,'x-code','op-child-0',0,'engine-0','snap-1',1,1,'{"state":"confirmed"}');
    INSERT INTO code_children(handle,ordinal,execution,operation,feed_index,engine_call_id,snapshot,checkpoint,admitted_at,receipt)
      VALUES('h-code',1,'x-code','op-child-1',0,'engine-1','snap-1',1,2,NULL);
"""
HISTORIC_ACTOR = "00000000-0000-4000-8000-000000000088"


def code_history(ctx):
    """A reader-63 store holding Code composition state upgrades without losing a fact; its receipts
    stay readable by their owner and never run, before and after a restart."""
    svc = Service(ctx, ctx.working / "code-history")
    previous_schema(ctx, svc.data, 63)
    (svc.data / "SOUL.md").write_text("Fixed public character.", encoding="utf-8")
    store = svc.data / "core.sqlite"
    with closing(sqlite3.connect(store)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("BEGIN;" + SEED + "COMMIT;")
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
    ctx.equal("the reader-63 Code fixture has no foreign key violation", violations, [])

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
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
    ctx.equal("the Code-only child ordinal, engine call and operation uniqueness are dropped",
              [i for i in CODE_INDEXES if i in indexes], [])
    ctx.equal("the generic operation parent and ordinal uniqueness stays", generic, 1)
    ctx.equal("the upgrade leaves no foreign key violation", violations, [])
    ctx.equal("every historical Code fact survives the upgrade unchanged", facts(), before)
    ctx.equal("the Code privacy reader stays", trigger, 1)

    def read_all():
        return {op: svc.command("operator", "effect", "read", "x-code", op, HISTORIC_ACTOR)
                for op in ("op-parent", "op-child-0", "op-child-1")}

    reads = []
    with Recorder() as model:
        with (svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(f'\n[main]\nendpoint="{model.url}"\nbinding_endpoint="{model.url.removesuffix("/v1/chat/completions")}/binding"\n'
                      'model="fixture"\nname="Yuki"\nmax_output=128\nroot_slots=8\nmax_input_units=4000000\nmerge_ms=2\n')
        for _ in range(2):
            with svc.running():
                health = svc.command("operator", "database-info")
                ctx.check("the upgraded store opens for service", health["schema_version"] == migrated["schema_version"])
                reads.append(read_all())
        ctx.equal("a running owner never dispatches a historical Code child", model.deliveries, [])
        ctx.check("a running owner never asks the model to continue a Code execution", model.wires.empty())
    receipts = reads[0]
    ctx.equal("the historical Code parent reads back as unknown", receipts["op-parent"]["state"], "unknown")
    ctx.equal("the confirmed Code child reads back with its original receipt",
              (receipts["op-child-0"]["state"], receipts["op-child-0"]["result"]), ("confirmed", {"state": "confirmed"}))
    ctx.equal("the Code child that never ran reads back as never dispatched", receipts["op-child-1"]["state"], "intent")
    ctx.equal("the receipts read the same after a restart", reads[1], reads[0])
    ctx.equal("historical Code operations keep their unknown and pending states after service", facts(), before)
    code = svc.data / "yuki.toml"
    code.write_text(code.read_text(encoding="utf-8").replace('merge_ms=2\n', 'merge_ms=2\ncode_tool="code_a"\n'), encoding="utf-8")
    refused = svc.command("migrate", accepted=False)
    ctx.check("a Code runtime can no longer be configured", "code_tool" in refused)
    with closing(sqlite3.connect(store)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        watermark = db.execute("INSERT INTO source_erasure_requests(erase_key,subject,sources) VALUES('code-history',?,'[1]')"
                               " RETURNING watermark", (HISTORIC_ACTOR,)).fetchone()[0]
        db.execute("INSERT INTO invalidated_sources(source,subject,watermark) VALUES(1,?,?)", (HISTORIC_ACTOR, watermark))
        db.commit()
        erased = (db.execute("SELECT bytes FROM code_snapshots").fetchall(), db.execute("SELECT receipt FROM code_children ORDER BY ordinal").fetchall())
    ctx.equal("erasing the source still clears retained Code snapshots and receipts", erased, ([(None,)], [(None,), (None,)]))
    return {"reader": migrated["schema_version"], "retained": {k: len(v) for k, v in before.items()},
            "dropped_indexes": CODE_INDEXES, "remaining_indexes": indexes, "dispatched": model.deliveries,
            "receipts": receipts, "code_tool_refusal": refused}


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



def final_artifact(ctx, pinned):
    """The worker writes run()'s return value as the card's artifact after run() ends; check that
    file, as the worker leaves it, before the case result is written."""
    write = ctx.write

    def checked(name, value):
        write(name, value)
        if name != "tool-contract-42.json" or ctx.write is write:
            return
        ctx.write = write
        left = json.loads((ctx.output / name).read_bytes())
        ctx.equal("the artifact the worker leaves holds contract version 42",
                  (left or {}).get("version"), pinned["version"])
        ctx.equal("the artifact the worker leaves names the 29 tools",
                  sorted(t.get("name") for t in (left or {}).get("tools", [])), sorted(t["name"] for t in pinned["tools"]))
    ctx.write = checked


def run(ctx):
    ctx.equal("a result with no business data, or an old failed receipt, is not read as confirmed",
              [outcome.state(v) == "confirmed" for v in ({}, {"state": "failed"}, None, {"ok": True}, {"id": 1})],
              [False, False, False, True, True])
    from tests.harness import contract_fields, cut_results, plugin_schemas, send_receipts, tool_picture_hints
    pinned = contract(ctx)
    contract_fields.verify(ctx, pinned)
    evidence, retired = live(ctx, pinned)
    ctx.write("direct-page-reader.json", direct_page(ctx))
    evidence["self_memory"] = self_memory(ctx)
    hosted = manager(ctx)
    evidence["bundled_manager"] = bundled_manager(ctx)
    evidence["image_result"] = image_result(ctx)
    evidence["plugin_schemas"] = plugin_schemas.exercise(ctx, Manager)
    evidence["cut_results"] = cut_results.exercise(ctx, Manager)
    evidence["send_receipts"] = send_receipts.exercise(ctx)
    evidence["tool_picture_hints"] = tool_picture_hints.run(ctx)
    if os.name == "posix":
        from tests.harness import command_records, device_link, turn_commands
        evidence["linked_computer"] = device_link.exercise(ctx, Manager, pair, PNG)
        evidence["turn_commands"] = turn_commands.exercise(ctx, Manager)
        evidence["command_records"] = command_records.exercise(ctx, Manager, pair)
    names = registration(ctx)
    names["approved_v63_install"] = approved_install(ctx)
    names["v63_pending_send"] = v63_pending_send(ctx)
    names["v63_reserved_request"] = v63_reserved_request(ctx)
    names["v63_compacted_turn"] = v63_compacted_turn(ctx)
    history = code_history(ctx)
    source = review(ctx)
    artifact = {
        "version": pinned["version"], "source": pinned["source"], "assumed": pinned["assumed"],
        "sha256": hashlib.sha256(json.dumps(pinned, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        "tools": [{k: t[k] for k in ("name", "namespace", "effect", "result_cacheable")} for t in pinned["tools"]],
        "observed": evidence}
    ctx.write("tool-name-retirement.json", {"undeclared": retired, "reserved_at_registration": names,
                                             "manager_methods": hosted["received"], "retired_code_history": history})
    ctx.write("copy-direction-cases.json", {"copied": {"request": hosted["received"]["copy"], "result": hosted["results"]["copy"],
                                                       "destination_sha256": hosted["copied_sha256"]},
                                            "directions": {k: {"request": hosted["received"][k], "result": hosted["results"][k]}
                                                           for k in ("device-copy", "to-device", "device-view")},
                                            "refused": {k: hosted["results"][k] for k, _, _ in COPY_REFUSED}})
    ctx.write("domain-source-review.json", source)
    final_artifact(ctx, pinned)
    return artifact
