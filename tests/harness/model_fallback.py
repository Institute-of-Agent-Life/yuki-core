"""The main model's explicit fallback chain on the real owner: which failures move on, what is sent again, and
what a chain never does. The assertions follow upstream's tests/integration/test_model_fallback_chain_e2e.py.

Every model is a local vendor that answers by itself; nothing here reaches a real provider."""

import json
import os
import queue
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing
from urllib.request import Request, urlopen

from tests.harness.compact import call
from tests.harness.drawing import Studio, base, picture, profile, shown
from tests.peers.chat.recorder import Recorder

E2E = "tests/integration/test_model_fallback_chain_e2e.py::"
NATIVE = ["tools", "native_web_search", "reasoning"]
HOLD, CUT = "hold", "cut"
# Names a key that is nowhere: neither in the secrets file nor in the environment.
KEYLESS = {"api_key_env": "FALLBACK_KEY_NOBODY_SET"}
READER = "fixture-fallback-usage-0000000000000000000"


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
    repeats: a status, a body, (status, body), (status, body, headers), CUT for a body that ends in the middle, HOLD for no answer until
    the case releases it. `reply`, given instead, makes a step from the request."""

    def __init__(self, *script, reply=None):
        super().__init__()
        self.script, self.reply = list(script), reply
        self.bodies, self.paths, self.held, self.failed = [], [], queue.Queue(), []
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

    def play(self, *script):
        """The next scene's script, with nothing asked yet."""
        self.script = list(script)
        self.bodies.clear()

    def step(self, path, body):
        if self.reply:
            return self.reply(path, body)
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]

    def serve(self):
        while (wire := self.wires.get()) is not None:
            path, raw, answer = wire
            body = json.loads(raw)
            self.bodies.append(body)
            self.paths.append(path)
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
                status, body, *told = step if isinstance(step, tuple) else (200, step) if isinstance(step, dict) else (
                    step, {"error": {"code": "synthetic"}})
                answer.put((body, 0, status, *told))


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


def hop(index, profile, outcome, physical=None, category=None):
    """One hop as a request records it. A hop passed over has only its outcome."""
    told = {"hop": index, "profile_id": profile, "outcome": outcome}
    if physical is not None:
        told["physical"] = physical
    if category:
        told["category"] = category
    return told


def failure(profile, category, status=None):
    return {"profile_id": profile, "category": category, "status_code": status}


class Chain:
    """One owner whose model file is written anew for each scene. The first profile is the head."""

    def __init__(self, ctx, name):
        self.ctx = ctx
        self.placeholder = Recorder()
        self.studio = Studio(ctx, name, self.placeholder, {"head": spare(refused_url(), "head")})
        self.o = self.studio.o
        settings = self.studio.data / "yuki.toml"
        settings.write_text('operator_registry_file="operators.toml"\n' + settings.read_text())
        (self.studio.data / "operators.toml").write_text(
            '[[operators]]\nprincipal_id="00000000-0000-4000-8000-000000000652"\ntoken_env="FALLBACK_READER"\n'
            'capabilities=["control.config.file.content.read"]\n')

    def write(self, profiles, chain=None, task="chat_agent"):
        chain = list(profiles)[1:] if chain is None else chain
        self.studio.profiles(profiles, extra=["[fallbacks]", f"{task} = {json.dumps(chain)}"] if chain else ())

    def running(self, profiles, chain=None, task="chat_agent"):
        self.write(profiles, chain, task)
        return self.o.svc.running(environment={**os.environ, "FALLBACK_READER": READER})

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

    def walked(self, execution):
        """How each model request of a turn went: its hops, in order, and the failure it ended with."""
        requests = self.o.rows("SELECT q.id FROM model_requests q JOIN activations a ON a.id=q.activation "
                               "WHERE a.execution=? ORDER BY q.rowid", execution)
        shown = [self.o.op("model", "inspect", logical, name="command operator model inspect <request> succeeds")
                 for logical, in requests]
        return [(one["route_hops"], one["error"]) for one in shown]

    def invocations(self):
        """How many model invocations the usage page counts."""
        request = Request("http://" + self.o.svc.address + "/admin/v1/models/stats?range=24h&timezone=UTC",
                          headers={"Authorization": "Bearer " + READER})
        with urlopen(request, timeout=10) as answer:
            return json.load(answer)["summary"]["invocations"]

    def result(self, execution):
        found = self.o.rows("SELECT result FROM main_turns WHERE execution=?", execution)[0][0]
        return json.loads(found) if found else None

    def fact(self):
        return self.o.op("profiles", "fallbacks")


def switched(ctx, chain, seen, case, fallback, category, physical):
    """One turn whose head certainly never took the request: the fallback is asked once."""
    execution, state = chain.turn()
    (hops, error), = chain.walked(execution)
    answered = chain.result(execution)
    seen[f"switch-{case}"] = hops
    moved = f"a head that did not accept the request ({case}) is left for the fallback, asked once"
    ctx.equal(moved, (state, "ok" in answered.values(), [b["model"] for b in fallback.bodies]),
              ("completed", True, ["model-fallback"]))
    kept = f"the request ({case}) records the head's failure with its kind and sends, then the fallback's success"
    ctx.equal(kept, (hops, error), ([hop(0, "head", "failed_not_accepted", physical, category),
                                     hop(1, "fallback", "success", 1)], None))
    ctx.witness(f"{E2E}test_not_accepted_head_failure_switches_once[{case}]", moved, kept)


# case: (what the head does, its status, the kind of failure the request records)
UNKNOWN = {"cut_reply": (CUT, 200, "body_interrupted"), "read_timeout": (HOLD, None, "timeout"),
           "http400": (400, 400, "invalid_request"), "http404": (404, 404, "rejected"),
           "http504": (504, 504, "gateway_timeout")}


def served(ctx, chain, seen):
    """T1182, T1183 and T1186 on one owner: which answers of the head move on, and which never do."""
    with Vendor(chat()) as head, Vendor(chat()) as fallback:
        with chain.running({"head": spare(base(head), "head", max_retries=1, timeout_seconds=3.0),
                            "fallback": spare(base(fallback))}):
            for case, status, category, sends in (("http429", 429, "rate_limited", 1),
                                                  ("http503", 503, "unavailable", 2),
                                                  ("http401", 401, "authentication", 1)):
                head.play(status)
                fallback.play(chat())
                switched(ctx, chain, seen, case, fallback, category, sends)
                ctx.equal(f"the head really got that many requests ({case})", head.requests, sends)
            for case, (step, status, category) in UNKNOWN.items():
                head.play(step)
                fallback.play(chat())
                execution, ended = chain.turn()
                (hops, error), = chain.walked(execution)
                seen[f"stay-{case}"] = {"hops": hops, "error": error}
                name = f"a head whose request may have been taken or was wrong ({case}) is the last one asked"
                ctx.equal(name, (ended, head.requests, fallback.requests), ("held", 1, 0))
                told = f"that request ({case}) records one failed hop and which kind of failure it was"
                ctx.equal(told, (hops, error), ([hop(0, "head", "failed", 1, category)],
                                                failure("head", category, status)))
                ctx.witness(f"{E2E}test_unknown_or_request_shaped_failure_never_switches[{case}]", name, told)
            head.play(503, 503, chat())
            fallback.play(chat())
            turns = [chain.turn(text) for text in ("first", "second")]
            asked = [[row["profile_id"] for row in chain.walked(execution)[0][0]] for execution, _ in turns]
            name = "the next turn starts at the head again, which answers once it is back"
            ctx.equal(name, ([state for _, state in turns], asked, head.requests, fallback.requests),
                      (["completed"] * 2, [["head", "fallback"], ["head"]], 3, 1))
            ctx.witness(E2E + "test_next_chain_starts_at_the_recovered_head", name)


def refusing(ctx, chain, seen):
    """T1182 and T1192 on one owner: a head nobody listens for, and a turn that keeps the chain it began with."""
    with Vendor(chat()) as old, Vendor(chat()) as new:
        with chain.running({"head": spare(refused_url(), "head", max_retries=1), "fallback": spare(base(old))}):
            switched(ctx, chain, seen, "refused", old, "connect_failed", 2)
            # The turn is held at its first answer, which asks for a second request after the change.
            old.play(HOLD, chat())
            event = chain.o.human("pinned")
            answer = old.held.get(timeout=12)
            view = chain.o.op("profiles", "read")
            view["document"]["profiles"]["fallback"].update(base_url=base(new), model="model-new")
            chain.o.svc.command("operator", "profiles", "apply", json.dumps(
                {"request_id": str(uuid.uuid4()), "expected_revision": view["revision"],
                 "document": view["document"]}), name="command operator profiles apply <new fallback> succeeds")
            answer.put((chat(calls=[call("pinned-1", "yuki", {"command": "help"})]), 0, 200))
            chain.o.finished(event)
            execution, = chain.o.rows("SELECT id FROM executions WHERE source=?", event)[0]
            later = [row["profile_id"] for row in chain.walked(execution)[-1][0]]
            during = (old.requests, new.requests)
            _, state = chain.turn("after the change")
        seen["pinned"] = {"during": during, "after": (old.requests, new.requests)}
        name = "a turn begun before a change asks its head and then its own fallback, and the next turn the new one"
        ctx.equal(name, (later, during, state, old.requests, new.requests),
                  (["head", "fallback"], (2, 0), "completed", 2, 1))
        ctx.witness(E2E + "test_pinned_activation_keeps_its_chain", name)


def keyless(ctx, chain, seen):
    """T1181, T1182 and T1200: a missing key fails at first use, unsent, and only a chain records that."""
    with Vendor(chat()) as head, Vendor(chat()) as fallback:
        with chain.running({"head": spare(base(head), "head", max_retries=1, **KEYLESS),
                            "fallback": spare(base(fallback))}):
            switched(ctx, chain, seen, "missing_key", fallback, "credential_missing", 0)
            ctx.equal("a head without its key is never asked", head.requests, 0)
        head.play(503)
        with chain.running({"head": spare(base(head), "head"), "nokey": spare(base(head), "nokey", **KEYLESS)}):
            execution, state = chain.turn()
            (hops, error), = chain.walked(execution)
        seen["last-hop-keyless"] = {"hops": hops, "error": error}
        name = "a last hop that could send nothing leaves the failure of the one that was asked"
        ctx.equal(name, (state, error, head.requests), ("held", failure("head", "unavailable", 503), 1))
        both = "both hops are recorded, the second without a request"
        ctx.equal(both, hops, [hop(0, "head", "failed_not_accepted", 1, "unavailable"),
                               hop(1, "nokey", "failed_not_accepted", 0, "credential_missing")])
        ctx.witness(E2E + "test_a_zero_request_last_hop_keeps_the_dispatched_error", name, both)
    with chain.running({"head": spare(refused_url(), "head")}):
        before = chain.invocations()
        execution, state = chain.turn()
        (hops, error), = chain.walked(execution)
        rows = [row[:4] for row in chain.attempts(execution)]
        counted = chain.invocations()
    alone = "a route without a chain fails as it always did: one request, counted once, and no hops"
    ctx.equal(alone, (state, hops, error, rows, counted - before),
              ("held", None, failure("head", "connect_failed"), [("head", 0, "rejected", "connect_failed")], 1))
    with chain.running({"head": spare(refused_url(), "head", **KEYLESS)}):
        execution, state = chain.turn()
        (hops, error), = chain.walked(execution)
        after = chain.invocations()
    unset = "without a chain a missing key is a failure of its own kind and no invocation"
    ctx.equal(unset, (state, hops, error, after), ("held", None, failure("head", "credential_missing"), counted))
    seen["no-chain"] = {"refused": rows, "keyless": error}
    ctx.witness(E2E + "test_empty_chain_keeps_todays_failure", alone, unset)


def resends(ctx, chain, seen):
    """T1184: with two retries, only a request the transport certainly refused is sent again, in any protocol."""
    cases = {"read_timeout": (HOLD, 1, "failed", "timeout", None),
             "cut_reply": (CUT, 1, "failed", "body_interrupted", 200),
             "http504": (504, 1, "failed", "gateway_timeout", 504),
             "http503": (503, 3, "failed_not_accepted", "unavailable", 503),
             "refused": (None, 3, "failed_not_accepted", "connect_failed", None)}
    for protocol in ("chat_completions", "responses", "anthropic_messages", "gemini"):
        fields = {**spoken(protocol), "max_retries": 2, "timeout_seconds": 3.0}

        def sent(case, head):
            step, sends, outcome, category, status = cases[case]
            if step:
                head.play(step)
            execution, ended = chain.turn()
            (_, error), = chain.walked(execution)
            rows = [(row[0], row[2] == "rejected" and row[4] == 1) for row in chain.attempts(execution)]
            seen[f"resend-{protocol}-{case}"] = {"error": error, "sends": len(rows)}
            name = f"{protocol}: a request that met {case} is sent {sends} time(s) in all"
            ctx.equal(name, (ended, head.requests if step else sends, rows),
                      ("held", sends, [("head", outcome == "failed_not_accepted")] * sends))
            kind = f"{protocol}: the request that met {case} fails with that kind of failure"
            ctx.equal(kind, error, failure("head", category, status))
            same = f"{protocol}: every send after {case} carries the same request"
            ctx.check(same, all(body == head.bodies[0] for body in head.bodies))
            ctx.witness(f"{E2E}test_transport_retry_resends_only_unaccepted_requests[{case}-{protocol}]",
                        name, kind, same)

        with Vendor(503) as head:
            with chain.running({"head": spare(base(head), "head", **fields)}):
                for case in list(cases)[:4]:
                    sent(case, head)
            head.bodies.clear()
            with chain.running({"head": spare(refused_url(), "head", **fields)}):
                sent("refused", head)


def image_failure(ctx, seen):
    """T1187: skipping the last hop preserves the last dispatched failure and its physical attempts."""
    chain = Chain(ctx, "fallback-image")
    image = picture((15, 60, 210))
    chain.studio.file("/workspace/look.png").write_bytes(image)
    look = call("look", "view_file", {"path": "look.png", "question": "看清画面"})
    images = ["tools", "image_input"]
    with Vendor(chat(calls=[look]), 503) as fallback, Vendor(chat()) as never:
        with chain.running({"head": spare(refused_url(), "head", capabilities=images),
                            "fallback": spare(base(fallback), capabilities=images, max_retries=1),
                            "textonly": spare(base(never), "textonly")}):
            execution, state = chain.turn("look")
            # The first logical request obtains the picture. Count only the request carrying it.
            _, (hops, error) = chain.walked(execution)
            attempts = chain.o.rows(
                "SELECT t.profile_id FROM model_attempts t WHERE t.logical=("
                "SELECT q.id FROM model_requests q JOIN activations a ON a.id=q.activation "
                "WHERE a.execution=? ORDER BY q.rowid DESC LIMIT 1) ORDER BY t.ordinal", execution)
        seen["image-failure"] = {"hops": hops, "error": error, "physical": len(attempts)}
        sent = "both sends to the fallback carry the picture and the text-only vendor gets nothing"
        ctx.equal(sent, (never.requests, [shown(body, "look") == [image] for body in fallback.bodies[1:]]),
                  (0, [True, True]))
        walked = "the image request makes three physical attempts and skips the text-only hop"
        ctx.equal(walked, ([row[0] for row in attempts], hops),
                  (["head", "fallback", "fallback"],
                   [hop(0, "head", "failed_not_accepted", 1, "connect_failed"),
                    hop(1, "fallback", "failed_not_accepted", 2, "unavailable"),
                    hop(2, "textonly", "skipped_capability")]))
        last = "the skipped hop leaves the turn held with the last dispatched 503"
        ctx.equal(last, (state, error), ("held", failure("fallback", "unavailable", 503)))
        ctx.witness(E2E + "test_all_hops_failing_raise_the_last_dispatched_error", sent, walked, last)


def prechecks(ctx, chain, seen):
    """T1188: hops that cannot carry a request are passed over, and the request says why."""
    with Vendor(DONE) as capable, Vendor(DONE) as never:
        native = {"protocol": "responses", "capabilities": NATIVE, "search_mode": "native"}
        with chain.running({"head": spare(refused_url(), "head", **native),
                            "plain": spare(base(never), "plain", protocol="responses"),
                            "small": spare(base(never), "small", max_input_tokens=1, **native),
                            "capable": spare(base(capable), "capable", **native)}):
            execution, state = chain.turn("search the news " * 20)
            (hops, _), = chain.walked(execution)
            answered = chain.result(execution)
        seen["prechecks"] = hops
        passed = "a fallback without native search and one too small are passed over unsent, each with its reason"
        ctx.equal(passed, (never.requests, hops),
                  (0, [hop(0, "head", "failed_not_accepted", 1, "connect_failed"),
                       hop(1, "plain", "skipped_capability"), hop(2, "small", "skipped_capacity"),
                       hop(3, "capable", "success", 1)]))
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
    """T1190: a cancelled turn walks no further."""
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
        run = subprocess.run([*chain.o.svc.checked_argv(), "run"], capture_output=True, text=True, timeout=30,
                             env={**os.environ, "FALLBACK_READER": READER})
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
    """A fallback is asked in the head's output mode, and a repair starts at the head again. This is Main's own
    structured task; T1196 asks it of the dream's runner, so it is no witness for that one."""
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
    def refused(title, step, expected, head, fallback):
        """One turn on a head that answers `step`, and what its one attempt keeps."""
        head.play(step)
        fallback.play(503)
        execution, state = chain.turn()
        (hops, error), = chain.walked(execution)
        rows = chain.attempts(execution)
        usage = json.loads(rows[0][5]) or {}
        seen[title] = {"hops": hops, "error": error, "usage": usage}
        once = f"a refusal that reports {title} is neither sent again nor passed to the fallback"
        ctx.equal(once, (state, head.requests, fallback.requests, [row[4] for row in rows], hops, error),
                  ("held", 1, 0, [0], [hop(0, "head", "failed", 1, "unavailable")],
                   failure("head", "unavailable", 503)))
        kept = f"what that refusal reports ({title}) is kept as it is, and no total is made up"
        ctx.equal(kept, {name: usage.get(name) for name in expected}, expected)
        return once, kept

    def private(protocol, detail):
        return 503, {"usageMetadata" if protocol == "gemini" else "usage": detail, "error": {"message": "private body"}}

    generated = (503, {"error": {"code": "overloaded"}, "usage": {
        "prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}})
    uncached = (503, {"type": "error", "usage": {"input_tokens": 12, "output_tokens": 0}})
    # One start for each kind of head: (its fields, [(test, what the refusal reports, the answer, what is kept)]).
    partial = "test_partial_usage_blocks_resend_and_switch"
    heads = (
        (spoken("chat_completions"), [
            ("test_usage_reported_by_a_rejection_never_switches", "generated tokens", generated,
             {"input": 3, "output": 5, "total": 8}),
            (partial + "[chat-cache]", "only a detail (chat-cache)",
             private("chat_completions", {"prompt_tokens_details": {"cached_tokens": 7}}),
             {"cache": 7, "total": None})]),
        (spoken("responses"), [
            (partial + "[responses-reasoning]", "only a detail (responses-reasoning)",
             private("responses", {"output_tokens_details": {"reasoning_tokens": 7}}),
             {"reasoning": 7, "total": None})]),
        ({**spoken("responses"), "capabilities": NATIVE, "search_mode": "native"}, [
            (partial + "[native-cache]", "only a detail (native-cache)",
             private("responses", {"input_tokens_details": {"cached_tokens": 7}}), {"cache": 7, "total": None})]),
        (spoken("anthropic_messages"), [
            ("test_partial_native_usage_on_rejection_never_switches", "uncached input alone", uncached,
             {"uncached_input": 12, "input": None, "total": None}),
            (partial + "[claude-write]", "only a detail (claude-write)",
             private("anthropic_messages", {"cache_creation": {"ephemeral_1h_input_tokens": 7}}),
             {"cache_creation_1h": 7, "total": None})]),
        (spoken("gemini"), [
            (partial + "[gemini-thinking]", "only a detail (gemini-thinking)",
             private("gemini", {"thoughtsTokenCount": 7}), {"reasoning": 7, "total": None})]),
    )
    for fields, cases in heads:
        with Vendor(503) as head, Vendor(503) as fallback:
            with chain.running({"head": spare(base(head), "head", max_retries=2, **fields),
                                "fallback": spare(base(fallback), **fields)}):
                for test, title, step, expected in cases:
                    ctx.witness(E2E + test, *refused(title, step, expected, head, fallback))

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
    for scene in (served, refusing, keyless, resends, prechecks, budget, interrupted, invalid, structured,
                  worked_on):
        scene(ctx, chain, seen)
    image_failure(ctx, seen)
    watched(ctx, seen)
    ctx.write("model-fallback.json", seen)
