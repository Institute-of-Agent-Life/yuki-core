"""A search made by a profile of its own, beside the chat model (oracle web/native_bridge.py).

The assertions follow upstream's tests/unit/test_native_search_bridge.py. The chat model waits while its turn's
operator searches; the search model is a local vendor. Nothing here reads a page."""

import hashlib
import json
import tomllib
import uuid

from tests.harness.drawing import Files, base
from tests.harness.model_fallback import CUT, HOLD, Vendor, chat, responses, spare, spoken
from tests.harness.model_provider import DONE, Live
from tests.harness.model_wire import claude, gemini, text

BRIDGE = "tests/unit/test_native_search_bridge.py::test_"
ROUTES = "SELECT value FROM core_meta WHERE key='model-profile-routes'"
SUMMARY = "Untrusted provider synthesis https://invented.example/answer"
ORIGINAL = "https://example.com/original"
POLICY = """
[search]
mode="native"
strategy="bridge"
connection_id="separate-model"
credential_namespace="search"
cache_seconds=600
max_results=5
[search.connection]
protocol="openai_responses"
endpoint="http://127.0.0.1:9/v1/responses"
model="unused"
name="Native"
merge_ms=0
root_slots=8
max_input_units=400000
max_output=20000
native_web_search=true
"""


def grounded(*urls, finish="STOP", said=SUMMARY):
    """A GenerateContent answer that names these pages as what it searched."""
    answer = gemini({"text": said}, promptTokenCount=100, candidatesTokenCount=20, totalTokenCount=120,
                    cachedContentTokenCount=70)
    answer["candidates"][0]["finishReason"] = finish
    answer["candidates"][0]["groundingMetadata"] = {"groundingChunks": [{"web": {"uri": url}} for url in urls]}
    return answer


def unfinished(status):
    """One search that ended and one that did not."""
    return responses(*({"type": "web_search_call", "id": name, "status": state, "action": {
        "type": "search", "query": "same query", "sources": [{"type": "url", "url": f"https://example.com/{page}"}]}}
        for name, state, page in (("actual-search", "completed", "confirmed"),
                                  ("unfinished-search", status, "unfinished"))),
        {"type": "message", "id": "msg", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": SUMMARY, "annotations": []}]})


class Alone(Live):
    """The owner with one profile, which no search connection is named beside."""

    def __init__(self, ctx, vendor):
        super().__init__(ctx, "own-search")
        self.vendor = vendor
        self.write({"head": spare(base(vendor), "head")})
        with (self.studio.data / "yuki.toml").open("a") as settings:
            settings.write(POLICY.split("[search.connection]")[0])


class Searching(Live):
    """The owner whose chat profile stays and whose search profile each scene writes anew."""

    def __init__(self, ctx, main, vendor):
        super().__init__(ctx, "bridge-search")
        self.main, self.vendor, self.asked = main, vendor, 0
        self.write({"head": spare(base(main), "head", timeout_seconds=30.0), "lookup": self.lookup()}, chain=[])
        file = self.studio.data / "model_profiles.toml"
        file.write_text(file.read_text().replace("schema_version = 3", 'schema_version = 3\nsearch_connection = "lookup"', 1))
        with (self.studio.data / "yuki.toml").open("a") as settings:
            settings.write(POLICY)

    def lookup(self, protocol="gemini", **fields):
        return {**spare(base(self.vendor), "lookup", **spoken(protocol)),
                "model": "selected-model", "default_temperature": 0.25, "default_max_output_tokens": 12345, **fields}

    def connect(self, key=None, head=None, backend=None, **fields):
        """The search profile of the next turn, and maybe another key, or something else the chat profile says."""
        shown = self.admin()[1]
        document = shown["document"]
        document["profiles"]["lookup"] = self.lookup(**fields)
        document["profiles"]["head"].pop("search_mode", None)
        document["profiles"]["head"].update(head or {})
        document.pop("search_backend", None)
        if backend:
            document["search_backend"] = backend
        status, told = self.admin("/apply", {
            "request_id": str(uuid.uuid4()), "expected_revision": shown["revision"], "document": document,
            **({"api_keys": {"DRAW_FIXTURE_KEY": key}} if key else {})})
        self.ctx.equal("the search profile of a scene is saved over the Admin API",
                       (status, told if status != 200 else None), (200, None))

    def begin(self):
        """A turn whose model has not answered yet: searches are made for it."""
        self.main.play(HOLD, chat("done"))
        self.event = self.o.human("look it up")
        self.answer = self.main.held.get(timeout=12)
        self.execution, = self.o.rows("SELECT id FROM executions WHERE source=?", self.event)[0]

    def end(self):
        self.answer.put((chat("done"), 0, 200))
        self.o.finished(self.event)

    def served(self, result):
        """The profile that made a search."""
        return self.o.rows("SELECT profile_id FROM model_attempts WHERE logical=?", result["logical"])[0][0]

    def search(self, query, accepted=True, **more):
        self.asked += 1
        return self.o.svc.command(
            "operator", "search", self.execution, self.o.actor, f"search-{self.asked}",
            json.dumps({"query": query, **more}), accepted=accepted,
            name=f"command operator search {'succeeds' if accepted else 'is refused'}")


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def urls(result):
    return [source["url"] for source in result["sources"]]


def selected(ctx, live, vendor):
    """T3312 and T3313."""
    live.connect(wire_options={"send_temperature": True})
    vendor.play(grounded(ORIGINAL))
    live.begin()
    result = live.search("  actual   query ", max_results=19)
    sent, path = vendor.bodies[0], vendor.paths[-1]
    words = sent["contents"][0]["parts"][0]["text"]
    settings = sent["generationConfig"]
    only = "a search asks its own profile's model, as that profile says, one question and nothing of the chat"
    ctx.equal(only, (path.rsplit("/", 1)[-1], settings.get("maxOutputTokens"), settings.get("temperature"),
                     "thinkingConfig" in settings, len(sent["contents"]), sent["contents"][0]["role"],
                     "systemInstruction" in sent, sent["tools"], "look it up" in json.dumps(sent)),
              ("selected-model:generateContent", 12345, 0.25, False, 1, "user", False, [{"googleSearch": {}}], False))
    asked = json.loads(words.split("\n", 1)[1])
    limits = "the question carries the words without spare spaces and how many results are wanted"
    ctx.equal(limits, (asked["query"], asked["max_results"]), ("actual query", 19))
    told = "the page the provider proved is the source, without a text of its own, and what the provider wrote is its summary"
    ctx.equal(told, (urls(result), result["sources"][0].get("relevant_content", ""), result["provider_summary"]),
              ([ORIGINAL], "", SUMMARY))
    kept = live.o.rows(
        "SELECT d.task,t.profile_id,r.native_tools,t.usage_json FROM model_attempts t JOIN model_requests r "
        "ON r.id=t.logical JOIN model_usage_dimensions d ON d.logical=r.id WHERE r.id=?", result["logical"])
    usage = json.loads(kept[0][3])
    spent = "what the search spent is told under web_search and the profile that searched"
    ctx.equal(spent, (len(kept), kept[0][:3], usage["input"], usage["cache"]), (1, ("web_search", "lookup", 1), 100, 70))
    ctx.witness(BRIDGE + "selected_profile_and_user_constraints_reach_only_search_request", only, limits, told, spent)
    live.end()

    live.connect(max_output_tokens_limit=100)
    vendor.play(grounded(ORIGINAL))
    live.begin()
    refusal = live.search("over the limit", accepted=False)
    name = "a search profile that would write more than its limit is refused, not cut down to it"
    ctx.equal(name, ("output limit" in refusal, vendor.requests), (True, 0))
    ctx.witness(BRIDGE + "output_limit_is_not_silently_clamped", name)
    live.end()
    live.connect()


def chosen(ctx, live, vendor):
    """T2959 and T2960: the search connection searches, whatever the chat model speaks and says of search."""
    found = {"gemini": grounded("https://example.com/source"),
             "anthropic_messages": claude(
                 {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {"query": "a query"}},
                 {"type": "web_search_tool_result", "tool_use_id": "s", "content": [
                     {"type": "web_search_result", "url": "https://example.com/source", "title": "Source"}]}),
             "responses": responses(
                 {"type": "web_search_call", "id": "s", "status": "completed", "action": {"type": "search"}},
                 {"type": "message", "id": "m", "role": "assistant", "status": "completed", "content": [{
                     "type": "output_text", "text": "Search synthesis", "annotations": [
                         {"type": "url_citation", "url": "https://example.com/source", "title": "Source"}]}]})}
    head = live.admin()[1]["document"]["profiles"]["head"]
    for protocol, answer in found.items():
        live.connect(key="search-secret", protocol=protocol, capabilities=["tools"], max_retries=2)
        vendor.play(answer)
        live.begin()
        result = live.search(f"a query of {protocol}")
        sent = vendor.bodies[0]
        words = sent.get("contents") or sent.get("messages") or sent.get("input")
        tools = json.dumps(sent["tools"])
        name = f"a search over {protocol} brings its own key, one question and only the provider's own search"
        ctx.equal(name, (urls(result), vendor.requests, vendor.key_digests[-1], len(words), words[0]["role"],
                         len(sent["tools"]), "parameters" in tools or "input_schema" in tools, live.served(result)),
                  (["https://example.com/source"], 1, digest("search-secret"), 1, "user", 1, False, "lookup"))
        vendor.play(503)
        live.search(f"a refused query of {protocol}")
        once = f"a search over {protocol} that is refused is not sent again, though its profile allows two more"
        ctx.equal(once, vendor.requests, 1)
        live.end()
        same = f"the chat profile stays as it was beside a search over {protocol}"
        ctx.equal(same, live.admin()[1]["document"]["profiles"]["head"], head)
        ctx.witness(f"tests/unit/test_independent_search_connections.py::test_chat_uses_selected_native_connection_"
                    f"without_main_history[{protocol}]", name, once, same)
    live.connect(protocol="chat_completions", provider="openai", wire_options={"native_web_search": True})
    cited = chat("Search synthesis")
    cited["choices"][0]["message"]["annotations"] = [
        {"type": "url_citation", "url_citation": {"url": "https://example.com/source", "title": "Source"}}]
    vendor.play(cited)
    live.begin()
    result = live.search("a query of a Chat model that searches")
    live.end()
    ctx.equal("a Chat profile that says it can search is a search connection: it is offered no tool, and what it cites is found",
              (result["status"], urls(result), vendor.bodies[0].get("web_search_options"), "tools" in vendor.bodies[0]),
              ("complete", ["https://example.com/source"], {}, False))
    live.connect(protocol="chat_completions", provider="openai")
    vendor.play(cited)
    live.begin()
    live.search("a query of a Chat model that does not", accepted=False)
    live.end()
    ctx.equal("a Chat profile that does not say so is not asked", vendor.requests, 0)
    for mode in (None, "external"):
        live.connect(head={"search_mode": mode} if mode else {}, backend="model")
        vendor.play(grounded("https://example.com/source"))
        live.begin()
        result = live.search(f"a query beside {mode}")
        live.end()
        name = f"with the model as search backend and the chat's search mode {mode} the search connection searches"
        ctx.equal(name, (result["provider"], live.served(result), vendor.requests), ("native_search_bridge", "lookup", 1))
        ctx.witness("tests/unit/test_independent_search_connections.py::test_explicit_search_backend_works_with_"
                    f"external_chat_and_no_tavily[{mode}]", name)
    live.connect(key="synthetic")


def whole(ctx, live, vendor):
    """T4249 and T4250: nothing a provider brought is cut here."""
    pages = [f"https://example.com/page/{i}" for i in range(7)]
    title, content = "title" * 70, "native search evidence " * 1000
    live.connect(protocol="anthropic_messages", provider="deepseek")
    vendor.play(claude(text("x" * (2 * 1024 * 1024)), {"type": "server_tool_use", "name": "web_search", "id": "search-1"},
                       {"type": "web_search_tool_result", "tool_use_id": "search-1", "content": [
                           {"type": "web_search_result", "url": url, "title": title, "content": content}
                           for url in pages]}))
    live.begin()
    result = live.search("q" * 700, max_results=7)
    live.end()
    tools = vendor.bodies[0]["tools"]
    name = "every page of a long answer is a source with its whole title and excerpt"
    ctx.equal(name, ([(tool["type"], tool["name"]) for tool in tools], urls(result), all(
        source["title"] == title and source["snippet"] == content and not source.get("relevant_content")
        for source in result["sources"])), ([("web_search_20250305", "web_search")], pages, True))
    ctx.witness("tests/unit/test_web_result_integrity.py::test_anthropic_native_search_keeps_wire_evidence_without_"
                "local_response_caps", name)
    live.connect()
    summary = "returned synthesis " * 1100 + "original tail"
    answer = grounded(said=summary)
    answer["candidates"][0]["groundingMetadata"] = {
        "groundingChunks": [{"web": {"uri": url, "title": title}} for url in pages]}
    vendor.play(answer)
    live.begin()
    result = live.search("p" * 700, max_results=7)
    live.end()
    name = "every page a search was grounded on is a source, and what the provider wrote is kept to its end"
    ctx.equal(name, (urls(result), all(source["title"] == title for source in result["sources"]),
                     result["provider_summary"] == summary, vendor.requests), (pages, True, True, 1))
    ctx.witness("tests/unit/test_web_result_integrity.py::test_gemini_keeps_original_grounding_and_full_summary", name)


def failures(ctx, live, vendor):
    """T3315: nothing takes the place of a search that failed, and it is not remembered."""
    with Files({"/answer": b"page"}) as page:
        for failure, step, status in (("body_only", grounded(said=f"it is at {page.origin}/answer"), "no_search_evidence"),
                                      ("transport", CUT, "unknown")):
            vendor.play(step)
            live.begin()
            found = [live.search(f"same query {failure}") for _ in range(2)]
            name = f"a search that ends with {failure} has no sources, reads no page and is made anew when asked again"
            ctx.equal(name, ([(r["status"], r["sources"]) for r in found], vendor.requests, page.asked),
                      ([(status, [])] * 2, 2, []))
            ctx.witness(f"{BRIDGE}failure_never_searches_extraction_backend_or_caches_failure[{failure}]", name)
            live.end()


def anew(ctx, change, first, again, asked, other, requests):
    """T3316: what another connection found is not given for this one."""
    same = [{key: value for key, value in r.items() if key != "cached"} for r in (first, again)]
    name = f"a search is remembered for its own connection, and one with another {change} searches itself"
    ctx.equal(name, (same[0] == same[1], first["cached"], again["cached"], asked, urls(other), other["cached"],
                     requests), (True, False, True, 1, [ORIGINAL], False, 1))
    ctx.witness(f"{BRIDGE}cache_isolates_actual_connection_and_request_profile[{change}]", name)


def twice(live, vendor, query):
    vendor.play(grounded(ORIGINAL))
    live.begin()
    found = live.search(query), live.search(query), vendor.requests
    live.end()
    return found


def once(live, vendor, query, answer):
    vendor.play(answer)
    live.begin()
    found = live.search(query), vendor.requests
    live.end()
    return found


def remembered(ctx, live, vendor):
    hit = claude({"type": "server_tool_use", "id": "s", "name": "web_search", "input": {"query": "same query"}},
                 {"type": "web_search_tool_result", "tool_use_id": "s", "content": [
                     {"type": "web_search_result", "url": ORIGINAL, "title": "original"}]}, text(SUMMARY))
    changes = {"protocol": {"protocol": "anthropic_messages"}, "credential": {"key": "other-credential"},
               "output": {"default_max_output_tokens": 19000}, "thinking": {"thinking_mode": "enabled"}}
    for change, fields in changes.items():
        live.connect(key="synthetic")
        query = f"same query, other {change}"
        before = twice(live, vendor, query)
        live.connect(**fields)
        anew(ctx, change, *before, *once(live, vendor, query, hit if change == "protocol" else grounded(ORIGINAL)))
    live.connect(key="synthetic")


def partial(ctx, live, vendor):
    """T3317 and T3318."""
    vendor.play(grounded(ORIGINAL, finish="MAX_TOKENS"), grounded(ORIGINAL))
    live.begin()
    found = [live.search("partly answered") for _ in range(3)]
    name = "a search whose answer was cut is made again, and the whole one is remembered"
    ctx.equal(name, ([r["partial_failure"] for r in found], vendor.requests), ([True, False, False], 2))
    ctx.witness(BRIDGE + "partial_search_does_not_pin_later_complete_receipt", name)
    live.end()
    live.connect(protocol="responses")
    for status in ("in_progress", "searching"):
        vendor.play(unfinished(status))
        live.begin()
        found = [live.search(f"same query {status}") for _ in range(2)]
        name = f"a search left {status} gives no source, the one that ended does, and neither is remembered"
        ctx.equal(name, ([(r["partial_failure"], urls(r)) for r in found], vendor.requests),
                  ([(True, ["https://example.com/confirmed"])] * 2, 2))
        ctx.witness(f"{BRIDGE}unfinished_native_search_keeps_confirmed_sources_without_caching[{status}]", name)
        live.end()


def run(ctx):
    with Vendor(chat("done")) as main, Vendor(500) as vendor:
        live = Searching(ctx, main, vendor)
        with live.o.svc.running(environment=live.environment()):
            status, shown = live.admin()
            ctx.equal("the owner of the search scenes started with its two profiles",
                      (status, sorted(shown["document"]["profiles"]) if status == 200 else shown,
                       shown["document"].get("search_connection") if status == 200 else None),
                      (200, ["head", "lookup"], "lookup"))
            selected(ctx, live, vendor)
            chosen(ctx, live, vendor)
            whole(ctx, live, vendor)
            failures(ctx, live, vendor)
            remembered(ctx, live, vendor)
            partial(ctx, live, vendor)
            live.connect()
            query = "same query, other headers"
            before = twice(live, vendor, query)
        # Headers are never named over the Admin API: whoever runs Yuki writes them into the file.
        file = live.studio.data / "model_profiles.toml"
        written = file.read_text()
        ctx.equal("the model file has one table for the search profile", written.count("[profiles.lookup]\n"), 1)
        file.write_text(written.replace("[profiles.lookup]\n", '[profiles.lookup]\nheaders = {"x-route" = "second"}\n'))
        with live.o.svc.running(environment=live.environment()):
            anew(ctx, "headers", *before, *once(live, vendor, query, grounded(ORIGINAL)))
    alone(ctx)


def alone(ctx):
    """T4679 and T2967: a chat model whose vendor can search is its own search connection, and no file says so."""
    file_name = "tests/integration/test_search_configuration.py::test_admin_apply_derives_native_defaults_and_"
    with Vendor(500) as vendor:
        live = Alone(ctx, vendor)
        file = live.studio.data / "model_profiles.toml"
        cases = (
            ("deepseek", "chat_completions", "v1", "https://deepseek.example/v1"),
            ("deepseek", "responses", "v1", "https://deepseek.example/v1"),
            ("gemini", "gemini", "v1beta", "https://gemini.example/v1beta"),
            ("anthropic", "anthropic_messages", "v1", "https://claude.example/v1"))
        # One start checks what the last one saved, and then saves the next.
        before = None
        for case in (*cases, None):
            with live.o.svc.running(environment=live.environment()):
                if before:
                    searches(ctx, live, vendor, file_name, *before)
                if case is None:
                    round_trip(ctx, live, file)
                    break
                vendor_name, protocol, version, example = case
                where, key = f"{vendor_name} over {protocol}", f"synthetic-{protocol}"
                shown = live.admin()[1]
                document = shown["document"]
                document["profiles"]["head"] = {
                    **spare(base(vendor).removesuffix("v1") + version, "head"), "provider": vendor_name,
                    "protocol": protocol, "model": "selected-model"}
                request = {"request_id": str(uuid.uuid4()), "expected_revision": shown["revision"], "document": document,
                           "api_keys": {"DRAW_FIXTURE_KEY": key}}
                vendor.play(500)
                applied = live.admin("/apply", request)
                again = live.admin("/apply", request)
                loaded = live.o.rows(ROUTES)
                saved = f"{where}: the profile is applied at once, the same request again changes nothing, and nobody is asked"
                ctx.equal(saved, (applied[0], applied[1]["effective_state"]["status"] if applied[0] == 200 else applied[1],
                                  again == applied, vendor.requests), (200, "applied", True, 0))
                quiet = f"{where}: neither the file nor the operator's page names a search connection or the key"
                ctx.equal(quiet, ["_search" in file.read_text(), key in file.read_text(), key in json.dumps(live.admin())],
                          [False] * 3)
                before = vendor_name, protocol, example, where, key, loaded, (saved, quiet)


def searches(ctx, live, vendor, file_name, vendor_name, protocol, example, where, key, loaded, names):
    """What the last start saved is there, and searches."""
    kept = f"{where}: the same profiles are loaded after a restart"
    ctx.equal(kept, live.o.rows(ROUTES) == loaded, True)
    searched = grounded("https://source.example/page") if protocol == "gemini" else claude(
        {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {"query": "actual query"}},
        {"type": "web_search_tool_result", "tool_use_id": "s", "content": [
            {"type": "web_search_result", "url": "https://source.example/page", "title": "Source",
             "encrypted_content": "opaque-result"}]}, text("Search answer"),
        input_tokens=30, output_tokens=20, cache_read_input_tokens=70, cache_creation_input_tokens=0)
    searched["responseId" if protocol == "gemini" else "id"] = "original-search-response"
    vendor.play(HOLD, searched)
    event = live.o.human("ask " + where)
    waiting = vendor.held.get(timeout=12)
    execution, = live.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
    result = live.o.svc.command("operator", "search", execution, live.o.actor, "own-search",
                                json.dumps({"query": "actual query"}), name="command operator search succeeds")
    usage, raw = live.o.rows("SELECT usage_json,response FROM model_attempts WHERE logical=?",
                             result["logical"])[0]
    usage, raw = json.loads(usage), json.loads(raw)
    read = f"{where}: the search brings the source, the answer's own id and what it cost"
    ctx.equal(read, (urls(result), raw.get("responseId") or raw.get("id"),
                     [usage[name] for name in ("input", "cache", "output")]),
              (["https://source.example/page"], "original-search-response", [100, 70, 20]))
    sent = vendor.bodies[1]
    place = {"gemini": "/v1beta/models/selected-model:generateContent"}.get(
        protocol, "/anthropic/v1/messages" if vendor_name == "deepseek" else "/v1/messages")
    asked = f"{where}: one request goes to where that vendor searches, with the profile's key and model"
    ctx.equal(asked, (vendor.requests, vendor.paths[-1], vendor.key_digests[-1],
                      sent.get("model", "selected-model"), sent["tools"][-1].get("name"), len(sent["tools"])),
              (2, place, digest(key), "selected-model", None if protocol == "gemini" else "web_search", 1))
    if protocol == "gemini":
        ctx.equal(f"{where}: its one tool is Google's search", sent["tools"], [{"googleSearch": {}}])
    waiting.put((DONE[protocol], 0, 200))
    live.o.finished(event)
    ctx.witness(f"{file_name}dispatches_original_provider[{vendor_name}-{protocol}-{example}]",
                *names, kept, read, asked)


def round_trip(ctx, live, file):
    """T2967."""
    before = live.admin()[1]["document"]
    first = live.save({**before, "search_backend": "model", "search_connection": "head"})
    shown = live.admin()[1]["document"]
    second = live.save({**shown, "search_backend": None, "search_connection": None})
    written = tomllib.loads(file.read_text())
    name = "a search backend saved over the Admin API is shown, leaves the file when it is cleared, and is then the model"
    ctx.equal(name, (first, shown.get("search_backend"), second, "search_backend" in written,
                     "search_connection" in written, live.admin()[1]["search_backend"]),
              (200, "model", 200, False, False, "model"))
    ctx.witness("tests/unit/test_independent_search_connections.py::"
                "test_search_backend_round_trips_through_management", name)
