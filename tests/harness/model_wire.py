"""What each model protocol is sent and what its answers leave behind, on the real owner: signed state replayed
as it came, cache breakpoints, reported usage, empty and refused answers, and a profile's own settings.

The assertions follow upstream's tests/unit/test_provider_protocols.py, tests/unit/test_gemini_empty_stop.py and
tests/integration/test_model_usage_cache_fields.py. Every model is a local vendor that answers by itself."""

import json
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tests.harness.compact import call
from tests.harness.drawing import base
from tests.harness.model_fallback import HOLD, NATIVE, READER, Chain, Vendor, chat, spare, spoken

WIRE = "tests/unit/test_provider_protocols.py::"
BOUNDS = "tests/unit/test_provider_native_result_boundaries.py::"
EMPTY = "tests/unit/test_gemini_empty_stop.py::"
CACHE = "tests/integration/test_model_usage_cache_fields.py::"
CREATED = ("cache_creation", "cache_creation_5m", "cache_creation_1h")
EFFORT = "LLM_REASONING_EFFORT"


def claude(*content, stop="end_turn", **usage):
    return {"id": "msg-1", "type": "message", "role": "assistant", "content": list(content), "stop_reason": stop,
            "usage": usage or {"input_tokens": 3, "output_tokens": 1}}


def text(value, **fields):
    return {"type": "text", "text": value, **fields}


def gemini(*parts, **usage):
    return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": list(parts)}}],
            "usageMetadata": usage or {"promptTokenCount": 3, "candidatesTokenCount": 1, "totalTokenCount": 4}}


START = {"action": "start", "goal": "核对资料"}


class Wire(Chain):
    """An owner with one vendor and one profile at a time."""

    def serving(self, vendor, name="head", **fields):
        return self.running({name: spare(base(vendor), name, **fields)})

    def one(self, vendor, *script, words="一句话"):
        """One turn on this script: its state, its result, and what each attempt keeps."""
        vendor.play(*script)
        execution, state = self.turn(words)
        kept = self.o.rows(
            "SELECT t.state,t.usage_json,t.provider FROM model_attempts t JOIN model_requests q ON q.id=t.logical "
            "JOIN activations a ON a.id=q.activation WHERE a.execution=? ORDER BY q.rowid,t.ordinal", execution)
        rows = [(row[0], json.loads(row[1] or "null"), row[2]) for row in kept]
        return state, self.result(execution), rows, execution

    def redirected(self, vendor, start, signed, *after):
        """A task whose sender writes again while the model is asked. `signed` answers that request; the bodies are
        those of the request it answered and of the next one."""
        vendor.play(start, HOLD, *after)
        event = self.o.human("task")
        answer = vendor.held.get(timeout=12)
        execution, = self.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        self.o.human("redirect after receipt")
        self.o.until(lambda: self.o.rows("SELECT count(*) FROM main_inputs WHERE execution=?", execution)[0][0] == 2)
        answer.put((signed, 0, 200))
        self.o.until(lambda: self.o.rows(
            "SELECT 1 FROM executions WHERE id=? AND state IN ('completed','held')", execution))
        return vendor.bodies[1], vendor.bodies[2], execution

    def inspected(self, execution):
        """Each model request of a turn as the operator is shown it, in order."""
        return [self.o.op("model", "inspect", logical, name="command operator model inspect <request> succeeds")
                for logical, in self.o.rows(
                    "SELECT q.id FROM model_requests q JOIN activations a ON a.id=q.activation "
                    "WHERE a.execution=? ORDER BY q.rowid", execution)]

    def receipts(self, execution):
        """What the model reads of each tool call of a turn, in order."""
        return [row[0] for row in self.o.rows(
            "SELECT i.paired_receipt FROM model_tool_intents i JOIN model_requests q ON q.id=i.logical "
            "JOIN activations a ON a.id=q.activation WHERE a.execution=? ORDER BY q.rowid,i.ordinal", execution)]

    def written(self, **chosen):
        """The cache-writing counts the usage page adds up."""
        query = urlencode({"range": "24h", "timezone": "UTC", **chosen})
        request = Request(f"http://{self.o.svc.address}/admin/v1/models/stats?{query}",
                          headers={"Authorization": "Bearer " + READER})
        with urlopen(request, timeout=10) as answer:
            summary = json.load(answer)["summary"]
        return [summary[name + "_input_tokens"] for name in CREATED]

    def loaded(self):
        """The chat profile as it is loaded."""
        routes, = self.o.rows("SELECT value FROM core_meta WHERE key='model-profile-routes'")[0]
        return json.loads(routes)["chat_agent"]["profile_binding"]["profile"]


def plain(value):
    """A request without the moving cache breakpoints."""
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items() if key != "cache_control"}
    return value


def replayed(ctx, protocol, node, field, before, after, receipt):
    """T3741: signed state, then the tool's result, then the new words, behind an unchanged beginning."""
    begun, later = before[field], after[field]
    kept = f"{protocol}: the next request begins with the one before it and offers the same tools"
    ctx.equal(kept, (plain(later[:len(begun)]) == plain(begun), after["tools"] == before["tools"]), (True, True))
    said = json.dumps(later[len(begun):], ensure_ascii=False)
    order = f"{protocol}: signed state, the tool's result and the new words follow in that order"
    places = [said.find('"signed"'), said.find(json.dumps(receipt, ensure_ascii=False)),
              said.find("redirect after receipt")]
    ctx.check(order, -1 not in places and places == sorted(places) and "_call_ids" not in said)
    return f"{WIRE}test_signed_tool_result_and_redirect_survive_journal[{node}]", kept, order


# (what the usage says of cache writing, what a call keeps of it), in upstream's order.
CREATIONS = [
    ({"cache_creation_input_tokens": 5,
      "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 2}}, (5, 3, 2), "0"),
    ({"cache_creation_input_tokens": 0,
      "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}}, (0, 0, 0), "0"),
    ({"cache_creation_input_tokens": 0}, (0, None, None), "0"),
    ({}, (None, None, None), "0"),
    ({"cache_creation_input_tokens": 5}, (5, None, None), "1"),
    ({"cache_creation_input_tokens": 5,
      "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 1}}, (5, 3, 1), "1"),
]


def writing(ctx, wire, vendor, supplier):
    """T1229: what one supplier's answers say of cache writing, on each call and added up."""
    names = []
    for index, (creation, expected, _) in enumerate(CREATIONS):
        before = [wire.written(), wire.written(profile_id=supplier), wire.written(task="chat_agent")]
        answer = claude(text("done"), input_tokens=10, cache_read_input_tokens=20, output_tokens=2, **creation)
        state, _, rows, _ = wire.one(vendor, answer)
        after = [wire.written(), wire.written(profile_id=supplier), wire.written(task="chat_agent")]
        grown = [[late - early for early, late in zip(*pair)] for pair in zip(before, after)]
        (kept, usage, provider), = rows
        names.append(f"{supplier}: a call keeps what usage {index} says of cache writing, and unsaid is not zero")
        ctx.equal(names[-1], (state, kept, provider, tuple(usage.get(name) for name in CREATED)),
                  ("completed", "response", supplier, expected))
        names.append(f"{supplier}: the totals of all, of the profile and of the purpose grow by usage {index}")
        ctx.equal(names[-1], grown, [[count or 0 for count in expected]] * 3)
    return names


def messages(ctx, wire, seen):
    """T1229, T3741, T3748, T3749 and the second half of T3753."""
    fields = spoken("anthropic_messages")
    with Vendor(claude()) as vendor:
        with wire.serving(vendor, "agm", **{**fields, "provider": "agm"}):
            others = writing(ctx, wire, vendor, "agm")
        with wire.serving(vendor, "anthropic", **fields):
            own = writing(ctx, wire, vendor, "anthropic")
            for index, (_, _, missing) in enumerate(CREATIONS):
                pair = slice(2 * index, 2 * index + 2)
                ctx.witness(f"{CACHE}test_claude_cache_statistics_use_returned_fields_across_supplier_names"
                            f"[creation{index}-expected{index}-{missing}]", *others[pair], *own[pair])

            for number, (extra, expected) in enumerate((({}, None), (CREATIONS[1][0], 0))):
                _, _, rows, _ = wire.one(vendor, claude(text("done"), input_tokens=10, cache_read_input_tokens=0,
                                                        output_tokens=2, **extra))
                usage = rows[0][1]
                name = f"cache writing that is {'zero' if expected == 0 else 'not said'} is kept as such, totals too"
                ctx.equal(name, [usage.get(key) for key in ("input", "total", *CREATED)],
                          [10 if expected == 0 else None, 12 if expected == 0 else None] + [expected] * 3)
                ctx.witness(f"{WIRE}test_claude_cache_creation_usage_keeps_missing_distinct_from_zero"
                            f"[usage_extra{number}-{expected}]", name)

            _, _, rows, _ = wire.one(vendor, claude(
                text("private response body"), stop="refusal", input_tokens=7, cache_read_input_tokens=3,
                cache_creation_input_tokens=1, output_tokens=2, output_tokens_details={"thinking_tokens": 1},
                cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1}))
            refused = "a refused Messages answer keeps its counts and only counts"
            ctx.equal(refused, (rows[0][0], {key: rows[0][1].get(key) for key in (
                "input", "output", "reasoning", "total", "cache", *CREATED)},
                {type(count).__name__ for count in rows[0][1].values()}),
                ("response_held", {"input": 11, "output": 2, "reasoning": 1, "total": 13, "cache": 3,
                                   "cache_creation": 1, "cache_creation_5m": 0, "cache_creation_1h": 1}, {"int"}))

            signed = [{"type": "thinking", "thinking": "private", "signature": "signed"},
                      {"type": "tool_use", "id": "call-1", "name": "yuki", "input": {"command": "help"}}]
            *_, execution = wire.one(vendor, claude(*signed, stop="tool_use"), claude(text("done")))
            first, later = vendor.bodies
            receipt, = wire.receipts(execution)
            moved = "the cache breakpoint moves from the first words to the tool's result"
            ctx.equal(moved, (first["messages"][0]["content"][-1].get("cache_control"),
                              ["cache_control" in block for block in later["messages"][0]["content"]],
                              later["messages"][-1]["content"], "cache_control" in later),
                      ({"type": "ephemeral"}, [False] * len(first["messages"][0]["content"]),
                       [{"type": "tool_result", "tool_use_id": "call-1", "content": receipt,
                         "cache_control": {"type": "ephemeral"}}], False))
            untouched = "what the model itself made is replayed as it was"
            ctx.equal(untouched, later["messages"][1]["content"], signed)
            ctx.witness(WIRE + "test_claude_conversation_cache_moves_after_tool_receipt_without_touching_checkpoint",
                        moved, untouched)

            answer = claude(*signed, stop="tool_use", input_tokens=10, cache_read_input_tokens=3,
                            cache_creation_input_tokens=2, output_tokens=4,
                            cache_creation={"ephemeral_5m_input_tokens": 2, "ephemeral_1h_input_tokens": 0},
                            output_tokens_details={"thinking_tokens": 2})
            start = claude({"type": "tool_use", "id": "start-1", "name": "manage_task", "input": START},
                           stop="tool_use")
            before, after, execution = wire.redirected(vendor, start, answer, claude(text("done")))
            node, *names = replayed(ctx, "Messages", "AnthropicMessagesProvider", "messages", before, after,
                                    wire.receipts(execution)[1])
            usage = json.loads(wire.attempts(execution)[1][5])
            counted = "the signed Messages answer's counts are kept"
            ctx.equal(counted, [usage.get(key) for key in ("input", "total", "cache", *CREATED, "output", "reasoning")],
                      [15, 19, 3, 2, 2, 0, 4, 2])
            ctx.witness(node, *names, counted)
    seen["messages"] = {"refused": rows[0][1], "signed": usage}
    return refused


def google(ctx, wire, seen):
    """T1230, T2849 to T2851, T3741, T3746, T3747 and the first half of T3753."""
    counts = {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11}

    def answer(finish, **content):
        return {"candidates": [{"finishReason": finish, **content}], "usageMetadata": counts}

    def used(**fields):
        return {"functionCall": {"name": "yuki", "args": {"command": "help"}, **fields.pop("native", {})}, **fields}

    with Vendor(gemini({"text": "ok"})) as vendor:
        with wire.running({"head": {**spare(base(vendor), "head", **spoken("gemini")), "model": "gemini-3.8-flash",
                                    "thinking_mode": "enabled", "reasoning_effort": "medium",
                                    "capabilities": ["tools", "reasoning"]}}):
            for node, content in (("empty-content", {"content": {}}), ("role-only", {"content": {"role": "model"}}),
                                  ("no-content", {}), ("empty-parts", {"content": {"role": "model", "parts": []}})):
                state, result, rows, execution = wire.one(vendor, answer("STOP", **content))
                name = f"a Gemini STOP with {node} is an empty finished answer that calls nothing"
                ctx.equal(name, (state, result["text"], rows[0][0], wire.receipts(execution)),
                          ("completed", "", "response", []))
                ctx.witness(f"{EMPTY}test_stop_without_parts_is_an_empty_completed_answer[{node}]", name)
            state, result, rows, _ = wire.one(vendor, answer("MAX_TOKENS", content={}))
            name = "a Gemini answer cut at its limit with no part is not finished and says nothing"
            ctx.equal(name, (state, result, rows[0][0]), ("held", None, "response_held"))
            ctx.witness(EMPTY + "test_max_tokens_without_parts_stays_truncated", name)
            for node, body in (("blocked", answer("SAFETY", content={})),
                               ("parts-not-list", answer("STOP", content={"parts": "not-a-list"})),
                               ("content-not-object", answer("STOP", content="not-an-object"))):
                state, result, rows, _ = wire.one(vendor, body)
                name = f"a Gemini answer that is {node} is refused"
                ctx.equal(name, (state, result, rows[0][0]), ("held", None, "response_held"))
                ctx.witness(f"{EMPTY}test_blocked_or_malformed_responses_stay_invalid[{node}]", name)

            _, _, rows, _ = wire.one(vendor, {
                "candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}],
                "secret": "private response body",
                "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 3, "thoughtsTokenCount": 2,
                                  "totalTokenCount": 17, "cachedContentTokenCount": 4}})
            refused = "a refused Gemini answer keeps its counts and only counts"
            ctx.equal(refused, (rows[0][0], {key: rows[0][1].get(key) for key in (
                "input", "output", "reasoning", "total", "cache")}, {type(n).__name__ for n in rows[0][1].values()}),
                ("response_held", {"input": 12, "output": 5, "reasoning": 2, "total": 17, "cache": 4}, {"int"}))

            _, _, rows, _ = wire.one(vendor, gemini({"text": "ok"}, promptTokenCount=10, candidatesTokenCount=2,
                                                    totalTokenCount=12, cachedContentTokenCount=0))
            absent = "a Gemini call leaves cache writing unknown, not zero"
            ctx.equal(absent, (rows[0][2], [rows[0][1].get(name) for name in CREATED]), ("gemini", [None] * 3))
            ctx.witness(CACHE + "test_absent_cache_creation_is_unknown_in_usage_records[gemini]", absent)

            vendor.paths.clear()
            shapes = len(vendor.header_shapes)
            signed = used(native={"id": "call-38"}, thoughtSignature="opaque-38")
            _, _, rows, _ = wire.one(vendor, gemini(
                signed, promptTokenCount=200, cachedContentTokenCount=120, candidatesTokenCount=10,
                thoughtsTokenCount=5, totalTokenCount=215), gemini({"text": "done"}))
            first, later = vendor.bodies
            config = first["generationConfig"]
            sent = "Gemini 3.8 Flash is asked at its own path, with its key, its thinking level and no temperature"
            ctx.equal(sent, (vendor.paths[0].endswith("/models/gemini-3.8-flash:generateContent"),
                             vendor.header_shapes[shapes].get("google_key"), config["thinkingConfig"],
                             "temperature" in config,
                             "yuki" in [tool["name"] for tool in first["tools"][0]["functionDeclarations"]]),
                      (True, True, {"thinkingLevel": "medium"}, False, True))
            back = "its signature and its own call id come back with the result, and its counts are kept"
            ctx.equal(back, (later["contents"][-2]["parts"],
                             later["contents"][-1]["parts"][0]["functionResponse"]["id"],
                             rows[0][1]["cache"], rows[0][1]["total"]), ([signed], "call-38", 120, 215))
            ctx.witness(WIRE + "test_gemini_38_flash_native_wire_and_usage_without_paid_call", sent, back)

            parts = [{"functionCall": {"name": "yuki", "args": {"command": "help"}}, "thoughtSignature": "signed"},
                     {"functionCall": {"name": "yuki", "args": {"command": "help model"}}}]
            *_, execution = wire.one(vendor, gemini(*parts), gemini({"text": "done"}))
            later, receipts = vendor.bodies[1], wire.receipts(execution)
            read = [next(iter(part["functionResponse"]["response"].values()))
                    for part in later["contents"][-1]["parts"]]
            name = "two Gemini calls are replayed with their one signature, and their results in the order of the calls"
            ctx.equal(name, (later["contents"][-2]["parts"], read, len(set(receipts)),
                             "_call_ids" in json.dumps(later)),
                      (parts, receipts, 2, False))
            ctx.witness(WIRE + "test_gemini_parallel_receipts_keep_signature_and_call_order", name)

            start = gemini({"functionCall": {"name": "manage_task", "args": START}})
            before, after, execution = wire.redirected(
                vendor, start, gemini(used(thoughtSignature="signed"), promptTokenCount=15, candidatesTokenCount=4,
                                      thoughtsTokenCount=2, totalTokenCount=21), gemini({"text": "done"}))
            node, *names = replayed(ctx, "Gemini", "GeminiProvider", "contents", before, after,
                                    wire.receipts(execution)[1])
            usage = json.loads(wire.attempts(execution)[1][5])
            counted = "the signed Gemini answer counts its thinking with its output"
            ctx.equal(counted, (usage["output"], usage["reasoning"]), (6, 2))
            ctx.witness(node, *names, counted)
    seen["gemini"] = {"refused": refused, "signed": usage}
    return refused


def completions(ctx, wire, seen):
    """T3741, T3743 and T3744."""
    with Vendor(chat()) as vendor:
        with wire.serving(vendor, provider="openai_compatible"):
            cited = {"id": "req-1", "choices": [{"finish_reason": "stop", "message": {
                "content": [text("answer")], "reasoning_content": "private",
                "annotations": [{"type": "url_citation", "url_citation": {"url": "https://example.com/source",
                                                                          "title": "Source"}}]}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                          "prompt_tokens_details": {"cached_tokens": 4},
                          "completion_tokens_details": {"reasoning_tokens": 3}}}
            state, result, rows, _ = wire.one(vendor, cited)
            name = "an answer in blocks is read as its text, with its thinking apart, its source and its counts"
            ctx.equal(name, (state, result["content"], result["reasoning_content"], result["citations"][0]["url"],
                             rows[0][1]["cache"], rows[0][1]["reasoning"]),
                      ("completed", "answer", "private", "https://example.com/source", 4, 3))
            ctx.witness(WIRE + "test_chat_reasoning_citations_and_usage[stop]", name)

            cited["choices"][0]["finish_reason"] = "length"
            state, result, rows, execution = wire.one(vendor, cited)
            partial = wire.inspected(execution)[0]["incomplete"]
            short = "the same answer cut at its limit is told as incomplete, with all it said so far"
            ctx.equal(short, (state, result, partial["status"], partial["content"], partial["reasoning_content"],
                              partial["citations"][0]["url"], rows[0][1]["cache"], rows[0][1]["reasoning"]),
                      ("held", None, "incomplete", "answer", "private", "https://example.com/source", 4, 3))
            ctx.witness(WIRE + "test_chat_reasoning_citations_and_usage[length]", short)

            signed = chat(calls=[call("call-1", "yuki", {"command": "help"})])
            signed["choices"][0]["message"]["reasoning_details"] = [{"type": "reasoning.encrypted", "data": "signed"}]
            before, after, execution = wire.redirected(vendor, chat(calls=[call("start-1", "manage_task", START)]),
                                                       signed, chat("done"))
            ctx.witness(*replayed(ctx, "Chat Completions", "OpenAICompatibleProvider", "messages", before, after,
                                  wire.receipts(execution)[1]))
            cut = chat("paid partial answer")
            cut["choices"][0]["finish_reason"] = "length"
            state, result, rows, _ = wire.one(vendor, cut)
            once = "a text answer cut at its limit is not finished, and no second request asks for the rest"
            ctx.equal(once, (state, result, [row[0] for row in rows], vendor.requests),
                      ("held", None, ["response_held"], 1))
            ctx.witness(BOUNDS + "test_text_only_truncation_spends_no_correction_request", once)
        chunks = [{"type": "thinking", "thinking": [text("private")]}, text("answer")]
        thought = {"choices": [{"finish_reason": "stop", "message": {"content": chunks}}]}
        with wire.serving(vendor, provider="mistral", thinking_mode="enabled", reasoning_effort="low",
                          capabilities=["tools", "reasoning"]):
            before, after, execution = wire.redirected(vendor, chat(calls=[call("start-2", "manage_task", START)]),
                                                       thought, thought)
            result = wire.result(execution)
        effort = "Mistral is asked with the profile's effort"
        ctx.equal(effort, before["reasoning_effort"], "low")
        apart = "Mistral's thinking blocks are kept apart from its answer"
        ctx.equal(apart, (result["content"], result["reasoning_content"]), ("answer", "private"))
        whole = "its blocks are sent back as they came"
        ctx.equal(whole, [turn["content"] for turn in after["messages"][len(before["messages"]):]
                          if turn["role"] == "assistant"], [chunks])
        ctx.witness(WIRE + "test_mistral_thinking_chunks_are_private_and_replay_losslessly", effort, apart, whole)
    seen["chat"] = {"blocks": name, "mistral": result}


def searching(ctx, wire, seen):
    """T3751 and T3752: Claude's own search, paused, and failed."""
    fields = {**spoken("anthropic_messages"), "capabilities": NATIVE, "search_mode": "native"}
    asked = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "recent launch"}}
    url = "https://example.org/launch"
    paused = claude(asked, stop="pause_turn", input_tokens=10, cache_read_input_tokens=3, output_tokens=1,
                    cache_creation_input_tokens=2,
                    cache_creation={"ephemeral_5m_input_tokens": 2, "ephemeral_1h_input_tokens": 0})
    found = claude(
        {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
            {"type": "web_search_result", "url": url, "title": "Launch", "encrypted_content": "opaque-result"}]},
        text("Launched today.", citations=[{"type": "web_search_result_location", "url": url, "title": "Launch",
                                            "encrypted_index": "opaque-index"}]),
        input_tokens=2, cache_read_input_tokens=5, output_tokens=4, cache_creation_input_tokens=0,
        cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0})
    failed = claude(
        {**asked, "id": "srvtoolu_2", "input": {"query": "news"}},
        {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_2",
         "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"}}, text("Search failed."))
    with Vendor(claude()) as vendor:
        with wire.serving(vendor, **fields):
            _, result, _, _ = wire.one(vendor, failed)
            events = result["native_events"]
            name = "a search Claude reports as failed is kept as failed, with its reason"
            ctx.equal(name, (events[-1]["status"], events[-1]["content"]["error_code"]), ("failed", "unavailable"))
            ctx.witness(WIRE + "test_claude_native_search_error_is_not_reported_as_completed", name)
            state, result, rows, _ = wire.one(vendor, paused, found)
            first, later = vendor.bodies
    seen["search"] = {"failed": events, "found": result}
    resumed = "a paused Claude search goes on from its own blocks, in a second request with its own counts"
    ctx.equal(resumed, (state, first["tools"][-1], later["messages"][-1], result["text"], result["citations"][0]["url"],
                        [[usage.get(key) for key in ("input", "output")] for _, usage, _ in rows]),
              ("completed",
               {"type": "web_search_20250305", "name": "web_search", "cache_control": {"type": "ephemeral"}},
               {"role": "assistant", "content": [asked]}, "Launched today.", url, [[15, 1], [7, 4]]))
    (_, before, _), (_, usage, _) = rows
    event = result["native_events"][0]
    whole = "the resumed search is told with the question it was asked, and both answers with all their counts"
    ctx.equal(whole, (event["id"], event["query"], event["content"][0]["encrypted_content"],
                      [usage.get(key) for key in ("cache", "total", *CREATED)], before["total"], len(vendor.bodies)),
              ("srvtoolu_1", "recent launch", "opaque-result", [5, 11, 0, 0, 0], 16, 2))
    ctx.witness(WIRE + "test_claude_native_search_pause_requires_explicit_continuation", resumed, whole)


def deepseek(ctx, wire, seen, refused):
    """T1230 and what is left of T3753."""
    done = {"id": "resp_1", "status": "completed", "output": [
        {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": "done", "annotations": []}]}]}
    with Vendor(done) as vendor:
        with wire.serving(vendor, provider="deepseek", protocol="responses"):
            _, _, rows, _ = wire.one(vendor, (400, {
                "error": {"message": "private response body"},
                "usage": {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17,
                          "output_tokens_details": {"reasoning_tokens": 3}}}))
            counts = "a refused DeepSeek answer keeps its counts and only counts"
            ctx.equal(counts, (rows[0][0], rows[0][1]),
                      ("rejected", {"input": 12, "output": 5, "total": 17, "reasoning": 3}))
            ctx.witness(WIRE + "test_rejected_provider_response_keeps_only_numeric_usage_diagnostics", *refused, counts)
            _, _, rows, _ = wire.one(vendor, {**done, "usage": {
                "input_tokens": 10, "output_tokens": 2, "total_tokens": 12,
                "input_tokens_details": {"cached_tokens": 0}}})
    absent = "a DeepSeek call leaves cache writing unknown, not zero"
    ctx.equal(absent, (rows[0][2], [rows[0][1].get(name) for name in CREATED]), ("deepseek", [None] * 3))
    ctx.witness(CACHE + "test_absent_cache_creation_is_unknown_in_usage_records[deepseek]", absent)
    seen["deepseek"] = rows[0][1]


def efforts(ctx, wire, seen):
    """T3737 and T3738: a profile's effort, and the variable that may stand above it."""
    unset = {key: value for key, value in os.environ.items() if key != EFFORT}
    unset["FALLBACK_READER"] = READER

    def write(effort):
        wire.write({"head": spare("http://127.0.0.1:9/v1", "head", reasoning_effort=effort,
                                  reasoning_effort_env=EFFORT)})

    told = {}
    for effort in ("low", "high", "none"):
        write(effort)
        with wire.o.svc.running(environment=unset):
            profile = wire.loaded()
        told[effort] = name = f"effort {effort} stands while the variable it names is not set"
        ctx.equal(name, (profile["reasoning_effort"], profile["thinking_enabled"]), (effort, False))
        # Upstream reads the variable from all its settings or from the model ones; Rust has one environment.
        for part in ("False", "True"):
            ctx.witness(f"{WIRE}test_profile_effort_is_not_overridden_by_an_unconfigured_environment[{part}-{effort}]",
                        name)
    write("low")
    with wire.o.svc.running(environment={**unset, EFFORT: "high"}):
        profile = wire.loaded()
    name = "the variable stands above the profile's effort once it is set"
    ctx.equal(name, profile["reasoning_effort"], "high")
    ctx.witness(WIRE + "test_explicit_environment_effort_still_overrides_profile", name)
    seen["efforts"] = sorted(told)


def renamed(ctx, wire, seen):
    """T3739: a vendor's name that means nothing here changes nothing but the name."""
    done = {"chat_completions": chat("done"), "anthropic_messages": claude(text("done")),
            "gemini": gemini({"text": "done"}), "responses": {"id": "resp_1", "status": "completed", "output": [
                {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "done", "annotations": []}]}]}}
    for protocol, answer in done.items():
        with Vendor(503, answer) as vendor:
            fields = {**spoken(protocol), "thinking_mode": "enabled", "capabilities": ["tools", "reasoning"]}
            same = spare(base(vendor), "same", timeout_seconds=60.0, default_max_output_tokens=8192, **fields)
            label = {"x-client-label": "operator-setting"}
            tables = [line for name in ("one", "two") for line in (
                f"[profiles.{name}.headers]", 'x-client-label = "operator-setting"')]
            wire.studio.profiles({name: {**same, "provider": "gateway-" + name} for name in ("one", "two")},
                                 extra=["[fallbacks]", 'chat_agent = ["two"]', *tables])
            with wire.o.svc.running(environment={**os.environ, "FALLBACK_READER": READER}):
                routes, = wire.o.rows("SELECT value FROM core_meta WHERE key='model-profile-routes'")[0]
                one = json.loads(routes)["chat_agent"]
                execution, state = wire.turn("task")
                sent = [row[:2] for row in wire.attempts(execution)]
            two, = one["profile_binding"]["fallbacks"]

            def settings(cfg):
                return {key: value for key, value in cfg["profile_binding"]["profile"].items()
                        if key not in ("provider", "id")}

            name = f"{protocol}: a profile whose vendor is renamed keeps every other setting, its protocol and address"
            ctx.equal(name, (settings(one) == settings(two), one.get("protocol") == two.get("protocol"),
                             one["endpoint"] == two["endpoint"],
                             [cfg["profile_binding"]["profile"]["provider"] for cfg in (one, two)]),
                      (True, True, True, ["gateway-one", "gateway-two"]))
            wires = f"{protocol}: both are sent the same request at the same path with the operator's header"
            ctx.equal(wires, (state, sent, vendor.bodies[0] == vendor.bodies[1], len(set(vendor.paths)),
                              [{"x-client-label": shape.get("client_label")} for shape in vendor.header_shapes]),
                      ("completed", [("one", 0), ("two", 1)], True, 1, [label] * 2))
            ctx.witness(f"{WIRE}test_custom_provider_name_keeps_explicit_protocol_and_connection[{protocol}]",
                        name, wires)
        seen[f"renamed-{protocol}"] = sent


def run(ctx):
    seen, wire = {}, Wire(ctx, "model-wire")
    refused = [google(ctx, wire, seen), messages(ctx, wire, seen)]
    completions(ctx, wire, seen)
    searching(ctx, wire, seen)
    deepseek(ctx, wire, seen, refused)
    efforts(ctx, wire, seen)
    renamed(ctx, wire, seen)
    ctx.write("model-wire.json", seen)
