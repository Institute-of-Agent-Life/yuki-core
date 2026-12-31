"""The main model's explicit fallback chain on the real owner: which failures move on, what is sent again, and
what a chain never does. The assertions follow upstream's tests/integration/test_model_fallback_chain_e2e.py.

Every model is a local vendor that answers by itself; nothing here reaches a real provider."""

import json
import queue
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing

from tests.harness.drawing import Studio, base, profile
from tests.peers.chat.recorder import Recorder

E2E = "tests/integration/test_model_fallback_chain_e2e.py::"
NATIVE = ["tools", "native_web_search", "reasoning"]
HOLD, CUT = "hold", "cut"


def chat(text="ok", calls=None, **usage):
    """One Chat Completions answer."""
    message = {"role": "assistant", "content": None if calls else text}
    if calls:
        message["tool_calls"] = calls
    return {"id": "chat-1", "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                                         "message": message}],
            "usage": usage or {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


def responses(*output):
    return {"id": "resp_1", "status": "completed", "output": list(output),
            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}}


DONE = responses({"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                  "content": [{"type": "output_text", "text": "done", "annotations": []}]})


def emitted(value, number):
    return chat(calls=[{"id": f"emit-{number}", "type": "function",
                        "function": {"name": "emit_result", "arguments": json.dumps({"value": value})}}])


class Vendor(Recorder):
    """A model endpoint that answers without the case. Each request takes one step of the script, the last one
    repeats: a status, a body, (status, body), CUT for a body that ends in the middle, HOLD for no answer until
    the case releases it. `reply`, given instead, makes a step from the request."""

    def __init__(self, *script, reply=None):
        super().__init__()
        self.script, self.reply = list(script), reply
        self.bodies, self.held, self.failed = [], queue.Queue(), []
        self.pump = threading.Thread(target=self.serve, daemon=True)

    def __enter__(self):
        super().__enter__()
        self.pump.start()
        return self

    def __exit__(self, *exc):
        self.wires.put(None)
        self.pump.join(timeout=5)
        while not self.held.empty():
            self.held.get().put(None)
        super().__exit__(*exc)

    @property
    def requests(self):
        return len(self.bodies)

    def step(self, path, body):
        if self.reply:
            return self.reply(path, body)
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]

    def serve(self):
        while (wire := self.wires.get()) is not None:
            path, raw, answer = wire
            body = json.loads(raw)
            self.bodies.append(body)
            try:
                step = self.step(path, body)
            except Exception as error:  # the case reads it; the request still gets an answer
                self.failed.append(repr(error))
                step = 500
            if step == HOLD:
                self.held.put(answer)
            elif step == CUT:
                whole = json.dumps(chat()).encode()
                answer.put((whole[:len(whole) // 2], len(whole) - len(whole) // 2))
            else:
                status, body = step if isinstance(step, tuple) else (200, step) if isinstance(step, dict) else (
                    step, {"error": {"code": "synthetic"}})
                answer.put((body, 0, status))


def refused_url():
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


def spare(url, name="fallback", **fields):
    return profile(url, model=f"model-{name}", capabilities=fields.pop("capabilities", ["tools"]),
                   **{"timeout_seconds": 10.0, "default_max_output_tokens": 64, **fields})


def spoken(protocol):
    """The fields of a profile of one protocol."""
    provider = {"anthropic_messages": "anthropic", "gemini": "gemini"}.get(protocol, "openai")
    return {"protocol": protocol, "provider": provider}


class Chain:
    """One owner whose model file is written anew for each scene. The first profile is the head."""

    def __init__(self, ctx, name):
        self.ctx = ctx
        self.placeholder = Recorder()
        self.studio = Studio(ctx, name, self.placeholder, {"head": spare(refused_url(), "head")})
        self.o = self.studio.o

    def write(self, profiles, chain=None, task="chat_agent"):
        chain = list(profiles)[1:] if chain is None else chain
        self.studio.profiles(profiles, extra=["[fallbacks]", f"{task} = {json.dumps(chain)}"] if chain else ())

    def running(self, profiles, chain=None, task="chat_agent"):
        self.write(profiles, chain, task)
        return self.o.svc.running()

    def turn(self, text="ping"):
        """One message, followed to the end of its turn: its execution and how that ended."""
        event = self.o.human(text)
        return self.o.until(lambda: self.o.rows(
            "SELECT id,state FROM executions WHERE source=? AND state IN ('completed','held')", event))[0]

    def attempts(self, execution):
        """Every physical request of a turn, in order."""
        return self.o.rows(
            "SELECT t.profile_id,t.hop,t.state,t.refusal,t.not_accepted,t.usage_json FROM model_attempts t "
            "JOIN model_requests q ON q.id=t.logical JOIN activations a ON a.id=q.activation "
            "WHERE a.execution=? ORDER BY q.rowid,t.ordinal", execution)

    def result(self, execution):
        found = self.o.rows("SELECT result FROM main_turns WHERE execution=?", execution)[0][0]
        return json.loads(found) if found else None

    def fact(self):
        return self.o.op("profiles", "fallbacks")


def switches(ctx, chain, seen):
    """T1182: a head that certainly never accepted the request is left once, after its own one resend."""
    cases = {"refused": (None, "connect_failed", 2), "http429": (429, "rate_limited", 1),
             "http503": (503, "unavailable", 2), "http401": (401, "authentication", 1)}
    for case, (status, refusal, sends) in cases.items():
        with Vendor(status) as head, Vendor(chat()) as fallback:
            url = base(head) if status else refused_url()
            with chain.running({"head": spare(url, "head", max_retries=1), "fallback": spare(base(fallback))}):
                execution, state = chain.turn()
                rows = chain.attempts(execution)
                answered = chain.result(execution)
            seen[f"switch-{case}"] = [row[:5] for row in rows]
            moved = f"a head that did not accept the request ({case}) is left for the fallback, asked once"
            ctx.equal(moved, (state, "ok" in answered.values(), [b["model"] for b in fallback.bodies],
                              head.requests if status else sends),
                      ("completed", True, ["model-fallback"], sends))
            kept = f"each request of that turn ({case}) is recorded under the profile it was sent to"
            ctx.equal(kept, [row[:5] for row in rows],
                      [("head", 0, "rejected", refusal, 1)] * sends + [("fallback", 1, "response", None, 0)])
            ctx.witness(f"{E2E}test_not_accepted_head_failure_switches_once[{case}]", moved, kept)


# case: (what the head does, the state and refusal its one attempt keeps)
UNKNOWN = {"cut_reply": (CUT, "unknown", None), "read_timeout": (HOLD, "unknown", None),
           "http400": (400, "rejected", "invalid_request"), "http404": (404, "rejected", "rejected"),
           "http504": (504, "rejected", "gateway_timeout")}


def stays(ctx, chain, seen):
    """T1183: a request whose outcome is unknown, or that is itself wrong, never reaches the fallback."""
    for case, (step, state, refusal) in UNKNOWN.items():
        with Vendor(step) as head, Vendor(chat()) as fallback:
            with chain.running({"head": spare(base(head), "head", timeout_seconds=0.5 if step == HOLD else 10.0),
                                "fallback": spare(base(fallback))}):
                execution, ended = chain.turn()
                rows = chain.attempts(execution)
            seen[f"stay-{case}"] = [row[:5] for row in rows]
            name = f"a head whose request may have been taken or was wrong ({case}) is the last one asked"
            ctx.equal(name, (ended, head.requests, fallback.requests, [row[:5] for row in rows]),
                      ("held", 1, 0, [("head", 0, state, refusal, 0)]))
            ctx.witness(f"{E2E}test_unknown_or_request_shaped_failure_never_switches[{case}]", name)


def resends(ctx, chain, seen):
    """T1184: with two retries, only a request the transport certainly refused is sent again, in any protocol."""
    cases = {"read_timeout": (HOLD, 1, "unknown", None), "cut_reply": (CUT, 1, "unknown", None),
             "http504": (504, 1, "rejected", "gateway_timeout"), "http503": (503, 3, "rejected", "unavailable"),
             "refused": (None, 3, "rejected", "connect_failed")}
    for protocol in ("chat_completions", "responses", "anthropic_messages", "gemini"):
        for case, (step, sends, state, refusal) in cases.items():
            with Vendor(step) as head:
                fields = {**spoken(protocol), "max_retries": 2, "timeout_seconds": 0.5 if step == HOLD else 10.0}
                with chain.running({"head": spare(base(head) if step else refused_url(), "head", **fields)}):
                    execution, ended = chain.turn()
                    rows = chain.attempts(execution)
                seen[f"resend-{protocol}-{case}"] = [row[:4] for row in rows]
                name = f"{protocol}: a request that met {case} is sent {sends} time(s) in all"
                ctx.equal(name, (ended, head.requests if step else sends, [row[:4] for row in rows]),
                          ("held", sends, [("head", 0, state, refusal)] * sends))
                same = f"{protocol}: every send after {case} carries the same request"
                ctx.check(same, all(body == head.bodies[0] for body in head.bodies))
                ctx.witness(f"{E2E}test_transport_retry_resends_only_unaccepted_requests[{case}-{protocol}]",
                            name, same)


def order(ctx, chain, seen):
    """T1186 and T1188: every new turn begins at the head, and hops that cannot carry a request are passed over."""
    with Vendor(503, chat()) as head, Vendor(chat()) as fallback:
        with chain.running({"head": spare(base(head), "head"), "fallback": spare(base(fallback))}):
            turns = [chain.turn(text) for text in ("first", "second")]
            asked = [[row[0] for row in chain.attempts(execution)] for execution, _ in turns]
        name = "the next turn starts at the head again, which answers once it is back"
        ctx.equal(name, ([state for _, state in turns], asked, head.requests, fallback.requests),
                  (["completed"] * 2, [["head", "fallback"], ["head"]], 2, 1))
        ctx.witness(E2E + "test_next_chain_starts_at_the_recovered_head", name)
    with Vendor(DONE) as capable, Vendor(DONE) as never:
        native = {"protocol": "responses", "capabilities": NATIVE, "search_mode": "native"}
        with chain.running({"head": spare(refused_url(), "head", **native),
                            "plain": spare(base(never), "plain", protocol="responses"),
                            "small": spare(base(never), "small", max_input_tokens=1, **native),
                            "capable": spare(base(capable), "capable", **native)}):
            execution, state = chain.turn("search the news " * 20)
            rows = [row[:4] for row in chain.attempts(execution)]
            answered = chain.result(execution)
        seen["prechecks"] = rows
        passed = "a fallback without native search and one too small are passed over unsent"
        ctx.equal(passed, (never.requests, rows),
                  (0, [("head", 0, "rejected", "connect_failed"), ("capable", 3, "response", None)]))
        used = "the capable fallback gets the search request and answers it"
        ctx.equal(used, (state, "done" in answered.values(), capable.requests,
                         any(tool.get("type") == "web_search" for tool in capable.bodies[0]["tools"])),
                  ("completed", True, 1, True))
        ctx.witness(E2E + "test_hop_prechecks_skip_incapable_fallbacks", passed, used)


def budget(ctx, chain, seen):
    """T1189: a fallback is one more request of the same budget, and is not sent beyond it."""
    settings = chain.studio.data / "yuki.toml"
    before = settings.read_text()
    settings.write_text(before.replace("root_slots=60\n", "root_slots=1\n"))
    with Vendor(503) as head, Vendor(DONE) as fallback:
        with chain.running({"head": spare(base(head), "head"),
                            "fallback": spare(base(fallback), protocol="responses")}):
            execution, state = chain.turn("one request only")
            spent = chain.o.rows("SELECT b.max_requests,b.reserved_requests FROM root_budgets b "
                                 "JOIN budget_members m ON m.root=b.root WHERE m.execution=?", execution)
        seen["budget"] = spent
        name = "a turn that may ask one model request does not ask its fallback, and ends as failed"
        ctx.equal(name, (state, head.requests, fallback.requests, spent), ("held", 1, 0, [(1, 1)]))
        ctx.witness(E2E + "test_fallback_hop_cannot_exceed_the_work_budget", name)
    settings.write_text(before)


def interrupted(ctx, chain, seen):
    """T1190 and T1192: a cancelled turn walks no further, and one already begun keeps its own chain."""
    with Vendor(HOLD) as head, Vendor(chat()) as fallback:
        with chain.running({"head": spare(base(head), "head"), "fallback": spare(base(fallback))}):
            event = chain.o.human("cancel me")
            answer = head.held.get(timeout=12)
            execution = chain.o.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
            chain.o.svc.command("operator", "model", "cancel", execution,
                                name="command operator model cancel <waiting turn> succeeds")
            # What would move any other turn on to its fallback.
            answer.put(({"error": {"code": "synthetic"}}, 0, 503))
            chain.o.until(lambda: all(row[2] != "dispatched" for row in chain.attempts(execution)))
            time.sleep(1)
            asked = [row[0] for row in chain.attempts(execution)]
        name = "a turn cancelled while its head is asked never reaches the fallback"
        ctx.equal(name, (head.requests, fallback.requests, asked), (1, 0, ["head"]))
        ctx.witness(E2E + "test_cancel_while_the_head_waits_stops_the_chain", name)
    with Vendor(HOLD, 503) as head, Vendor(chat()) as old, Vendor(chat()) as new:
        with chain.running({"head": spare(base(head), "head"), "fallback": spare(base(old))}):
            event = chain.o.human("pinned")
            answer = head.held.get(timeout=12)
            view = chain.o.op("profiles", "read")
            view["document"]["profiles"]["fallback"].update(base_url=base(new), model="model-new")
            chain.o.svc.command("operator", "profiles", "apply", json.dumps(
                {"request_id": str(uuid.uuid4()), "expected_revision": view["revision"],
                 "document": view["document"]}), name="command operator profiles apply <new fallback> succeeds")
            answer.put(({"error": {"code": "synthetic"}}, 0, 503))
            chain.o.finished(event)
            during = (old.requests, new.requests)
            _, state = chain.turn("after the change")
        seen["pinned"] = {"during": during, "after": (old.requests, new.requests)}
        name = "a turn already begun keeps the fallback it began with, and the next one uses the new"
        ctx.equal(name, (during, state, old.requests, new.requests), ((1, 0), "completed", 1, 1))
        ctx.witness(E2E + "test_pinned_activation_keeps_its_chain", name)


def invalid(ctx, chain, seen):
    """T1195: a chain that could never work is refused with the file, before anything runs."""
    def named(**backup):
        return spare("http://127.0.0.1:9/v1", "backup", **backup)

    def head(**fields):
        return spare("http://127.0.0.1:9/v1", "head", **fields)

    schema = {"structured_output_mode": "json_schema", "capabilities": ["tools", "structured_output"]}
    plain, responses_head = {"head": head(), "backup": named()}, head(protocol="responses")
    cases = {
        "unknown_task": (plain, ["backup"], "not_a_task"),
        "unknown_task_empty_list": (plain, [], "chat_agnet"),
        "chat_fallback_for_responses_head": ({"head": responses_head, "backup": named()}, ["backup"], "chat_agent"),
        "unknown_profile": (plain, ["missing"], "chat_agent"),
        "head_repeated": (plain, ["head"], "chat_agent"),
        "duplicate": (plain, ["backup", "backup"], "chat_agent"),
        "missing_required_capability": ({"head": head(), "backup": named(capabilities=[])}, ["backup"], "chat_agent"),
        "structured_mode_mismatch": ({"head": head(**schema), "backup": named(capabilities=[])}, ["backup"],
                                     "memory_dream"),
    }
    names = []
    for case, (profiles, spares, task) in cases.items():
        chain.studio.profiles(profiles, extra=["[fallbacks]", f"{task} = {json.dumps(spares)}"])
        run = subprocess.run([*chain.o.svc.checked_argv(), "run"], capture_output=True, text=True, timeout=30)
        said = run.stderr.strip().splitlines()[-1:]
        seen[f"invalid-{case}"] = said
        names.append(f"a model file whose chain is wrong ({case}) is refused at the start")
        ctx.equal(names[-1], (run.returncode, [json.loads(line).get("error") for line in said]),
                  (1, ["validation_error"]))
    native = {"head": head(protocol="responses", search_mode="native", capabilities=NATIVE),
              "backup": named(protocol="responses")}
    for case, profiles, spares, expected in (
            ("no native search behind a head with it", native, ["backup"],
             {"model_fallback:chat_agent": ["head", "backup"]}),
            ("a plain one", plain, ["backup"], {"model_fallback:chat_agent": ["head", "backup"]}),
            ("none", plain, [], {})):
        with chain.running(profiles, spares):
            shown = {task: fact["chain"] for task, fact in chain.fact().items()}
        names.append(f"a valid chain is taken for its own purpose only: {case}")
        ctx.equal(names[-1], shown, expected)
    ctx.witness(E2E + "test_invalid_chains_are_rejected", *names)


def structured(ctx, chain, seen):
    """T1196: a fallback is asked in the head's output mode, and a repair starts at the head again."""
    schema = {"type": "object", "required": ["value"], "properties": {"value": {"type": "string"}}}
    with Vendor(503) as head, Vendor(emitted(1, 1), emitted("x", 2)) as fallback:
        with chain.running({
                "head": spare(base(head), "head", structured_output_mode="function_tool"),
                "fallback": spare(base(fallback), structured_output_mode="json_schema",
                                  capabilities=["tools", "structured_output"])}):
            o = chain.o
            entry = o.op("entry", "private", o.user["assignment"], o.bot["assignment"])["entry"]
            o.op("main", "register", "plugin", "chain-source", entry)
            execution = o.svc.command("operator", "main", "trigger", "chain-source", "structured", json.dumps(
                {"text": "extract", "structured": {"mode": "function_tool", "schema": schema,
                                                   "validation_retries": 1}}),
                name="command operator main trigger <structured task> succeeds")["execution"]
            o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
            rows = [row[:2] for row in chain.attempts(execution)]
            value = chain.result(execution)
        seen["structured"] = {"attempts": rows, "result": value}
        again = "a structured request and its repair each start at the head and are answered by the fallback"
        ctx.equal(again, (head.requests, fallback.requests, rows, '"x"' in json.dumps(value)),
                  (2, 2, [("head", 0), ("fallback", 1)] * 2, True))
        mode = "the fallback is asked in the head's output mode, not in its own"
        ctx.equal(mode, [([tool["function"]["name"] for tool in body["tools"]], "response_format" in body)
                         for body in fallback.bodies], [(["emit_result"], False)] * 2)
        ctx.witness(E2E + "test_structured_task_sends_the_head_mode_to_the_fallback", again, mode)


def watched(ctx, seen):
    """T1197: the fallback fact is the latest answer of the task, as long as the head is the same one."""
    chain = Chain(ctx, "fallback-fact")
    key = "model_fallback:chat_agent"

    def said(facts):
        return {name: facts[key][name] for name in ("healthy", "state", "durable")}

    away = {"healthy": False, "state": "fallback", "durable": True}
    with Vendor(503, chat(), 503) as head, Vendor(chat()) as fallback:
        first = {"head": spare(base(head), "head"), "fallback": spare(base(fallback))}
        after_edit = {"head": first["head"], "other": spare(base(head), "other")}
        with chain.running(first):
            facts = [said(chain.fact())]
            for text in ("away", "back"):
                chain.turn(text)
                facts.append(said(chain.fact()))
        follows = "the fact is unknown before any answer, names the fallback that answered, and clears with the head"
        ctx.equal(follows, facts, [{"healthy": None, "state": "unknown", "durable": True}, away,
                                   {"healthy": True, "state": "head", "durable": True}])
        with chain.running({"head": first["head"]}):
            none = chain.fact()
        unwatched = "a task without a chain has no fact"
        ctx.equal(unwatched, none, {})
        # An answer kept from before its head was recorded.
        with closing(sqlite3.connect(chain.studio.data / "core.sqlite")) as db:
            db.execute("UPDATE core_meta SET value=json_remove(value,'$.profile_binding') "
                       "WHERE key LIKE 'model-profile-contract:%'")
            db.commit()
        with chain.running(after_edit):
            legacy = said(chain.fact())
        headless = "an answer that names no head leaves the fact unknown"
        ctx.equal(headless, legacy["healthy"], None)
        # Other settings, so that this turn's own contract is written anew.
        with chain.running({**first, "head": {**first["head"], "timeout_seconds": 11.0}}):
            _, state = chain.turn("away again")
        with chain.running(after_edit):
            reloaded = said(chain.fact())
        gone = "a fallback that answered last is still named once it left the chain, for the head is the same"
        ctx.equal(gone, (state, reloaded), ("completed", away))
        seen["watched"] = {"facts": facts, "legacy": legacy, "reloaded": reloaded}
        ctx.witness(E2E + "test_watchdog_fact_follows_latest_success", follows, unwatched, headless, gone)


def worked_on(ctx, chain, seen):
    """T1198, T1199, T1201 and T1202: a refusal that reports any usage was worked on, and state stays with its
    owner; neither is sent again anywhere."""
    def refused(title, step, fields, expected):
        """One turn on a head that answers `step`, and what its one attempt keeps."""
        with Vendor(step) as head, Vendor(503) as fallback:
            with chain.running({"head": spare(base(head), "head", max_retries=2, **fields),
                                "fallback": spare(base(fallback), **fields)}):
                execution, state = chain.turn()
                rows = chain.attempts(execution)
            usage = json.loads(rows[0][5]) or {}
            seen[title] = {"rows": [row[:5] for row in rows], "usage": usage}
            once = f"a refusal that reports {title} is neither sent again nor passed to the fallback"
            ctx.equal(once, (state, head.requests, fallback.requests, [row[:5] for row in rows]),
                      ("held", 1, 0, [("head", 0, "rejected", "unavailable", 0)]))
            kept = f"what that refusal reports ({title}) is kept as it is, and no total is made up"
            ctx.equal(kept, {name: usage.get(name) for name in expected}, expected)
            return once, kept

    names = refused("generated tokens", (503, {"error": {"code": "overloaded"}, "usage": {
        "prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}), {}, {"input": 3, "output": 5, "total": 8})
    ctx.witness(E2E + "test_usage_reported_by_a_rejection_never_switches", *names)
    names = refused("uncached input alone", (503, {"type": "error", "usage": {"input_tokens": 12, "output_tokens": 0}}),
                    spoken("anthropic_messages"), {"uncached_input": 12, "input": None, "total": None})
    ctx.witness(E2E + "test_partial_native_usage_on_rejection_never_switches", *names)
    partial = {
        "chat-cache": ("chat_completions", {"prompt_tokens_details": {"cached_tokens": 7}}, "cache", {}),
        "responses-reasoning": ("responses", {"output_tokens_details": {"reasoning_tokens": 7}}, "reasoning", {}),
        "native-cache": ("responses", {"input_tokens_details": {"cached_tokens": 7}}, "cache",
                         {"capabilities": NATIVE, "search_mode": "native"}),
        "claude-write": ("anthropic_messages", {"cache_creation": {"ephemeral_1h_input_tokens": 7}},
                         "cache_creation_1h", {}),
        "gemini-thinking": ("gemini", {"thoughtsTokenCount": 7}, "reasoning", {}),
    }
    for case, (protocol, detail, field, fields) in partial.items():
        body = {"usageMetadata" if protocol == "gemini" else "usage": detail, "error": {"message": "private body"}}
        names = refused(f"only a detail ({case})", (503, body), {**spoken(protocol), **fields},
                        {field: 7, "total": None})
        ctx.witness(f"{E2E}test_partial_usage_blocks_resend_and_switch[{case}]", *names)

    owned = responses({"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "head-owned"},
                      {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "get",
                       "arguments": json.dumps({"target": "owned lookup"}), "status": "completed"})
    with Vendor(owned, 503) as head, Vendor(DONE) as fallback:
        with chain.running({"head": spare(base(head), "head", protocol="responses"),
                            "fallback": spare(base(fallback), protocol="responses")}):
            _, state = chain.turn("owned state")
        carried = head.bodies[-1]["input"]
        name = "a request that carries what the head itself made stays with the head when it refuses"
        ctx.equal(name, (state, head.requests, fallback.requests, "head-owned" in json.dumps(carried)),
                  ("held", 2, 0, True))
        ctx.witness(E2E + "test_continuation_items_stay_on_their_profile", name)


def run(ctx):
    seen, chain = {}, Chain(ctx, "model-fallback")
    for scene in (switches, stays, resends, order, budget, interrupted, invalid, structured, worked_on):
        scene(ctx, chain, seen)
    watched(ctx, seen)
    ctx.write("model-fallback.json", seen)
