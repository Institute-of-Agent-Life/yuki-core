"""T4634 to T4636: what the two memory routes ask of their models. A plugin's requests go through each route, as those
of the memory plugin do.

The assertions follow upstream's tests/integration/test_memory_model_routes_e2e.py. CORE-050 runs this, since it has
the installed plugin SDK. One local vendor serves every profile and answers by the model it is asked for."""

import hashlib
import json
import uuid

from tests.harness.compact import call
from tests.harness.model_fallback import chat, hop
from tests.harness.model_switch import Scene, connection, shown
from tests.peers.chat.recorder import Recorder

E2E = "tests/integration/test_memory_model_routes_e2e.py::"
REFLECT, DREAM = TASKS = ("memory_self_reflection", "memory_dream")
NO_KEY = "UNCONFIGURED_MEMORY_KEY"
EMPTY = {"type": "object", "properties": {}, "additionalProperties": False}


def answered(body):
    if body.get("tools"):
        return chat(calls=[{"id": "memory-1", "type": "function", "function": {"name": "emit_result", "arguments": "{}"}}])
    return chat("{}")


def mode(body):
    if body.get("tools"):
        return "function_tool" if body["tools"][0]["function"]["name"] == "emit_result" else "other tools"
    return body.get("response_format", {"type": "text_json"})["type"]


class Memory(Scene):
    """A scene whose plugin has one route for each memory task."""

    def install(self, sdk, aux, meanwhile):
        """`aux` holds what CORE-050 installs a plugin and talks to it with. `meanwhile` runs in the first start."""
        self.aux, self.folder, self.asked = aux, self.ctx.working / "memory-routes-peer", 0
        with self.running():
            self.owner()
            entry = self.o.op("entry", "private", self.o.user["assignment"], self.o.bot["assignment"])["entry"]
            meanwhile()
        settings = self.studio.data / "yuki.toml"
        before = settings.read_text()
        aux.install(self.ctx, self.o, self.folder, sdk, Recorder(), entry)
        added = settings.read_text()[len(before):]
        head, route = added.split("\n[plugins.aux_routes.jev]\n")
        route = route.replace("root_slots=2\n", "root_slots=60\n")
        settings.write_text(before + head + "".join(
            f"\n[plugins.aux_routes.{task}]\n" + route.replace(
                "[plugins.aux_routes.jev.profile]", f'[plugins.aux_routes.{task}.profile]\nprofile_task="{task}"')
            for task in TASKS))
        self.peer = aux.Peer(self.o, self.folder)

    def ready(self):
        """The plugin of this start is there, and has the event its requests are about."""
        self.o.until(lambda: self.o.rows("SELECT 1 FROM host_installations WHERE online"))
        self.source = self.aux.event(self.o, f"memory-routes-{uuid.uuid4()}")
        self.o.until((self.folder / f"event-{self.source}.json").exists)

    def ask(self, task, ok=True):
        """One structured request of a task, whose only valid answer is an empty object."""
        self.asked += 1
        return self.peer.call("llm.complete", {
            "origin": {"event": self.source}, "call_id": f"memory-{self.asked}", "route": task, "purpose": "review",
            "text": "Return an empty result.",
            "task": {"mode": "function_tool", "schema": EMPTY, "validation_retries": 0}}, ok)

    def apply(self, change, accepted=True):
        view = self.o.op("profiles", "read")
        document = view["document"]
        change(document)
        return self.o.svc.command("operator", "profiles", "apply", json.dumps(
            {"request_id": str(uuid.uuid4()), "expected_revision": view["revision"], "document": document}),
            accepted=accepted, name=f"command operator profiles apply {'succeeds' if accepted else 'is refused'}")

    def write(self, profiles, routes, fallbacks=None):
        self.profiles = profiles
        self.studio.profiles(profiles, extra=["[fallbacks]", *(
            f"{task} = {json.dumps(chain)}" for task, chain in fallbacks.items())] if fallbacks else ())
        text = self.file.read_text()
        for task, name in routes.items():
            text = text.replace(f'{task} = "{next(iter(profiles))}"', f'{task} = "{name}"', 1)
        self.file.write_text(text)


def unset(ctx, s):
    """T4635, in the service that `install` restarted: a key nobody set keeps nothing from starting."""
    s.models["spare-model"] = answered
    found = []

    def searching(body):
        told = [m["content"] for m in body["messages"] if m["role"] == "tool"]
        found.extend(told)
        return chat("OK") if told else chat(calls=[call("search-1", "web_search", {"query": "no HTTP"})])

    s.models["main-model"] = searching
    s.say("search for it")
    del s.models["main-model"]
    others = [body["model"] for body in s.vendor.bodies if body["model"] != "main-model"]
    result = json.loads(found[-1])
    search = "a search whose connection has no key is not made, and says so"
    ctx.equal(search, (result["error"], "未发出请求" in result["message"], others), ("search_unavailable", True, []))
    before = s.vendor.requests
    refused = s.ask(DREAM)
    dream = "a memory task without its key and without a fallback asks nobody"
    rows = s.o.rows("SELECT profile_id,state,refusal FROM model_attempts WHERE logical=?", refused["logical"])
    ctx.equal(dream, (refused["state"], rows, s.vendor.requests - before),
              ("rejected", [("memory", "rejected", "credential_missing")], 0))
    keys = len(s.vendor.key_digests)
    reflected = s.ask(REFLECT)
    walked = s.o.op("model", "inspect", reflected["logical"], name="command operator model inspect <request> succeeds")
    spare = "one with a fallback is answered by it at once, and both are recorded"
    ctx.equal(spare, (reflected["state"], [body["model"] for body in s.vendor.bodies[before:]],
                      s.vendor.key_digests[keys:], walked["route_hops"]),
              ("response", ["spare-model"], [hashlib.sha256(b"").hexdigest()],
               [hop(0, "memory", "failed_not_accepted", 0, "credential_missing"), hop(1, "spare", "success", 1)]))
    return search, dream, spare


def shared(ctx, s):
    """T4634: a fallback is asked in the way of the profile it stands in for."""
    s.models["memory-model"] = s.models["spare-model"] = answered
    for asked, required in (("function_tool", ["tools"]), ("json_schema", ["structured_output"]), ("text_json", [])):
        own = "function_tool" if asked == "text_json" else "text_json"

        def routed(document, **fields):
            for name, says in (("memory", asked), ("spare", own)):
                document["profiles"][name] = connection(s.url, name, structured_output_mode=says, capabilities=required)
            document["profiles"]["memory"].update(fields)
            document["routes"].update(dict.fromkeys(TASKS, "memory"))
            document["fallbacks"] = {task: ["spare"] for task in TASKS}

        for name in ("memory", "spare") if required else ():
            def lacking(document, name=name):
                routed(document)
                document["profiles"][name]["capabilities"] = []
            s.apply(lacking, accepted=False)
        before = s.vendor.requests
        states = []
        for fields in ({}, {"api_key_env": NO_KEY, "protocol": "responses"}):
            s.apply(lambda document, fields=fields: routed(document, **fields))
            states += [s.ask(task)["state"] for task in TASKS]
        name = f"both memory tasks ask in the way {asked} of their first profile, and so is its fallback asked"
        ctx.equal(name, (states, [(body["model"], mode(body)) for body in s.vendor.bodies[before:]]),
                  (["response"] * 4, [("memory-model", asked)] * 2 + [("spare-model", asked)] * 2))
        ctx.witness(f"{E2E}test_main_and_fallback_share_one_structured_request[{asked}-required"
                    f"{('function_tool', 'json_schema', 'text_json').index(asked)}]", name,
                    *(["command operator profiles apply is refused"] if required else []))


def repaired(ctx, s):
    """T4636: a route that an older file has and that cannot work is told, kept, and never asked."""
    old, original = s.saved(), s.file.read_bytes()
    (answer,) = s.say("检查现有的记忆设置", "model inventory")
    inventory = shown(answer)
    saved = inventory["saved"]["model.notebook"]
    told = "a memory route whose profile lacks what it needs is told, and the file stays"
    ctx.equal(told, (inventory["missing_capabilities"], saved["structured_output_mode"], saved["capabilities"],
                     [inventory["routes"][task] for task in TASKS],
                     [inventory["running"]["routes"][task] for task in TASKS], s.file.read_bytes() == original),
              (dict.fromkeys(TASKS, ["tools"]), "function_tool", [], ["notebook"] * 2, [["notebook"]] * 2, True))
    ctx.equal("the Admin's view of the model file tells them as well", s.o.op("profiles", "read")["missing_capabilities"],
              dict.fromkeys(TASKS, ["tools"]))
    before = s.vendor.requests
    refused = ["error" in s.ask(task, ok=False) for task in TASKS]
    never = "its requests are refused before they are sent"
    ctx.equal(never, (refused, s.vendor.requests - before), ([True, True], 0))
    s.admin("model edit main timeout_seconds 12")
    edited, now = s.file.read_bytes(), s.saved()
    kept = []
    for task in TASKS:
        s.admin(f"model route {task} archive")
        kept.append(s.file.read_bytes() == edited)
    beside = "another setting may be changed beside it, but no other profile that lacks it is taken"
    ctx.equal(beside, (now["profiles"]["main"]["timeout_seconds"],
                       now["profiles"]["notebook"] == old["profiles"]["notebook"], kept), (12, True, [True, True]))
    s.admin("model edit notebook structured_output_mode text_json")
    fixed = s.saved()
    s.models["notebook-model"] = answered
    states = [s.ask(task)["state"] for task in TASKS]
    asked = [(body["model"], mode(body)) for body in s.vendor.bodies[before:]]
    (answer,) = s.say("再次检查记忆设置", "model inventory")
    works = "a way of answering that needs nothing repairs both, and only that is changed"
    ctx.equal(works, (fixed["profiles"]["notebook"], fixed["routes"], states, asked, shown(answer)["missing_capabilities"]),
              ({**old["profiles"]["notebook"], "structured_output_mode": "text_json"}, old["routes"],
               ["response"] * 2, [("notebook-model", "text_json")] * 2, {}))
    ctx.witness(E2E + "test_legacy_memory_routes_remain_repairable_without_silent_changes", told, never, beside, works)


def run(ctx, sdk, aux):
    with Memory(ctx, "memory-routes", names=("main", "memory", "spare")) as s:
        s.url = s.profiles["main"]["base_url"]
        with (s.studio.data / "yuki.toml").open("a") as settings:
            settings.write('\n[search]\nmode="native"\nstrategy="bridge"\ncredential_namespace="search"\n'
                           'cache_seconds=600\nmax_results=5\n')
        keyless = {**s.profiles["memory"], "api_key_env": NO_KEY}
        s.write({"main": {**s.profiles["main"], "search_connection": "lookup"},
                 "memory": {**keyless, "search_mode": "bridge"}, "spare": s.profiles["spare"],
                 "lookup": {**keyless, "protocol": "responses", "model": "search-model"}},
                dict.fromkeys(TASKS, "memory"), {REFLECT: ["spare"]})
        starts = "a service whose memory and search models have no key starts, and its other models can be edited"

        def edited():
            s.admin("model edit spare timeout_seconds 12")
            ctx.equal(starts, s.saved()["profiles"]["spare"]["timeout_seconds"], 12)

        s.install(sdk, aux, edited)
        s.calm()
        with s.running():
            s.ready()
            names = unset(ctx, s)
            ctx.witness(E2E + "test_missing_key_cold_start_and_search_no_dispatch", starts, *names)
            s.calm()
            shared(ctx, s)
        lacks = {"structured_output_mode": "function_tool", "capabilities": []}
        s.write({"main": connection(s.url, "main"), "notebook": connection(s.url, "notebook", **lacks),
                 "archive": connection(s.url, "archive", **lacks)}, dict.fromkeys(TASKS, "notebook"))
        s.calm()
        with s.running():
            s.ready()
            repaired(ctx, s)
    return {"tasks": list(TASKS)}
