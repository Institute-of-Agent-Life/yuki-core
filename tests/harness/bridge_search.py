"""A search made by a profile of its own, beside the chat model (oracle web/native_bridge.py).

The assertions follow upstream's tests/unit/test_native_search_bridge.py. The chat model waits while its turn's
operator searches; the search model is a local vendor. Nothing here reads a page."""

import json
import uuid

from tests.harness.drawing import Files, base
from tests.harness.model_fallback import CUT, HOLD, Vendor, chat, responses, spare, spoken
from tests.harness.model_provider import Live
from tests.harness.model_wire import claude, gemini, text

BRIDGE = "tests/unit/test_native_search_bridge.py::test_"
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
        return {**spare(base(self.vendor), "lookup", capabilities=["native_web_search"], **spoken(protocol)),
                "model": "selected-model", "default_temperature": 0.25, "default_max_output_tokens": 12345, **fields}

    def connect(self, key=None, **fields):
        """The search profile of the next turn, and maybe another key."""
        shown = self.admin()[1]
        document = shown["document"]
        document["profiles"]["lookup"] = self.lookup(**fields)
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

    def search(self, query, accepted=True, **more):
        self.asked += 1
        return self.o.svc.command(
            "operator", "search", self.execution, self.o.actor, f"search-{self.asked}",
            json.dumps({"query": query, **more}), accepted=accepted,
            name=f"command operator search {'succeeds' if accepted else 'is refused'}")


def urls(result):
    return [source["url"] for source in result["sources"]]


def selected(ctx, live, vendor):
    """T3312 and T3313."""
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
