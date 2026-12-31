"""Plugin tools with unusual schemas, equal reads asked twice, a restart, and the reader of stored results."""

import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

SCHEMAS = "tests/unit/test_capability_runtime_security.py::test_compilable_schemas_execute_once_through_real_catalog_and_original_receipt"
OFFSETS = "tests/unit/test_tool_artifact_text_offsets.py::"
PAGING = "tests/unit/test_tool_artifact_paging.py::"
ORPHANS = "tests/unit/test_tool_artifact_orphans.py::"


def toml(value):
    """A JSON value as one inline TOML value."""
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + "=" + toml(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(toml, value)) + "]"
    return json.dumps(value)


def probes():
    """What upstream's test_capability_runtime_security gives each schema, and the arguments it is called with."""
    deep, leaf = {"type": "string"}, "leaf"
    for _ in range(13):
        deep = {"type": "object", "properties": {"nested": deep}, "required": ["nested"]}
        leaf = {"nested": leaf}

    def pattern(text):
        return {"type": "object", "properties": {"query": {"type": "string", "pattern": text}}}
    return {
        "depth": (deep, leaf),
        "width": ({"type": "object", "properties": {f"field{n}": {"type": "string"} for n in range(256)}},
                  {"field0": "read the real field"}),
        "long_pattern": (pattern("^" + "a" * 257 + "$"), {"query": "a" * 257}),
        "optional_repeat": (pattern("^(a+)?$"), {"query": "a" * 1000}),
        "draft7": ({"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}, {}),
    }


def tool(name, schema):
    return (f'[[plugins.tools]]\nname="{name}"\ndescription="Probe {name}"\ncacheable=false\nparallel_read=false\n'
            f"schema={toml(schema)}\n")


def exercise(ctx, Manager):
    owner = Owner(ctx, "plugin-schemas", 63)
    peer = Manager(owner, ctx.working / "schema-peer")
    ready, cases = peer.folder / "ready.json", probes()
    calls = [call("schema-" + case, "probe_" + case, arguments) for case, (_, arguments) in cases.items()]
    calls += [call(f"same-{n}", "read_fixture", {"value": "same"}) for n in (1, 2)]
    with Recorder() as model:
        owner.config(model, binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, []) + "".join(tool("probe_" + case, schema) for case, (schema, _) in cases.items())
                      + tool("read_fixture", {"type": "object"}) + tool("hold", {"type": "object"}))
        server = subprocess.Popen([*owner.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True)
        try:
            owner.svc.address = json.loads(server.stdout.readline())["listen"]
            owner.until(ready.is_file)
            event = owner.human("把几个工具都试一下")
            _, answer = owner.wire(model)
            reply(answer, calls=[*calls, call("hold", "hold", {})])
            for _ in calls:
                peer.answer(peer.take(), {"compiled_input_seen": True})
            ctx.equal("after every answered call the batch is held by its last one", peer.take()["params"]["name"], "hold")
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()
        ready.unlink()
        with owner.svc.running():
            owner.until(ready.is_file)
            wire, answer = owner.wire(model, timeout=30)
            seen = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
            frames = [json.loads(line)["params"] for line in (peer.folder / "frames.jsonl").read_text(encoding="utf-8").splitlines()]
            states = dict(owner.rows("SELECT i.call_id,o.state FROM model_tool_intents i JOIN operations o"
                                     " ON o.namespace=i.execution AND o.operation_id=i.operation_id"))

            def got(key):
                return seen[key].get("data", seen[key]).get("compiled_input_seen"), states[key]
            for case, (_, arguments) in cases.items():
                name = f"a tool with a {case} schema runs once with its arguments, and its original result outlives a restart"
                ctx.equal(name, ([f["arguments"] for f in frames if f["name"] == "probe_" + case], got("schema-" + case)),
                          ([arguments], (True, "confirmed")))
                ctx.witness(f"{SCHEMAS}[{case}]", name)
            twice = "the same read asked twice in one response is run twice, and each has its result"
            ctx.equal(twice, ([f["arguments"] for f in frames if f["name"] == "read_fixture"], got("same-1"), got("same-2")),
                      ([{"value": "same"}] * 2, (True, "confirmed"), (True, "confirmed")))
            ctx.witness("tests/integration/test_new_call_read_facts.py::test_runner_does_not_reuse_a_different_read_call[True]", twice)
            reply(answer, "done")
            owner.finished(event)
            stored(ctx, owner, event)
            disabled(ctx, owner, peer, model)
    return {"frames": len(frames)}


def disabled(ctx, owner, peer, model):
    """A plugin is disabled between a read and the same read asked again in the next answer."""
    event = owner.human("读一下现在的样例")
    _, answer = owner.wire(model)
    reply(answer, calls=[call("read-1", "read_fixture", {"value": "same"})])
    peer.answer(peer.take(), {"value": "same"})
    before, answer = owner.wire(model)
    ran = len((peer.folder / "frames.jsonl").read_text(encoding="utf-8").splitlines())
    owner.op("host", "enable", "manager", "false")
    reply(answer, calls=[call("read-2", "read_fixture", {"value": "same"})])
    after, answer = owner.wire(model)
    seen = {m["tool_call_id"]: json.loads(m["content"]) for m in after["messages"] if m.get("tool_call_id", "").startswith("read-")}
    name = "a read asked again after its plugin was disabled is refused, not given the earlier result, by the same tool table"
    ctx.equal(name, (seen["read-1"].get("data", seen["read-1"]), "error" in seen["read-1"], seen["read-2"]["ok"], seen["read-2"]["error"],
                     len((peer.folder / "frames.jsonl").read_text(encoding="utf-8").splitlines()) - ran, after["tools"] == before["tools"]),
              ({"value": "same"}, False, False, "plugin_tool_denied", 0, True))
    ctx.witness("tests/integration/test_new_call_read_facts.py::test_runner_does_not_reuse_a_different_read_call[False]", name)
    reply(answer, "done")
    owner.finished(event)


def stored(ctx, owner, event):
    """The reader of stored results. Upstream writes its archives beside the test; here one stored result is put in place."""
    (execution, operation), = owner.rows("SELECT i.execution,i.operation_id FROM model_tool_intents i JOIN executions x"
                                         " ON x.id=i.execution WHERE x.source=? AND i.call_id='schema-draft7'", event)
    handle = "a" * 32

    def write(sql, *args):
        with closing(sqlite3.connect(owner.svc.data / "core.sqlite", timeout=10)) as db:
            db.execute(sql, args)
            db.commit()

    def put(body):
        write("INSERT INTO tool_artifacts VALUES(?1,?2,?3,?4,?5) ON CONFLICT(handle) DO UPDATE SET version=?2,body=?5",
              handle, hashlib.sha256(body.encode()).hexdigest(), execution, operation, body)

    def read(operation, budget=8000, **how):
        write("UPDATE execution_tool_views SET page_budget=? WHERE execution=?", budget, execution)
        return owner.op("tools", "read-artifact", execution, owner.actor,
                        json.dumps({"handle": handle, "operation": operation, **how}, ensure_ascii=False))

    def size(page):
        """What the reader counts against its budget: the page in its whole receipt."""
        return len(json.dumps({"ok": True, "data": page, "retryable": False, "mutation_committed": False,
                               "provider_id": "artifacts", "tool_name": "read_tool_artifact"}, ensure_ascii=False))

    def same(node, name, actual, expected):
        ctx.equal(name, actual, expected)
        ctx.witness(node, name)

    for case, prefix in (("sharp-s", "ßx"), ("dotted-i", "İx"), ("ligature", "ﬃx")):
        text = prefix + "TARGETend"
        put(text)
        page = read("text", query="target", limit=6)
        same(f"{OFFSETS}test_search_after_casefold_expansion_preserves_original_coordinates[{case}]",
             f"a search behind a {case} gives the place in the original text",
             [page[k] for k in ("query_matched", "total_characters", "offset", "content", "next_offset")],
             [True, len(text), len(prefix), "TARGET", len(prefix) + 6])
    for case, text, query, offset, start, expected in (
            ("chinese-prefix", "中xTARGETend", "target", 0, 2, "TARGET"), ("expanded-match", "Straße!", "STRASSE", 0, 0, "Straße"),
            ("original-offset", "first TARGET last TARGET", "target", 10, 18, "TARGET"),
            ("expanded-before-offset", "ßTARGETxTARGETend", "target", 8, 8, "TARGET"), ("plain-page", "ßxTARGETend", "", 2, 2, "TARGET")):
        put(text)
        page, end = read("text", query=query, offset=offset, limit=6), start + len(expected)
        same(f"{OFFSETS}test_text_search_and_paging_keep_original_bytes[{case}]", f"a text page keeps the original text: {case}",
             [page[k] for k in ("offset", "content", "total_characters", "next_offset")],
             [start, expected, len(text), end if end < len(text) else None])
    put("原文ßtext")
    page = read("text", query="absent", offset=2)
    same(OFFSETS + "test_missing_text_query_does_not_return_an_unrelated_slice", "a text without the words gives no other part of it",
         [page[k] for k in ("query_matched", "offset", "content", "next_offset", "total_characters")], [False, 2, "", None, len("原文ßtext")])

    query = "原始搜索词" * 60
    value, path = {"match": query, "large": "原" * (2 * 1024 * 1024)}, ["nested"] * 65
    for _ in path:
        value = {"nested": value}
    put(json.dumps(value, ensure_ascii=False))
    page, found = read("get", path=[*path, "large"], limit=100), read("search", 16000, query=query)["matches"][0]
    rest = read("get", path=[*path, "match"], offset=100, limit=1000)
    same(ORPHANS + "test_stored_result_can_be_read_by_deep_path_and_full_query", "a value 65 levels down is found by its whole text and read in parts",
         [page["value"], page["next_offset"], page["total_characters"], found["matched_path"], found.get("value_omitted"),
          rest["value"], rest["next_offset"]],
         ["原" * 100, 100, 2 * 1024 * 1024, [*path, "match"], True, query[100:], None])
    put(json.dumps({"before": [[] for _ in range(50001)], "matches": ["needle"] * 129}))
    first, rest = (read("search", 50000, query="needle", limit=120, offset=offset) for offset in (0, 120))
    same(ORPHANS + "test_search_reaches_late_stored_nodes_and_respects_requested_page", "a search reaches what stands behind 50001 other values, a page at a time",
         [len(first["matches"]), first["next_offset"], len(rest["matches"]), rest["next_offset"]], [120, 120, 9, None])

    for text_mode, operation, field, total in ((False, "get", "value", 1000001), (True, "text", "content", 100001)):
        put("x" * total if text_mode else json.dumps({"ok": True, "data": "x" * total}))
        last = read(operation, 10000, offset=total - 2, limit=2)
        page = read(operation, size(last), offset=total - 2, limit=2)
        same(f"{PAGING}test_eof_metadata_can_fit_when_the_preceding_cursor_does_not[{text_mode}]",
             f"the last {field} page fits a budget that a page with a cursor would not",
             [page == last, page["next_offset"], page[field]], [True, None, "xx"])
    put(json.dumps({"ok": True, "data": {"item": {"b": "hit", "a": "hit", "nested": ["hit", "hit"]}}}))
    same(PAGING + "test_search_deduplicates_parent_records_but_preserves_first_match_and_array_paths",
         "a search names a record once, by its first match, and each list entry by its place",
         [[m["path"], m["matched_path"]] for m in read("search", 10000, query="hit", limit=20)["matches"]],
         [[["item"], ["item", "a"]], [["item", "nested", 0]] * 2, [["item", "nested", 1]] * 2])
    put(json.dumps({"ok": True, "data": [{"hit": "x" * 30}, {"hit": "y" * 30}]}))
    whole = read("search", 10000, query="hit", limit=2)
    first = {**whole, "matches": whole["matches"][:1], "next_offset": 1}
    same(PAGING + "test_search_does_not_omit_a_value_to_fill_a_partially_used_page",
         "a match that does not fit waits for the next page with its value", read("search", size(first), query="hit", limit=2), first)
