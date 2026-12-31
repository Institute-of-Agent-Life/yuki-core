"""What a provider is told of whose request it gets, what its refusals mean for a Work, and what the operator reads
and saves of the models. One owner; each scene saves the model file it needs while the owner runs.

The assertions follow upstream's tests/integration/test_provider_quota_exhaustion_e2e.py,
tests/unit/test_provider_protocols.py, tests/unit/test_provider_native_result_boundaries.py and
tests/integration/test_model_fallback_chain_e2e.py. Every model is a local vendor that answers by itself."""

import json
import os
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.harness.compact import call
from tests.harness.drawing import base
from tests.harness.model_fallback import E2E, KEYLESS, NATIVE, Vendor, chat, hop, refused_url, responses, spare, spoken
from tests.harness.model_wire import BOUNDS, START, WIRE, Wire, claude, gemini, text

QUOTAS = "tests/integration/test_provider_quota_exhaustion_e2e.py::"
OPERATOR = "fixture-model-provider-000000000000000000"
ENVIRONMENT_KEY = "provider-key-only-in-the-environment"

DONE = {"chat_completions": chat("done"), "anthropic_messages": claude(text("done")), "gemini": gemini({"text": "done"}),
        "responses": responses({"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                                "content": [{"type": "output_text", "text": "done", "annotations": []}]})}
BEGIN = {"chat_completions": chat(calls=[call("start-1", "manage_task", START)]),
         "anthropic_messages": claude({"type": "tool_use", "id": "start-1", "name": "manage_task", "input": START},
                                      stop="tool_use"),
         "gemini": gemini({"functionCall": {"name": "manage_task", "args": START}}),
         "responses": responses({"type": "function_call", "id": "fc_1", "call_id": "start-1", "name": "manage_task",
                                 "arguments": json.dumps(START)})}
OPENAI_QUOTA = {"error": {"code": "credit_balance_exhausted", "message": "You have no credits remaining.",
                          "param": None, "type": "insufficient_quota"}}
DEEPSEEK_402 = {"error": {"message": "Insufficient Balance", "type": "unknown_error", "param": None,
                          "code": "invalid_request_error"}}
QUOTA, RATE = "quota_exhausted", "rate_limited"
# case: (protocol, what the provider answers, the kind of failure, whether a Work asks again)
REFUSALS = {
    "Q1_openai_429_quota_production": ("chat_completions", (429, OPENAI_QUOTA), QUOTA, False),
    "Q2_openai_429_quota_documented": ("chat_completions", (429, {"error": {
        **OPENAI_QUOTA["error"], "code": "insufficient_quota"}}), QUOTA, False),
    "Q3_openai_429_rate_limit": ("chat_completions", (429, {"error": {
        "code": "rate_limit_exceeded", "message": "Rate limit reached.", "param": None, "type": "requests"}},
        {"Retry-After": "20"}), RATE, True),
    "Q4_429_without_body": ("chat_completions", (429, b""), RATE, True),
    "Q4_429_non_json_body": ("chat_completions", (429, b"busy"), RATE, True),
    "Q7_deepseek_402": ("chat_completions", (402, DEEPSEEK_402), "rejected", False),
    "Q7_openrouter_402": ("chat_completions", (402, {"error": {"code": 402, "message": "Insufficient credits."}}),
                          "rejected", False),
    "Q1_openai_429_quota_production_responses": ("responses", (429, OPENAI_QUOTA), QUOTA, False),
    "Q5_gemini_429_resource_exhausted": ("gemini", (429, {"error": {
        "code": 429, "message": "Quota exceeded.", "status": "RESOURCE_EXHAUSTED"}}), RATE, True),
    "Q7_gemini_402": ("gemini", (402, {"error": {
        "code": 402, "message": "Your prepayment credits are depleted.", "status": "RESOURCE_EXHAUSTED"}}),
        "rejected", False),
    "Q6_anthropic_429_rate_limit": ("anthropic_messages", (429, {"type": "error", "error": {
        "type": "rate_limit_error", "message": "Slow down."}}), RATE, True),
    "Q7_anthropic_402_billing": ("anthropic_messages", (402, {"type": "error", "error": {
        "type": "billing_error", "message": "Billing."}}), "rejected", False),
    "Q7_anthropic_400_low_balance": ("anthropic_messages", (400, {"type": "error", "error": {
        "type": "invalid_request_error", "message": "Your credit balance is too low."}}), "invalid_request", False),
}


class Live(Wire):
    """The owner whose operator saves a new model file for each scene."""

    def __init__(self, ctx, name):
        super().__init__(ctx, name)
        (self.studio.data / "operators.toml").write_text(
            '[[operators]]\nprincipal_id="00000000-0000-4000-8000-000000000653"\ntoken_env="FALLBACK_READER"\n'
            'capabilities=["control.config.file.content.read","control.config.file.mutate"]\n')
        self.write({"head": spare(refused_url(), "head")})

    def environment(self):
        return {**os.environ, "FALLBACK_READER": OPERATOR, "PROFILE_HEALTH_TEST_KEY": ENVIRONMENT_KEY}

    def admin(self, path="", body=None):
        """One call of the Admin HTTP API: its status and its data."""
        request = Request(f"http://{self.o.svc.address}/admin/v1/models{path}",
                          data=None if body is None else json.dumps(body).encode(),
                          headers={"Authorization": "Bearer " + OPERATOR, "Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=12) as answer:
                return answer.status, json.load(answer)["data"]
        except HTTPError as refused:
            with refused:
                return refused.code, json.load(refused)["problem"]

    def save(self, document):
        """Saves the whole model document over the one that is there: the status of that."""
        return self.admin("/apply", {"request_id": str(uuid.uuid4()), "expected_revision": self.admin()[1]["revision"],
                                     "document": document})[0]

    def serve(self, *profiles, model=None):
        """The profiles of the next scene, (vendor, fields) each. The first is the head. `model` names their model."""
        document = self.admin()[1]["document"]
        names = ["head", "fallback"][:len(profiles)]
        document["profiles"] = {name: {**spare(base(vendor), name, **fields), **({"model": model} if model else {})}
                                for name, (vendor, fields) in zip(names, profiles)}
        document["fallbacks"] = {"chat_agent": names[1:]} if names[1:] else {}
        self.ctx.equal("a scene's model file is saved over the Admin API", self.save(document), 200)

    def chain(self):
        """The fallbacks chat is loaded with."""
        routes, = self.o.rows("SELECT value FROM core_meta WHERE key='model-profile-routes'")[0]
        return [spare["profile_binding"]["id"]
                for spare in json.loads(routes)["chat_agent"]["profile_binding"].get("fallbacks", [])]

    def health(self):
        with urlopen(f"http://{self.o.svc.address}/healthz", timeout=5) as answer:
            return json.load(answer)

    def reserved(self, execution):
        """How many requests the budget of a turn's root is charged with."""
        return self.o.rows(
            "SELECT reserved_requests FROM root_budgets WHERE root=(SELECT q.root FROM model_requests q "
            "JOIN activations a ON a.id=q.activation WHERE a.execution=? LIMIT 1)", execution)[0][0]


def document(ctx, live, seen):
    """T1194: the chains are part of the document the operator reads and saves."""
    first = live.admin()[1]["document"]
    none = "a model document without a chain says so with an empty mapping"
    ctx.equal(none, first["fallbacks"], {})
    first["profiles"]["backup"] = dict(first["profiles"]["head"])
    applied = (live.save({**first, "fallbacks": {"chat_agent": ["backup"]}}), live.chain())
    shown = live.admin()[1]["document"]
    again = (live.save(shown), live.chain())
    file = live.studio.data / "model_profiles.toml"
    kept = "a saved chain is loaded, shown, and still there when the document is saved back as it was read"
    ctx.equal(kept, (applied, shown["fallbacks"], again, "[fallbacks]" in file.read_text()),
              ((200, ["backup"]), {"chat_agent": ["backup"]}, (200, ["backup"]), True))
    before = file.read_bytes()
    refused = (live.save({**shown, "fallbacks": {"chat_agent": ["missing"]}}), live.chain())
    wrong = "a chain that names no profile is refused, and the file and the loaded chain stay"
    ctx.equal(wrong, (refused, file.read_bytes() == before), ((422, ["backup"]), True))
    older = {key: value for key, value in shown.items() if key != "fallbacks"}
    unsaid = (live.save(older), live.chain())
    cleared = (live.save({**older, "fallbacks": {}}), live.chain())
    said = "a document without the field keeps the chain, and an empty mapping clears it from the file"
    ctx.equal(said, (unsaid, cleared, "[fallbacks]" in file.read_text()), ((200, ["backup"]), (200, []), False))
    ctx.witness(E2E + "test_admin_snapshot_round_trips_fallbacks", none, kept, wrong, said)
    seen["document"] = shown["fallbacks"]


def health(ctx, live, seen):
    """Health says whether chat has a model and its key, wherever the key is, and asks nobody."""
    with Vendor(500) as vendor:
        told = {}
        for source, fields in (("sidecar", {}), ("environment", {"api_key_env": "PROFILE_HEALTH_TEST_KEY"}),
                               ("nowhere", KEYLESS)):
            live.serve((vendor, fields))
            payload = live.health()
            told[source] = (payload["llm_configured"], any(
                key in json.dumps(payload) for key in (ENVIRONMENT_KEY, "draw-key-synthetic")))
        ctx.equal("health tells a model whose key is there from one whose key is missing, and shows no key", told,
                  {"sidecar": (True, False), "environment": (True, False), "nowhere": (False, False)})
        ctx.equal("health asks no model", vendor.requests, 0)
    seen["health"] = told


def budget(ctx, live, seen):
    """Only what was sent is charged: a head without its key costs nothing."""
    with Vendor(503) as head, Vendor(chat()) as fallback:
        charged = {}
        for case, fields in (("keyless", KEYLESS), ("unavailable", {})):
            live.serve((head, fields), (fallback, {}))
            execution, state = live.turn()
            charged[case] = (state, head.requests, live.reserved(execution))
        ctx.equal("a hop that sent nothing is not charged, one that was refused is", charged,
                  {"keyless": ("completed", 0, 1), "unavailable": ("completed", 1, 2)})
    seen["charged"] = charged


def working(live, execution):
    """A turn's Work: its status, when the turn goes on, and why it waits."""
    return live.o.rows("SELECT n.status,t.ready_after,t.diagnostic FROM main_turns t JOIN work_runs w "
                       "ON w.execution=t.execution JOIN work_nodes n ON n.id=w.work WHERE t.execution=?", execution)


def refusal(ctx, live, vendor, case, seen):
    """T1472 and the second half of T1473: one refusal of a request of a Work."""
    protocol, step, category, again = REFUSALS[case]
    vendor.play(BEGIN[protocol], step, DONE[protocol])
    began = int(time.time() * 1000)
    event = live.o.human("核对资料")
    execution = live.o.until(lambda: live.o.rows(
        "SELECT x.id FROM executions x JOIN activations a ON a.execution=x.id JOIN model_requests q "
        "ON q.activation=a.id JOIN model_attempts t ON t.logical=q.id WHERE x.source=? AND t.state='rejected'",
        event))[0][0]
    if again:
        (status, due, reason), = live.o.until(lambda: [
            row for row in working(live, execution) if row[0] == "queued" and row[2]])
    else:
        live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", execution))
        (status, due, reason), = working(live, execution)
    asked = vendor.requests
    second = live.inspected(execution)[1]
    named = f"a refusal ({case}) is one request of its own kind, which its Work {'waits out' if again else 'stops at'}"
    ctx.equal(named, (second["error"]["category"], len(second["physical_attempts"]), asked, status == "queued"),
              (category, 1, 2, again))
    names = [named]
    if case.startswith("Q3"):
        names.append("a rate limit is not asked again before its Retry-After")
        ctx.check(names[-1], began + 20000 <= due <= began + 32000 and reason == category)
        # Its person need not wait that long: what they say now asks at once.
        live.o.human("现在再试一次")
    if again:
        live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
        ctx.equal(f"the Work ({case}) sends the refused request again as it was, and goes on",
                  vendor.bodies[2] == vendor.bodies[1], True)
    ctx.witness(f"{QUOTAS}test_refusal_category_per_provider[{case}]", *names)
    if case.startswith("Q3"):
        ctx.witness(f"{QUOTAS}test_work_activation_stops_on_quota_and_requeues_rate_limit[{case}]", *names)
    seen[case] = {"category": category, "status": status, "reason": reason}


def refusals(ctx, live, seen):
    """T1472 to T1475."""
    with Vendor(500) as vendor:
        for protocol in DONE:
            live.serve((vendor, {**spoken(protocol), "max_retries": 2}))
            for case, (spoke, *_) in REFUSALS.items():
                if spoke == protocol:
                    refusal(ctx, live, vendor, case, seen)
        vendor.play((429, OPENAI_QUOTA))
        live.serve((vendor, {}))
        quota = "the connection test names an exhausted quota"
        ctx.equal(quota, live.admin("/test", {"profile_id": "head"})[1]["error_category"], "quota")
        ctx.witness(QUOTAS + "test_admin_connection_test_reports_quota_for_the_production_body", quota)
        with Vendor(chat()) as fallback:
            live.serve((vendor, {"max_retries": 2}), (fallback, {}))
            for case, switches in (("Q1_openai_429_quota_production", True), ("Q7_deepseek_402", False)):
                vendor.play(REFUSALS[case][1])
                fallback.play(chat())
                execution, state = live.turn()
                (hops, error), = live.walked(execution)
                category = REFUSALS[case][2]
                name = f"a chain {'moves on from' if switches else 'stays at'} a head that answers {case}"
                ctx.equal(name, (state, hops, error and error["category"], fallback.requests), (
                    "completed", [hop(0, "head", "failed_not_accepted", 1, category), hop(1, "fallback", "success", 1)],
                    None, 1) if switches else ("held", [hop(0, "head", "failed", 1, category)], category, 0))
                ctx.witness(f"{QUOTAS}test_fallback_rule_is_unchanged[{case}-{switches}]", name)


KINDS = {"chat_completions": "OpenAICompatibleProvider", "responses": "OpenAIResponsesProvider",
         "anthropic_messages": "AnthropicMessagesProvider", "gemini": "GeminiProvider"}


def sessions(ctx, live, seen):
    """T3740: each request says in a header whose it is, and its body does not."""
    for protocol, kind in KINDS.items():
        with Vendor(DONE[protocol]) as vendor:
            live.serve((vendor, spoken(protocol)))
            _, state, bodies = *live.turn("task"), list(vendor.bodies)
            vendor.play(BEGIN[protocol], DONE[protocol])
            execution, worked = live.turn("task")
            bodies += vendor.bodies
            tested = live.admin("/test", {"profile_id": "head"})[0]
            (place, window, work), = live.o.rows(
                "SELECT t.conversation,t.window,w.work FROM main_turns t JOIN work_runs w ON w.execution=t.execution "
                "WHERE t.execution=?", execution)
            saved = [json.loads(raw) for raw, in reversed(live.o.rows(
                "SELECT coalesce(t.hop_request,q.request_json) FROM model_attempts t JOIN model_requests q "
                "ON q.id=t.logical ORDER BY t.rowid DESC LIMIT 3"))]
            told = list(vendor.sessions)
        main = f"yuki:{place}:g{window}:"
        name = f"{protocol}: a turn, a Work and a request of nobody's each say whose they are, each for itself"
        ctx.equal(name, (state, worked, tested, told),
                  ("completed", "completed", 200, [main + "main", main + "main", main + "work:" + work, None]))
        inside = f"{protocol}: the bodies are those saved before that was known, and do not hold it"
        ctx.equal(inside, (bodies == saved, [part in json.dumps(bodies) for part in ("x-session-id", main)]),
                  (True, [False, False]))
        ctx.witness(f"{WIRE}test_business_session_metadata_is_per_request_and_outside_prompt[{kind}]", name, inside)
    seen["session"] = "yuki:<conversation>:g<window>:work:<work> or main"


def native(protocol, *calls):
    """An answer that is only a search the provider made itself, and maybe local calls beside it."""
    if protocol == "anthropic_messages":
        return claude(
            {"type": "thinking", "thinking": "private", "signature": "original-signature"},
            {"type": "server_tool_use", "id": "search-original", "name": "web_search", "input": {"query": "audit"}},
            {"type": "web_search_tool_result", "tool_use_id": "search-original", "content": [
                {"type": "web_search_result", "url": "https://example.org/source", "title": "Source",
                 "encrypted_content": "opaque-source"}]},
            *({"type": "tool_use", "id": name, "name": "yuki", "input": arguments} for name, arguments in calls),
            stop="tool_use" if calls else "end_turn", input_tokens=10, output_tokens=3, cache_read_input_tokens=0,
            cache_creation_input_tokens=0)
    if protocol == "gemini":
        answer = gemini(
            {"toolCall": {"id": "search-original", "toolType": "GOOGLE_SEARCH_WEB", "args": {"queries": ["audit"]}},
             "thoughtSignature": "original-signature"},
            {"toolResponse": {"id": "search-original", "response": {"source": "https://example.org/source"}}},
            *({"functionCall": {"id": name, "name": "yuki", "args": arguments}, "thoughtSignature": f"signature-{index}"}
              for index, (name, arguments) in enumerate(calls)),
            promptTokenCount=10, candidatesTokenCount=3, totalTokenCount=13)
        answer["candidates"][0]["groundingMetadata"] = {"groundingChunks": [
            {"web": {"uri": "https://example.org/source", "title": "Source"}}]}
        return answer
    return {**responses(
        {"type": "reasoning", "id": "reason-original", "summary": [], "encrypted_content": "original-opaque"},
        {"type": "web_search_call", "id": "search-original", "status": "completed",
         "action": {"type": "search", "query": "audit"}},
        *({"type": "function_call", "id": f"fc-{index}", "call_id": name, "name": "yuki",
           "arguments": json.dumps(arguments)} for index, (name, arguments) in enumerate(calls))),
        "usage": {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}}


SAME = [("duplicate", {"command": "help"}), ("duplicate", {"command": "help model"})]
SEARCHED = [{"id": "search-original", "query": "audit", "status": "completed"}]


def searches(ctx, live, seen):
    """T3730 to T3732, T3750 and T3725: what a provider's own search leaves behind."""
    kinds = [(protocol, kind, {}) for protocol, kind in KINDS.items() if protocol != "chat_completions"]
    kinds.append(("responses", "DeepSeekResponsesProvider", {"provider": "deepseek", "model": "deepseek-v4-pro"}))
    for protocol, kind, more in kinds:
        fields = {**spoken(protocol), "capabilities": NATIVE, "search_mode": "native", "max_retries": 3, **more}
        model = fields.pop("model", None)
        with Vendor(500) as vendor:
            live.serve((vendor, fields), model=model)
            state, result, rows, execution = live.one(vendor, native(protocol))
            asked, shown = vendor.requests, live.inspected(execution)[0]
            whole = f"{kind}: an answer that is only its own search is a finished, empty one that calls nothing"
            ctx.equal(whole, (state, result["text"], asked, rows[0][1]["total"], shown["searches"], shown["tools"],
                              shown["incomplete"]), ("completed", "", 1, 13, SEARCHED, [], None))
            before, after, _ = live.redirected(vendor, BEGIN[protocol], native(protocol), DONE[protocol])
            sent = json.dumps(after)
            back = f"{kind}: the search and its private state go back with the next request, which offers the same tools"
            ctx.equal(back, ("search-original" in sent, any(
                private in sent for private in ("original-signature", "original-opaque")), after["tools"] == before["tools"]),
                (True, True, True))
            ctx.witness(f"{BOUNDS}test_native_only_complete_keeps_real_checkpoint_usage_and_http_shape[{kind}]",
                        whole, back)
            if kind == "DeepSeekResponsesProvider":
                continue
            for beside in ((True, False) if protocol == "responses" else (True,)):
                answer = native(protocol, *SAME)
                if not beside:
                    answer["output"] = [item for item in answer["output"] if item["type"] != "web_search_call"]
                state, result, rows, execution = live.one(vendor, answer)
                shown = live.inspected(execution)[0]
                name = f"{kind}: two calls of one name run nowhere, search {'beside them' if beside else 'or not'}"
                ctx.equal(name, (state, result, vendor.requests, live.receipts(execution), rows[0][1]["total"],
                                 shown["incomplete"], shown["searches"], shown["response"] == answer),
                          ("held", None, 1, [], 13, {"status": "incomplete",
                                                    "incomplete_reason": "duplicate_tool_call_id"},
                           SEARCHED if beside else [], True))
                ctx.witness(BOUNDS + (
                    f"test_duplicate_local_ids_are_not_executable_and_keep_native_result[{beside}]"
                    if protocol == "responses" else
                    f"test_native_duplicate_claude_gemini_preserves_paid_raw_state[{kind}]"), name)
            if protocol == "gemini":
                context(ctx, live, vendor)
            if protocol == "anthropic_messages":
                for offered in (True, False):
                    if not offered:
                        live.serve((vendor, spoken(protocol)))
                    state, result, _, _ = live.one(vendor, claude(text("partial response"), stop="max_tokens"))
                    types = [tool.get("type") for tool in vendor.bodies[0]["tools"]]
                    name = f"a cut answer ends its turn at once, its own search {'offered' if offered else 'not offered'}"
                    ctx.equal(name, (state, result, vendor.requests, "web_search_20250305" in types),
                              ("held", None, 1, offered))
                    ctx.witness(f"{BOUNDS}test_ordinary_truncation_retains_native_declarations_before_settlement"
                                f"[{offered}]", name)
    seen["searches"] = [kind for _, kind, _ in kinds]


def context(ctx, live, vendor):
    """T3750: Gemini's search stays before the call that followed it, and both before that call's result."""
    kind = "GOOGLE_SEARCH_WEB"
    answer = gemini(
        {"toolCall": {"toolType": kind, "id": "search-1", "args": {"queries": ["today's weather"]}},
         "thoughtSignature": "signed-search"},
        {"toolResponse": {"toolType": kind, "id": "search-1", "response": {"search_suggestions": "rain"}},
         "thoughtSignature": "signed-result"},
        {"functionCall": {"name": "yuki", "id": "function-1", "args": {"command": "help"}},
         "thoughtSignature": "signed-function"}, promptTokenCount=20, candidatesTokenCount=5)
    *_, execution = live.one(vendor, answer, DONE["gemini"])
    shown = live.inspected(execution)[0]
    told = "a Gemini answer that searches and calls is told with its search's question and its call"
    ctx.equal(told, (shown["searches"], [tool["call_id"] for tool in shown["tools"]]),
              ([{"id": "search-1", "query": "today's weather", "status": "completed"}], ["function-1"]))
    replay = json.dumps(vendor.bodies[1]["contents"], ensure_ascii=False)
    places = [replay.rfind(part) for part in ("signed-search", "signed-result", "signed-function", "functionResponse")]
    order = "its search, the search's result, the call and the call's result go back in that order"
    ctx.check(order, -1 not in places and places == sorted(places))
    ctx.witness(WIRE + "test_gemini_native_search_preserves_server_tool_context_across_function_receipt", told, order)


def run(ctx):
    seen, live = {}, Live(ctx, "model-provider")
    with live.o.svc.running(environment=live.environment()):
        document(ctx, live, seen)
        health(ctx, live, seen)
        budget(ctx, live, seen)
        refusals(ctx, live, seen)
        sessions(ctx, live, seen)
        searches(ctx, live, seen)
    ctx.write("model-provider.json", seen)
