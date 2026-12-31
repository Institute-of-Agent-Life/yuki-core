"""What a provider is told of whose request it gets, what its refusals mean for a Work, and what the operator reads
and saves of the models. One owner; each scene saves the model file it needs while the owner runs.

The assertions follow upstream's tests/integration/test_provider_quota_exhaustion_e2e.py,
tests/unit/test_provider_protocols.py, tests/unit/test_provider_native_result_boundaries.py and
tests/integration/test_model_fallback_chain_e2e.py. Every model is a local vendor that answers by itself."""

import json
import os
import socket
import sqlite3
import threading
import time
import tomllib
import uuid
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.harness.certificates import trusted
from tests.harness.compact import call
from tests.harness.drawing import base
from tests.harness.model_fallback import (CUT, E2E, HOLD, KEYLESS, NATIVE, Vendor, chat, hop, refused_url, responses, spare,
                                          spoken)
from tests.harness.model_wire import BOUNDS, START, WIRE, Wire, claude, gemini, plain, text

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
CONFIGURED = "tests/unit/test_model_health_configuration.py::"
# What a Work that is not asked again fails with, by the kind of its refusal.
REASONS = {QUOTA: "LLMQuotaExhaustedError", "rejected": "LLMError", "invalid_request": "LLMInvalidRequestError"}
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
        # The model file says it all: [main] itself names neither an address nor a model.
        settings = self.studio.data / "yuki.toml"
        lines = settings.read_text().splitlines()
        self.flat = [line for line in lines if line.startswith(("endpoint=", "model="))]
        settings.write_text("\n".join(
            line.split("=")[0] + '=""' if line in self.flat else line for line in lines).replace(
                "root_slots=60\n", "root_slots=60\nallow_remote=true\n") + "\n")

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

    def point(self, url, **fields):
        """One profile, wherever it is."""
        document = self.admin()[1]["document"]
        document["profiles"], document["fallbacks"] = {"head": spare(url, "head", **fields)}, {}
        self.ctx.equal("a scene's model file is saved over the Admin API", self.save(document), 200)

    def lasted(self, text="ping"):
        """One turn that may take longer than others: its execution, how it ended and after how many seconds."""
        began = time.monotonic()
        event = self.o.human(text)
        while time.monotonic() - began < 25:
            found = self.o.rows("SELECT id,state FROM executions WHERE source=? AND state IN ('completed','held')", event)
            if found:
                return *found[0], time.monotonic() - began
            time.sleep(0.02)
        raise AssertionError("the turn did not end")

    def chain(self):
        """The fallbacks chat is loaded with."""
        routes, = self.o.rows("SELECT value FROM core_meta WHERE key='model-profile-routes'")[0]
        return [spare["profile_binding"]["id"]
                for spare in json.loads(routes)["chat_agent"]["profile_binding"].get("fallbacks", [])]

    def health(self):
        with urlopen(f"http://{self.o.svc.address}/healthz", timeout=5) as answer:
            return json.load(answer)

    def work(self, execution):
        """The Work of a turn as its operator reads it: its state and why."""
        found, = self.o.rows("SELECT work FROM work_runs WHERE execution=?", execution)[0]
        shown = self.o.op("control", "read", "work.get", json.dumps({"id": found}),
                          name="command operator control read work.get succeeds")
        return shown["state"], shown["reason"]

    def resume(self, execution):
        """Its operator has the Work of a turn go on."""
        found, = self.o.rows("SELECT work FROM work_runs WHERE execution=?", execution)[0]
        shown = self.o.op("control", "read", "work.get", json.dumps({"id": found}),
                          name="command operator control read work.get succeeds")
        self.o.op("control", "write", "work.resume", json.dumps(
            {"id": found, "request_id": str(uuid.uuid4()), "expected_revision": shown["revision"]}),
                  name="command operator control write work.resume succeeds")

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
        keys = "health tells a model whose key is there from one whose key is missing, and shows no key"
        ctx.equal(keys, told, {"sidecar": (True, False), "environment": (True, False), "nowhere": (False, False)})
        nobody = "health asks no model"
        ctx.equal(nobody, vendor.requests, 0)
        flat = "the settings beside that model file name an address and a model, both empty"
        ctx.equal(flat, [line.split("=")[0] for line in live.flat], ["endpoint", "model"])
        for source in ("environment", "sidecar"):
            ctx.witness(f"{CONFIGURED}test_flat_values_can_be_empty_when_the_actual_profile_is_configured[{source}]",
                        flat, keys, nobody)
        execution, state = live.turn()
        shown = live.inspected(execution)[0]
        missing = "the first use of a model without its key fails unsent, and names the variable to its operator alone"
        ctx.equal(missing, (state, live.result(execution), vendor.requests, shown["error"]["category"],
                            [row["diagnostic"] for row in shown["physical_attempts"]]),
                  ("held", None, 0, "credential_missing", [KEYLESS["api_key_env"]]))
        ctx.witness(CONFIGURED + "test_missing_profile_key_shows_in_health_and_fails_at_first_use", keys, missing)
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
    if not again:
        time.sleep(0.5)
        names.append(f"a Work refused for good ({case}) has failed with that kind, and is not asked again")
        ctx.equal(names[-1], (status, live.work(execution), vendor.requests),
                  ("failed", ("failed", REASONS[category]), 2))
    if case.startswith("Q3"):
        names.append("a rate limit is not asked again before its Retry-After")
        ctx.check(names[-1], began + 20000 <= due <= began + 32000 and reason == category)
        # Its person need not wait that long: what they say now asks at once.
        live.o.human("现在再试一次")
    if again:
        live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
        before, after = vendor.bodies[1], vendor.bodies[2]
        same = after == before
        if case.startswith("Q3"):
            # With new words it is made again: the refused one as it was, and then they.
            begun = len(before["messages"])
            same = (plain(after["messages"][:begun]) == plain(before["messages"]) and after["tools"] == before["tools"]
                    and "现在再试一次" in json.dumps(after["messages"][begun:], ensure_ascii=False))
        ctx.equal(f"the Work ({case}) sends the refused request again as it was, and goes on", same, True)
    ctx.witness(f"{QUOTAS}test_refusal_category_per_provider[{case}]", *names)
    if case in ("Q1_openai_429_quota_production", "Q3_openai_429_rate_limit"):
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
    """A turn that only searched has nothing to say, and is not asked again (oracle `guard_native_response`).

    T3730 to T3732, T3750 and T3725: what a provider's own search leaves behind."""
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
            ctx.equal(whole, (state, result, asked, rows[0][1]["total"], shown["searches"], shown["tools"],
                              shown["incomplete"]), ("held", None, 1, 13, SEARCHED, [], None))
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


def spent(ctx, live, seen):
    """T3720 and T3327: an answer is one request with the counts it reported, and a search that brought no result has
    not ended well."""
    counts = {"chat_completions": {"usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}},
              "responses": {"usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}},
              "anthropic_messages": {"usage": {"input_tokens": 4, "output_tokens": 2, "cache_read_input_tokens": 0,
                                               "cache_creation_input_tokens": 0}},
              "gemini": {"usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 2, "totalTokenCount": 6}}}
    for index, (protocol, told) in enumerate(counts.items()):
        with Vendor(500) as vendor:
            live.serve((vendor, spoken(protocol)))
            state, result, rows, _ = live.one(vendor, {**DONE[protocol], **told})
            name = f"{KINDS[protocol]}: an answer is kept as its words and as one request with the counts it reported"
            ctx.equal(name, (state, result["text"], vendor.requests,
                             [[usage.get(key) for key in ("input", "output", "total")] for _, usage, _ in rows]),
                      ("completed", "done", 1, [[4, 2, 6]]))
            ctx.witness("tests/unit/test_provider_dispatch_preparation.py::test_success_body_preserves_usage_and_"
                        f"finished_request_hook[{KINDS[protocol]}-body{index}]", name)
    with Vendor(500) as vendor:
        live.serve((vendor, {**spoken("anthropic_messages"), "capabilities": NATIVE, "search_mode": "native"}))
        for node, content, status in (
                ("content0-failed", {"type": "web_search_tool_result_error", "error_code": "unavailable"}, "failed"),
                ("None-in_progress", None, "in_progress")):
            state, result, _, execution = live.one(vendor, claude(
                {"type": "server_tool_use", "id": "search-1", "name": "web_search", "input": {"query": "q"}},
                {"type": "web_search_tool_result", "tool_use_id": "search-1", "content": content}, text("nothing found")))
            name = f"a search whose result is {status} is told as that, and is the source of nothing"
            ctx.equal(name, (state, result["citations"], live.inspected(execution)[0]["searches"]),
                      ("completed", [], [{"id": "search-1", "query": "q", "status": status}]))
            ctx.witness("tests/unit/test_native_search_provenance.py::test_messages_missing_or_failed_results_never_"
                        f"become_completed[{node}]", name)


def withdrawn(ctx, live, seen):
    """T3722: what a request rests on is looked at again before it is sent again."""
    with Vendor(500) as vendor:
        live.serve((vendor, {"max_retries": 1}))
        vendor.play(HOLD, chat("done"))
        event = live.o.human("to be erased")
        answer = vendor.held.get(timeout=12)
        live.o.op("privacy", "erase", "forget-refused-origin", live.o.actor, json.dumps([event]), name="command operator privacy erase succeeds")
        answer.put(({}, 0, 503))
        time.sleep(3)
        state, = live.o.rows("SELECT state FROM executions WHERE source=?", event)[0]
        name = "a refused request whose source was erased meanwhile is not sent again"
        ctx.equal(name, (vendor.requests, state == "completed"), (1, False))
        ctx.witness("tests/unit/test_provider_dispatch_preparation.py::"
                    "test_revocation_during_retry_prevents_the_next_physical_request", name)


def bounds(ctx, live, seen):
    """T3733 and T3734: a Work whose paid or unknown request cannot be asked again fails, and says with what."""
    head = "test_runner_preserves_paid_native_boundary_without_requeue_or_local_execution"
    silent = responses({"type": "reasoning", "id": "reason-original", "summary": [],
                        "encrypted_content": "original-opaque"})
    for protocol, answer, node, ended, searched in (
            ("gemini", native("gemini"), "False-False", ("failed", "LLMNativeToolError"), SEARCHED),
            ("anthropic_messages", native("anthropic_messages", *SAME), "True-False",
             ("failed", "LLMInvalidResponseError"), SEARCHED),
            ("responses", silent, "False-True", ("completed", None), [])):
        with Vendor(500) as vendor:
            live.serve((vendor, {**spoken(protocol), "capabilities": NATIVE, "search_mode": "native", "max_retries": 3}))
            *_, execution = live.one(vendor, BEGIN[protocol], answer, DONE[protocol])
            time.sleep(0.5)
            state, reason = live.work(execution)
            shown = live.inspected(execution)[-1]
            name = (f"{KINDS[protocol]}: a paid answer without a final word ({node}) is not bought again, runs nothing "
                    "and is kept")
            ctx.equal(name, ((state, reason if state == "failed" else None), vendor.requests,
                             len(live.receipts(execution)), shown["searches"], shown["response"] == answer),
                      (ended, 2, 1, searched, True))
            ctx.witness(f"{BOUNDS}{head}[False-{KINDS[protocol]}-{node}]", name)
    paid = {**native("gemini"), "error": {"message": "synthetic server failure"}}
    for searching in (True, False):
        fields = {**spoken("gemini"), "timeout_seconds": 2.0, "max_retries": 3 if searching else 0}
        if searching:
            fields.update(capabilities=NATIVE, search_mode="native")
        with Vendor(500) as vendor:
            live.serve((vendor, fields))
            for failure, step, reason, kept in (
                    ("timeout", HOLD, "LLMTimeoutError", ("unknown", None)),
                    ("authentication", 401, "LLMAuthenticationError", ("rejected", None)),
                    ("unavailable_with_usage", (503, paid), "LLMUnavailableError", ("rejected", 13))):
                if searching and failure != "authentication":
                    reason = "LLMNativeToolError"
                *_, execution = live.one(vendor, BEGIN["gemini"], step, DONE["gemini"])
                time.sleep(0.5)
                rows = [(row[2], (json.loads(row[5] or "null") or {}).get("total"))
                        for row in live.attempts(execution)][1:]
                name = (f"a Work whose request ended with {failure}, search {'offered' if searching else 'not offered'}, "
                        "has failed with that and is not asked again")
                ctx.equal(name, (live.work(execution), vendor.requests, len(live.receipts(execution)), rows),
                          (("failed", reason), 2, 1, [kept]))
                names = [name]
                if failure == "unavailable_with_usage":
                    # Upstream keeps the digest of what the provider said; here it is kept whole.
                    status, said = live.o.rows(
                        "SELECT t.status_code,t.response FROM model_attempts t JOIN model_requests q ON q.id=t.logical "
                        "JOIN activations a ON a.id=q.activation WHERE a.execution=? ORDER BY q.rowid DESC,t.ordinal DESC "
                        "LIMIT 1", execution)[0]
                    names.append(f"the failed answer is kept with its status, search {'offered' if searching else 'not offered'}")
                    ctx.equal(names[1], (status, json.loads(said)), (503, paid))
                ctx.witness(f"{BOUNDS}test_native_transport_unknown_fails_original_activation_without_automatic_"
                            f"replay[{failure}-GeminiProvider-{searching}]", *names)
    seen["bounds"] = [failure for failure in ("timeout", "authentication", "unavailable_with_usage")]


PAID = "tests/integration/test_work_paid_retry_e2e.py::test_"
TRUNCATED = chat(calls=[{"id": "call-cut", "type": "function", "function": {
    "name": "yuki", "arguments": '{"command": "hel'}}], prompt_tokens=1, completion_tokens=16, total_tokens=17)
TRUNCATED["choices"][0]["finish_reason"] = "length"
MALFORMED = {"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": "MALFORMED_FUNCTION_CALL"}],
             "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 3, "totalTokenCount": 4}}
ADDED = "也加一个标题"


def accepted(live, vendor, *steps, protocol="chat_completions", added=False):
    """A Work whose last request takes `steps`: how the Work then stands, why, and that request's attempts. With
    `added`, words its sender wrote meanwhile ride on that request."""
    while not vendor.held.empty():
        vendor.held.get().put(None)
    if added:
        vendor.play(BEGIN[protocol], HOLD, *steps)
    else:
        vendor.play(BEGIN[protocol], *steps)
    event = live.o.human("核对资料")
    if added:
        answer = vendor.held.get(timeout=12)
        execution, = live.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        live.o.human(ADDED)
        live.o.until(lambda: live.o.rows("SELECT count(*) FROM main_inputs WHERE execution=?", execution)[0][0] == 2)
        answer.put((chat(calls=[call("help-1", "yuki", {"command": "help"})]), 0, 200))
    execution, status = live.o.until(lambda: live.o.rows(
        "SELECT x.id,n.status FROM executions x JOIN work_runs r ON r.execution=x.id JOIN work_nodes n ON n.id=r.work "
        "WHERE x.source=? AND n.status IN ('queued','failed','completed')", event))[0]
    last = live.o.rows("SELECT q.id FROM model_requests q JOIN activations a ON a.id=q.activation WHERE a.execution=? "
                       "ORDER BY q.rowid DESC LIMIT 1", execution)[0][0]
    rows = [(state, int(bool(taken)), json.loads(usage or "null") or {}) for state, taken, usage in live.o.rows(
        "SELECT state,not_accepted,usage_json FROM model_attempts WHERE logical=? ORDER BY ordinal", last)]
    return execution, status, live.work(execution)[1], rows


def paid(ctx, live, seen):
    """T1970 to T1977: what a provider may have taken or was paid for is not bought again, not after a restart either;
    what it certainly refused waits out the outage."""
    witnessed, left, cut = [], [], []
    with Vendor(500) as vendor, Vendor(500) as other, Vendor(500) as gone:
        with live.o.svc.running(environment=live.environment()):
            for case, step, fields, reason in (
                    ("cut_reply", CUT, {}, "LLMUnavailableError"),
                    ("read_timeout", HOLD, {"timeout_seconds": 2.0}, "LLMTimeoutError"),
                    ("gateway_504", 504, {}, "LLMUnavailableError")):
                live.serve((vendor, {"max_retries": 1, **fields}))
                execution, status, why, rows = accepted(live, vendor, step, DONE["chat_completions"])
                name = f"a Work whose request may have been taken ({case}) has failed, after one request"
                ctx.equal(name, (status, why, vendor.requests, len(rows), rows[0][1]), ("failed", reason, 2, 1, 0))
                left.append(execution)
                witnessed.append((f"unknown_outcome_is_never_bought_again[{case}]", name))
            for case, more, reason in (("plain", {}, "LLMUnavailableError"), ("native", {
                    "capabilities": NATIVE, "search_mode": "native"}, "LLMNativeToolError")):
                live.serve((vendor, {**spoken("responses"), "max_retries": 2, **more}))
                execution, status, why, rows = accepted(live, vendor, CUT, DONE["responses"], protocol="responses")
                name = f"a Work whose answer was cut ({case}) has failed, and nothing it named ran"
                ctx.equal(name, (status, why, vendor.requests, [row[:2] for row in rows], len(live.receipts(execution))),
                          ("failed", reason, 2, [("unknown", 0)], 1))
                left.append(execution)
                cut.append((case, name))
            for case, status_code, sends in (("http503", 503, 2), ("http429", 429, 1)):
                live.serve((vendor, {"max_retries": 1}))
                execution, status, _, rows = accepted(live, vendor, *[status_code] * sends, DONE["chat_completions"])
                name = f"a Work whose request was certainly not taken ({case}) is queued to ask again"
                ctx.equal(name, (status, [row[:2] for row in rows]), ("queued", [("rejected", 1)] * sends))
                live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
                again = f"it asks once more ({case}), and is answered"
                ctx.equal(again, vendor.requests, 1 + sends + 1)
                ctx.witness(f"{PAID}never_accepted_request_still_waits_out_the_outage[{case}]", name, again)
            live.serve((vendor, {"max_retries": 1}), (other, {"max_retries": 0}))
            for second, step, expected in (("refused", 503, ("queued", None, [1, 1, 1])),
                                           ("cut", CUT, ("failed", "LLMUnavailableError", [1, 1, 0]))):
                other.play(step, DONE["chat_completions"])
                execution, status, why, rows = accepted(live, vendor, 503, 503, DONE["chat_completions"])
                asked = (vendor.requests - 1, other.requests)
                name = f"every hop of a chain counts: a second one that {second} leaves the Work {expected[0]}"
                ctx.equal(name, (asked, status, why if status == "failed" else None, [row[1] for row in rows]),
                          ((2, 1), *expected))
                if status == "queued":
                    live.o.until(lambda: live.o.rows(
                        "SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
                ctx.witness(f"{PAID}fallback_chain_counts_every_hop[{second}]", name)
            live.serve((vendor, {**spoken("gemini"), "max_retries": 1}))
            _, status, why, rows = accepted(live, vendor, MALFORMED, DONE["gemini"], protocol="gemini")
            name = "a paid answer whose call is malformed fails its Work, and is not bought again"
            ctx.equal(name, (status, why, vendor.requests, rows[0][0], rows[0][2].get("total")),
                      ("failed", "LLMMalformedFunctionCallError", 2, "response_held", 4))
            ctx.witness(PAID + "malformed_function_call_is_not_bought_again", name)
            live.serve((vendor, {"max_retries": 1}))
            execution, status, why, rows = accepted(live, vendor, TRUNCATED, DONE["chat_completions"])
            shown = live.inspected(execution)[-1]
            name = "a paid answer cut inside a call fails its Work: no correction is bought, and it is kept that nothing ran"
            ctx.equal(name, (status, why, vendor.requests, len(live.receipts(execution)), shown["tools"],
                             shown["incomplete"]["status"], shown["response"] == TRUNCATED),
                      ("failed", "LLMIncompleteResponseError", 2, 1, [], "incomplete", True))
            ctx.witness(PAID + "truncated_tool_call_buys_no_correction_request", name)
            execution, status, why, rows = accepted(live, vendor, CUT, DONE["chat_completions"], added=True)
            name = "words that rode on a lost request are read, and do not open its Work again"
            ctx.equal(name, (status, why, vendor.requests, ADDED in json.dumps(vendor.bodies[2], ensure_ascii=False),
                             live.o.rows("SELECT consumed FROM main_inputs WHERE execution=?", execution)),
                      ("failed", "LLMUnavailableError", 3, True, [(1,), (1,)]))
            left.append(execution)
            witnessed.append(("unknown_outcome_with_mailbox_input_does_not_reopen", name))
            billed = (503, {"usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}})
            zeros = (503, {"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
            live.serve((vendor, {"max_retries": 2}), (other, {}))
            for case, prior in (("positive", []), ("refused_first", [503]), ("zeros_first", [zeros])):
                other.play(chat())
                execution, status, _, rows = accepted(live, vendor, *prior, billed, DONE["chat_completions"], added=True)
                name = f"the first refusal that was paid for ends the Work ({case}), whatever came before it"
                ctx.equal(name, (status, vendor.requests, other.requests, live.reserved(execution),
                                 [row[1] for row in rows], [row[2].get("total") for row in rows], rows[-1][2].get("output"),
                                 live.o.rows("SELECT consumed FROM main_inputs WHERE execution=?", execution)),
                          ("failed", 3 + len(prior), 0, 3 + len(prior), [1] * len(prior) + [0],
                           {"positive": [], "refused_first": [None], "zeros_first": [0]}[case] + [8], 5, [(1,), (1,)]))
                left.append(execution)
                witnessed.append((f"billed_rejection_stops_work_at_first_positive_attempt[{case}]", name))
            for code, error, reason in ((400, "bad_request", "LLMInvalidRequestError"),
                                        (401, "invalid_key", "LLMAuthenticationError"),
                                        (402, "payment_required", "LLMError"), (404, "not_found", "LLMError"),
                                        (403, "forbidden", "LLMAuthenticationError"),
                                        (429, "insufficient_quota", "LLMQuotaExhaustedError")):
                other.play(chat())
                step = (code, {"error": {"code": error}, "usage": {"prompt_tokens": 3, "completion_tokens": 5}})
                execution, status, why, rows = accepted(live, vendor, step, DONE["chat_completions"], added=True)
                name = f"a refusal that was paid for ({code}) is final for its Work, and the words on it are read"
                ctx.equal(name, (status, why, vendor.requests, other.requests, live.reserved(execution),
                                 ADDED in json.dumps(vendor.bodies[2], ensure_ascii=False),
                                 [(row[1], row[2].get("input", 0) + row[2].get("output", 0)) for row in rows],
                                 live.o.rows("SELECT consumed FROM main_inputs WHERE execution=?", execution)),
                          ("failed", reason, 3, 0, 3, True, [(0, 8)], [(1,), (1,)]))
                left.append(execution)
                witnessed.append((f"reported_usage_with_mailbox_keeps_rejection_terminal[{code}-{error}-{reason}]", name))
            live.serve((vendor, {}))
            for case, usage in (("missing", {}), ("zero", {"usage": {"total_tokens": 0}})):
                step = (400, {"error": {"code": "bad_request"}, **usage})
                execution, status, why, _ = accepted(live, vendor, step, step, DONE["chat_completions"], added=True)
                once = f"words on a refused request nobody worked for ({case}) are read again: it is asked once more, as it was"
                ctx.equal(once, (vendor.requests, vendor.bodies[3] == vendor.bodies[2],
                                 ADDED in json.dumps(vendor.bodies[2], ensure_ascii=False), status, why),
                          (4, True, True, "failed", "LLMInvalidRequestError"))
                live.resume(execution)
                live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
                goes_on = f"that Work ({case}) can be resumed, and goes on from the same request and its words"
                begun = plain(vendor.bodies[2]["messages"])
                ctx.equal(goes_on, (vendor.requests, plain(vendor.bodies[4]["messages"][:len(begun)]) == begun), (5, True))
                ctx.witness(f"{PAID}bad_request_without_usage_keeps_its_paired_path[{case}]", once, goes_on)
            counted = [live.attempts(execution) for execution in left]
            live.serve((gone, {}))
            gone.play(BEGIN["chat_completions"], HOLD, DONE["chat_completions"])
            event = live.o.human("核对资料")
            unread = gone.held.get(timeout=12)
            stopped_at, = live.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        unread.put(None)
        vendor.play(DONE["chat_completions"])
        other.play(DONE["chat_completions"])
        with live.o.svc.running(environment=live.environment()):
            time.sleep(1)
            still = "after a restart none of those Works is asked again, and each is failed as it was"
            ctx.equal(still, (vendor.requests, other.requests, [live.attempts(execution) for execution in left],
                              {live.work(execution)[0] for execution in left}), (0, 0, counted, {"failed"}))
            live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", stopped_at))
            ctx.equal("a request that a stop of this process cut is asked again after the restart, as it was, and its Work ends",
                      (gone.requests, gone.bodies[2] == gone.bodies[1], live.o.rows(
                          "SELECT t.state,t.diagnostic FROM model_attempts t JOIN model_requests q ON q.id=t.logical JOIN "
                          "activations a ON a.id=q.activation WHERE a.execution=? ORDER BY q.ordinal", stopped_at)[1]),
                      (3, True, ("unknown", "cut")))
    for node, name in witnessed:
        ctx.witness(PAID + node, name, still)
    for case, name in cut:
        ctx.witness("tests/integration/test_model_transport_failure_e2e.py::"
                    f"test_work_cut_reply_follows_transport_unknown_receipts[{case}]", name, still)
    seen["paid"] = [node for node, _ in witnessed]


class Silent:
    """A place that takes every connection and then says nothing; as a proxy it opens each tunnel first, and refuses
    those it has a status in `refusing` for. With a port in `onward` a tunnel leads there."""

    def __init__(self, proxy=False):
        self.proxy, self.count, self.open = proxy, 0, []
        self.refusing, self.connects, self.onward = [], [], None
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            self.open.append(peer)
            if self.proxy:
                peer.settimeout(5)
                try:
                    head = b""
                    while not head.endswith(b"\r\n\r\n"):
                        head += peer.recv(1) or b"\r\n\r\n"
                    if head.startswith(b"CONNECT model.test:443 ") and self.refusing:
                        status = self.refusing.pop(0)
                        self.connects.append(status)
                        peer.sendall(b"HTTP/1.1 %d Refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % status)
                        peer.close()
                    elif head.startswith(b"CONNECT model.test:443 "):
                        peer.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                        self.count += 1
                        if self.onward:
                            self.connects.append("tunnel")
                            far = socket.create_connection(("127.0.0.1", self.onward))
                            self.open.append(far)
                            peer.settimeout(None)
                            for ends in ((peer, far), (far, peer)):
                                threading.Thread(target=self.carry, args=ends, daemon=True).start()
                except OSError:
                    pass
            else:
                self.count += 1

    @staticmethod
    def carry(source, target):
        try:
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def close(self):
        self.listener.close()
        for peer in self.open:
            peer.close()


@contextmanager
def behind_tls(context, answer):
    """A provider that is reached over TLS alone: its port, and the requests it got."""
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            asked.append(self.path)
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server.server_port, asked
        finally:
            server.shutdown()


def transport(ctx, live, seen):
    """T1220 to T1223, T1225, T1226 and T1228: connecting has a time of its own, and what follows it has not."""
    file = "tests/integration/test_model_transport_failure_e2e.py::test_"
    authority, tls = trusted(live.studio.data.parent, "model.test")
    with closing(Silent()) as silent, closing(Silent(proxy=True)) as proxy, \
            behind_tls(tls, DONE["responses"]) as (port, reached):
        environment = {**live.environment(), "HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}", "NO_PROXY": "127.0.0.1",
                       "SSL_CERT_FILE": str(authority)}
        with live.o.svc.running(environment=environment):
            def hung(place, url, sends, **fields):
                live.point(url, timeout_seconds=fields.pop("timeout_seconds", 30.0), **fields)
                before = place.count
                execution, state, took = live.lasted()
                rows = live.o.rows(
                    "SELECT t.state,t.refusal,t.diagnostic FROM model_attempts t JOIN model_requests q ON q.id=t.logical "
                    "JOIN activations a ON a.id=q.activation WHERE a.execution=?", execution)
                return (state, place.count - before, rows), ("held", sends, [
                    ("rejected", "connect_failed", "connect_timeout")] * sends), took

            address = f"https://127.0.0.1:{silent.port}/v1"
            for protocol in DONE:
                got, expected, took = hung(silent, address, 3, max_retries=2, connect_timeout_seconds=0.2,
                                           **spoken(protocol))
                name = f"{protocol}: a connection that hangs ends at the connect timeout, and is tried again"
                ctx.equal(name, (got, took < 10), (expected, True))
                ctx.witness(f"{file}connect_hang_fails_within_connect_timeout_and_retries[{protocol}]", name)
            got, expected, took = hung(proxy, "https://model.test/v1", 3, max_retries=2, connect_timeout_seconds=0.2,
                                       **spoken("responses"))
            name = "a TLS handshake that hangs in a proxy's tunnel ends at the connect timeout"
            ctx.equal(name, (got, took < 10), (expected, True))
            ctx.witness(file + "proxy_tunnel_tls_hang_is_a_connect_timeout", name)
            proxy.refusing, opened = [502, 403, 502], proxy.count
            live.point("https://model.test/v1", max_retries=2, **spoken("responses"))
            execution, state, _ = live.lasted()
            name = "a proxy that refuses the tunnel is asked twice more, and the turn then ends as one never sent"
            ctx.equal(name, (state, live.result(execution), proxy.connects, proxy.count - opened, live.o.rows(
                "SELECT t.state,t.refusal,t.diagnostic FROM model_attempts t JOIN model_requests q ON q.id=t.logical "
                "JOIN activations a ON a.id=q.activation WHERE a.execution=?", execution)),
                ("held", None, [502, 403, 502], 0, [("rejected", "connect_failed", None)] * 3))
            ctx.witness(file + "responses_retries_a_refused_proxy_connect[exhausted]", name)
            proxy.refusing, proxy.connects, proxy.onward = [502, 403], [], port
            live.point("https://model.test/v1", max_retries=2, **spoken("responses"))
            execution, state, _ = live.lasted()
            name = "a tunnel that opens at the third try leads to a model whose authority the environment names"
            ctx.equal(name, (state, live.result(execution)["text"], proxy.connects, reached),
                      ("completed", "done", [502, 403, "tunnel"], ["/v1/responses"]))
            ctx.witness(file + "responses_retries_a_refused_proxy_connect[recovers]", name)
            proxy.onward = None
            got, expected, took = hung(silent, address, 1, max_retries=0, timeout_seconds=600.0, **spoken("responses"))
            name = "without a connect timeout of its own a profile of 600 seconds connects within the 10 of the default"
            ctx.equal(name, (got, 9.5 < took < 15), (expected, True))
            ctx.witness(file + "unset_connect_timeout_uses_default_not_the_600_second_timeout", name)
            for protocol in DONE:
                def slow(path, body, answer=DONE[protocol]):
                    time.sleep(1)
                    return answer

                with Vendor(reply=slow) as vendor:
                    live.serve((vendor, {**spoken(protocol), "timeout_seconds": 30.0, "connect_timeout_seconds": 0.2}))
                    _, state, took = live.lasted()
                    name = f"{protocol}: an answer that takes longer than connecting may is waited for"
                    ctx.equal(name, (state, vendor.requests, took >= 1), ("completed", 1, True))
                    ctx.witness(f"{file}slow_read_is_not_cut_by_connect_timeout[{protocol}]", name)
                with Vendor(CUT) as vendor:
                    live.serve((vendor, {**spoken(protocol), "max_retries": 2}))
                    execution, state = live.turn()
                    name = f"{protocol}: an answer that is cut may have been taken, and is not asked for again"
                    ctx.equal(name, (state, vendor.requests, [(row[2], bool(row[4])) for row in live.attempts(execution)]),
                              ("held", 1, [("unknown", False)]))
                    ctx.witness(f"{file}cut_reply_is_an_unknown_outcome_without_resend[{protocol}]", name)
            with Vendor(chat()) as vendor:
                def revision(model=None, **fields):
                    live.serve((vendor, fields), model=model)
                    execution, _ = live.turn()
                    return live.o.rows("SELECT profile_contract FROM activations WHERE execution=?", execution)[0][0]

                same = {revision(), revision(connect_timeout_seconds=10.0), revision(connect_timeout_seconds=3.0)}
                used = live.loaded().get("connect_timeout_seconds")
                name = "how long connecting may take is no part of what a turn is pinned to, and the model is"
                ctx.equal(name, (len(same), used, revision(model="other") in same), (1, 3.0, False))
                ctx.witness(file + "profile_revision_ignores_connect_timeout", name)
            live.point(refused_url())
            first = live.admin()[1]["document"]
            unset = "connect_timeout_seconds" in first["profiles"]["head"]
            first["profiles"]["head"]["connect_timeout_seconds"] = 7.5
            applied = (live.save(first), live.loaded().get("connect_timeout_seconds"))
            shown = live.admin()[1]
            again = (live.save(shown["document"]), live.loaded().get("connect_timeout_seconds"))
            name = "a connect timeout saved over the Admin API is shown, and stays when what was read is saved back"
            ctx.equal(name, (unset, applied, shown["document"]["profiles"]["head"].get("connect_timeout_seconds"),
                             "connect_timeout_seconds" in shown["profile_schema"]["properties"], again,
                             "connect_timeout_seconds = 7.5" in (live.studio.data / "model_profiles.toml").read_text()),
                      (False, (200, 7.5), 7.5, True, (200, 7.5), True))
            ctx.witness(file + "admin_snapshot_round_trips_connect_timeout", name)
    seen["transport"] = {"tunnels": proxy.count, "connections": silent.count}


def signed(name, arguments):
    """A Gemini call with the private state that only the profile which made it may be sent."""
    return gemini({"functionCall": {"name": name, "args": arguments}, "thoughtSignature": "head-owned"})


def renewed(ctx, live, seen):
    """T0484: a Work whose own private state held it to a refusing profile begins a new chain; its child fails."""
    goal, marker, asked, over = "只由主任务开始的分项", "只给分项的材料", [], []

    def head(_, body):
        said = json.dumps(body["contents"], ensure_ascii=False)
        if over:
            return 401
        if marker in said and '"start_subtask"' not in said:
            asked.append("child")
            return 401 if "functionResponse" in said else signed("yuki", {"command": "help"})
        asked.append("root")
        return (signed("manage_task", START), signed("start_subtask", {"goal": goal, "context": marker}),
                HOLD)[min(asked.count("root"), 3) - 1]

    with Vendor(reply=head) as refusing, Vendor(DONE["gemini"]) as fallback:
        live.serve((refusing, spoken("gemini")), (fallback, spoken("gemini")))
        event = live.o.human("分项核对资料")
        answer = refusing.held.get(timeout=12)
        execution, = live.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        root, = live.o.rows("SELECT work FROM work_runs WHERE execution=?", execution)[0]
        child, run = live.o.until(lambda: live.o.rows(
            "SELECT n.id,r.execution FROM work_nodes n JOIN work_runs r ON r.work=n.id "
            "WHERE n.parent=? AND n.status='failed'", root))[0]
        below = "a child whose profile refuses what it holds has failed, and no other profile is asked for it"
        ctx.equal(below, (live.work(run), asked.count("child"), fallback.requests, live.o.rows(
            "SELECT count(*) FROM work_runs WHERE work=?", child)), (("failed", "LLMAuthenticationError"), 2, 0, [(1,)]))
        live.o.human(ADDED)
        live.o.until(lambda: live.o.rows("SELECT count(*) FROM main_inputs WHERE execution=?", execution)[0][0] == 2)
        over.append(True)
        answer.put((signed("yuki", {"command": "help"}), 0, 200))
        again, reason = live.o.until(lambda: live.o.rows(
            "SELECT r.execution,t.diagnostic FROM work_runs r JOIN main_turns t ON t.execution=r.execution "
            "JOIN work_nodes n ON n.id=r.work WHERE r.work=? AND r.execution<>? AND n.status='queued'", root, execution))[0]
        queued = "the Work above it is queued with the same refusal, for a run that begins a new chain"
        ctx.equal(queued, (reason, fallback.requests), ("authentication", 0))
        live.o.until(lambda: live.o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", root))
        hops = [[(row["profile_id"], row["outcome"]) for row in one["route_hops"]] for one in live.inspected(again)]
        ctx.equal("that run asks the refusing profile first and then its fallback, which answers",
                  hops[0], [("head", "failed_not_accepted"), ("fallback", "success")])
        ctx.equal("what its sender added, which only the refused request had carried, is in what the fallback answers",
                  [ADDED in json.dumps(body, ensure_ascii=False) for body in (refusing.bodies[-2], fallback.bodies[0])],
                  [True, True])
        ctx.check("what the refusing profile made itself is not sent to the other",
                  "head-owned" not in json.dumps(fallback.bodies))
    ctx.witness("tests/integration/test_chatgpt_plan_e2e.py::test_child_work_is_not_requeued_by_the_same_refusal",
                below, queued)
    seen["renewed"] = hops


def stopped(ctx, live, seen):
    """What ends a Work other than its model request: an error of the program, and a profile that cannot be used."""
    protocol = "chat_completions"

    def failed(execution):
        live.o.until(lambda: live.o.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", execution))
        return live.work(execution)

    with Vendor(500) as vendor:
        live.serve((vendor, {"max_retries": 0}))
        vendor.play(BEGIN[protocol], HOLD, DONE[protocol])
        event = live.o.human("核对资料")
        answer = vendor.held.get(timeout=12)
        execution, = live.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        soul = live.studio.data / "SOUL.md"
        kept = soul.read_bytes()
        soul.unlink()
        try:
            answer.put((chat(calls=[call("help-1", "yuki", {"command": "help"})]), 0, 200))
            ended = failed(execution)
        finally:
            soul.write_bytes(kept)
        ctx.equal("a Work whose run an error of the program stopped has failed, and asks nothing more",
                  (ended, vendor.requests), (("failed", "runner_failed"), 2))
        vendor.play(BEGIN[protocol], HOLD, HOLD, DONE[protocol])
        event = live.o.human("核对资料")
        answer = vendor.held.get(timeout=12)
        execution, = live.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        added = live.o.human(ADDED)
        live.o.until(lambda: live.o.rows("SELECT count(*) FROM main_inputs WHERE execution=?", execution)[0][0] == 2)
        answer.put((chat(calls=[call("help-1", "yuki", {"command": "help"})]), 0, 200))
        answer = vendor.held.get(timeout=12)
        live.o.op("privacy", "erase", "forget-an-added-word", live.o.actor, json.dumps([added]),
                  name="command operator privacy erase succeeds")
        answer.put((chat(calls=[call("help-2", "yuki", {"command": "help"})]), 0, 200))
        work, = live.o.rows("SELECT work FROM work_runs WHERE execution=?", execution)[0]
        queued = live.o.until(lambda: live.o.rows(
            "SELECT t.diagnostic FROM work_runs r JOIN main_turns t ON t.execution=r.execution JOIN work_nodes n ON n.id=r.work "
            "WHERE r.work=? AND r.execution<>? AND n.status='queued'", work, execution))
        ctx.equal("a Work that had read a message erased since is queued, as with any changed source",
                  (queued, vendor.requests), ([("work_journal_source_changed",)], 3))
        live.o.until(lambda: live.o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", work))
        said = [json.dumps(body, ensure_ascii=False) for body in vendor.bodies[2:]]
        ctx.equal("it goes on in a new run without the erased words, with the request it began with",
                  ([ADDED in body for body in said], "核对资料" in said[1], live.o.rows(
                      "SELECT goal FROM work_nodes WHERE id=?", work)), ([True, False], True, [("核对资料",)]))
        vendor.play(BEGIN[protocol], 503, DONE[protocol])
        event = live.o.human("核对资料")
        execution, = live.o.until(lambda: live.o.rows(
            "SELECT x.id FROM executions x JOIN work_runs r ON r.execution=x.id JOIN work_nodes n ON n.id=r.work "
            "WHERE x.source=? AND n.status='queued'", event))[0]
        with closing(sqlite3.connect(live.studio.data / "core.sqlite", timeout=10)) as db:
            key, = db.execute("SELECT 'model-profile-contract:'||value FROM core_meta WHERE key=?",
                              ("model-profile-execution:" + execution,)).fetchone()
            pinned, = db.execute("SELECT value FROM core_meta WHERE key=?", (key,)).fetchone()
            db.execute("UPDATE core_meta SET value='{}' WHERE key=?", (key,))
            db.commit()
            ended = failed(execution)
            db.execute("UPDATE core_meta SET value=? WHERE key=?", (pinned, key))
            db.commit()
        ctx.equal("a Work whose own profile cannot be read any more has failed for want of one, and asks no other",
                  (ended, vendor.requests), (("failed", "LLMConfigurationError"), 2))
    seen["stopped"] = ["runner_failed", "LLMConfigurationError"]


def markup(ctx, live, seen):
    """The first half of T3745: a call that DeepSeek writes as text stays text."""
    written = ('<｜｜DSML｜｜tool_calls><｜｜DSML｜｜invoke name="inspect"><｜｜DSML｜｜parameter name="query" string="true">evidence'
               "</｜｜DSML｜｜parameter></｜｜DSML｜｜invoke></｜｜DSML｜｜tool_calls>")
    with Vendor(500) as vendor:
        live.serve((vendor, {"provider": "deepseek"}))
        state, result, _, execution = live.one(vendor, chat(written))
        shown = live.inspected(execution)[0]
        ctx.equal("a call that DeepSeek writes as text is the text of the answer, and nothing runs",
                  (state, written in result.values(), shown["tools"], live.receipts(execution), vendor.requests),
                  ("completed", True, [], [], 1))
    seen["markup"] = written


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


def configured(ctx, live):
    """What every scene below starts from. Where this is wrong they all fail, and this says why."""
    main = tomllib.loads((live.studio.data / "yuki.toml").read_text())["main"]
    ctx.equal("the settings all scenes share name no model in [main], and allow the addresses the scenes use",
              {name: main.get(name) for name in ("endpoint", "model", "allow_remote")},
              {"endpoint": "", "model": "", "allow_remote": True})
    profiles = tomllib.loads((live.studio.data / "model_profiles.toml").read_text())["profiles"]
    ctx.equal("the model file all scenes share holds one profile", list(profiles), ["head"])


def loaded(ctx, live):
    """That the owner took that configuration, and that its operator may save another."""
    status, found = live.admin()
    ctx.equal("the owner of all scenes started with that model file, and its operator may read it",
              (status, list(found["document"]["profiles"]) if status == 200 else found), (200, ["head"]))


def run(ctx):
    seen, live = {}, Live(ctx, "model-provider")
    configured(ctx, live)
    with live.o.svc.running(environment=live.environment()):
        loaded(ctx, live)
        document(ctx, live, seen)
        health(ctx, live, seen)
        budget(ctx, live, seen)
        refusals(ctx, live, seen)
        sessions(ctx, live, seen)
        searches(ctx, live, seen)
        spent(ctx, live, seen)
        bounds(ctx, live, seen)
        renewed(ctx, live, seen)
        stopped(ctx, live, seen)
        markup(ctx, live, seen)
        withdrawn(ctx, live, seen)
    paid(ctx, live, seen)
    transport(ctx, live, seen)
    ctx.write("model-provider.json", seen)
