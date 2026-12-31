"""CORE-064: the core transaction boundary of ordinary Work continuity and external delegation, on the
real Rust owner with a loopback model, a loopback connector plugin and paired loopback devices.

Each scenario builds its own owner, connector and device, so it runs and fails on its own, and a failure in
its fixture reports apart from a failure of the behaviour it proves. The five K00 scenarios are the card's
fail conditions: a private request the Host admits keeps one Work through a crash and a redelivery; a
control's receipt and the control input it owes the issuing Work commit together or not at all; a Work never
waits on a delegation that waits on it; an observation never steers; a closed Work takes no new protocol ref.
The other scenarios hold the write-out state machine, the turn a native event belongs to, the session a
record owns, the closing of records and the reading of old v4 data. Round e's scenarios replay earlier ones' facts
in the orders the land review found, and every checkpoint of every scenario runs the store invariants
(src/work/invariants.sql), so a state that does not converge fails wherever it shows."""

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

from tests.harness import CaseFailure, delegation_owners, delegation_results, group_turns, handoffs, pauses, qq_typing, worker_questions
from tests.harness.cargo_target import cargo_binary
from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.peers.chat.recorder import Recorder

REVIEW = "baseline/v4/work-continuity-64/domain-source-review.json"
FULL_ACCESS = {"write_paths": ["/"], "network": True, "commands": ["*"]}
CONTROL_GRANTS = '["tool.call","forget.owner","device.connections","native.events"]'
ARMED = "SELECT 1 FROM work_waits WHERE work=? AND state='armed'"
# The delegation store's invariants: one statement whose rows are the invariants a store breaks.
INVARIANTS = "src/work/invariants.sql"


def results(wire, ids):
    return {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") in ids}


def texts(wire):
    return json.dumps(wire["messages"], ensure_ascii=False)


def key(frame):
    """The control a frame writes out, or the control a journal read asks about."""
    arguments = frame["params"]["arguments"]
    return arguments.get("key") or arguments.get("operation_id")


def intent(frame):
    return frame["params"]["arguments"]["intent"]


def journal(status, **facts):
    """What the connector's journal answers for get(operation_id): the device's stored receipt, or not_found."""
    return {"status": status, **facts}


class Scenario:
    """Names each assertion by its scenario and phase: the fixture it builds, then the behaviour it proves. Every
    checkpoint (each check, and each wait that ends) also runs the store invariants over the scenario's owner, whatever
    order its events came in; the scenario passes only if every checkpoint kept them."""

    def __init__(self, ctx, name):
        self.ctx, self.name, self.phase = ctx, name, "fixture"
        self.invariants = (ctx.root / INVARIANTS).read_text(encoding="utf-8")
        self.store, self.checkpoints, self.broken = None, 0, []

    def watch(self, owner):
        self.store = owner

    def checkpoint(self, what):
        store = self.store
        if store is None or not (store.svc.data / "core.sqlite").exists() or not store.rows(
                "SELECT 1 FROM sqlite_master WHERE name='work_delegations'"):
            return
        self.checkpoints += 1
        broken = sorted(set(store.rows(self.invariants)))
        if broken:
            self.broken.append({"phase": self.phase, "at": what, "broken": broken})

    def kept(self):
        """The scenario's verdict on its store: every checkpoint kept the invariants."""
        if not self.checkpoints:
            return
        first = self.broken[0] if self.broken else None
        self.ctx.check(f"{self.name} store: every checkpoint keeps the delegation invariants" + (
            f" (first broken in {first['phase']} at '{first['at']}': {first['broken']})" if first else ""), not first)

    def behaviour(self):
        self.phase = "behaviour"

    def check(self, what, condition):
        self.checkpoint(what)
        self.ctx.check(f"{self.name} {self.phase}: {what}", condition)

    def equal(self, what, actual, expected):
        self.check(what, actual == expected)

    def until(self, what, owner, fn):
        try:
            found = owner.until(fn)
        except CaseFailure:
            raise
        except AssertionError:
            self.check(what, False)
        self.checkpoint(what)
        return found

    def wire(self, what, owner, model, timeout=12):
        try:
            return owner.wire(model, timeout)
        except CaseFailure:
            raise
        except Exception:
            self.check(what, False)


class Connector:
    """The connector plugin the test answers. Every tool.call the Host sends it is one line of frames.jsonl,
    so a control sent twice under one key shows twice. Each call the plugin makes to the Host is a
    cmd-<n>.json it sends, answered as out-<n>.json."""

    def __init__(self, owner, folder, s):
        self.owner, self.folder, self.s, self.seen, self.seq = owner, folder, s, {}, 100
        folder.mkdir(exist_ok=True)

    def config(self, ctx, tools=(), schema='{type="object"}'):
        argv = json.dumps([str(ctx.root / "tests/peers/terminal/consumer.py"), str(self.folder),
                           str(ctx.root / "sdk/python")])
        text = (f'\n[[plugins]]\nid="connector"\nnamespace="connector"\nprogram={json.dumps(sys.executable)}\n'
                f'args={argv}\ngrants={CONTROL_GRANTS}\n'
                '[[plugins.tools]]\nname="agent_control"\ndescription="native agent control"\ncacheable=false\n'
                f'parallel_read=false\nschema={schema}\n')
        for name in tools:
            text += (f'[[plugins.tools]]\nname="{name}"\ndescription="loopback probe"\ncacheable=false\n'
                     'parallel_read=false\nschema={type="object"}\n')
        return text

    def frames(self, name="agent_control"):
        log = self.folder / "frames.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [f for f in map(json.loads, lines) if f["params"]["name"] == name]

    def keyed(self, control, intent=None):
        return [f for f in self.frames() if key(f) == control and intent in (None, f["params"]["arguments"]["intent"])]

    def take(self, what, name="agent_control"):
        """The next frame of `name` the Host sent."""
        seen = self.seen.get(name, 0)
        found = self.s.until(what, self.owner, lambda: (self.frames(name)[seen:] or [None])[0])
        self.seen[name] = seen + 1
        return found

    def answer(self, frame, data=None, error=None):
        body = {"ok": False, "error": error} if error else {"ok": True, "data": data}
        self.command({"id": frame["id"], "reply": body})

    def sent(self, frame):
        """Answer a control as taken and wait until the core records it written out."""
        self.answer(frame, {"accepted": True})
        self.s.until("the core records the control written out", self.owner, lambda: self.owner.rows(
            "SELECT 1 FROM work_native_controls WHERE key=? AND state NOT IN('pending','writing')", key(frame)))

    def command(self, body):
        self.seq += 1
        out = self.folder / ("cmd-" + str(self.seq) + ".json")
        out.with_suffix(".tmp").write_text(json.dumps(body))
        out.with_suffix(".tmp").replace(out)
        return self.folder / ("out-" + str(self.seq) + ".json")

    def send(self, method, params):
        return self.command({"id": self.seq + 1, "method": method, "params": params})

    def rpc(self, method, params):
        answered = self.send(method, params)
        self.s.until("the Host answers " + method, self.owner, answered.is_file)
        return json.loads(answered.read_bytes())


def http(owner, method, path, token=None, body=None):
    headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request("http://" + owner.svc.address + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=8) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def http_json(owner, path, token=None, body=None):
    _, value = http(owner, "GET" if body is None else "POST", path, token, body)
    return value.get("data", value)


def phone(owner):
    code = owner.op("personal", "issue", owner.actor, str(uuid.uuid4()), "chat")["code"]
    return http_json(owner, "/client/v1/pair", body={"code": code, "device_label": "phone"})["token"]


def child_address(ctx, owner, label):
    """The listen address a crash child owner printed when it booted."""
    log = ctx.output / (label + ".log")

    def booted():
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if log.exists() else []:
            if line.startswith("{") and '"listen"' in line:
                return json.loads(line)["listen"]
        return None
    return owner.until(booted)


def write_db(owner, sql, *args):
    """What an older reader left in the store: written straight into it, beside the owner."""
    with closing(sqlite3.connect(owner.svc.data / "core.sqlite", timeout=10)) as db:
        db.execute(sql, args)
        db.commit()


class Bench:
    """One owner with a loopback model, the connector plugin and the owner's paired computer."""

    def __init__(self, ctx, s, path, tools=(), extra="", schema='{type="object"}', binding=False):
        self.ctx, self.s, self.path, self.tools, self.extra, self.schema = ctx, s, path, tools, extra, schema
        self.binding = binding  # whether the model's own messages have somewhere to go
        self.o = Owner(ctx, path, 63)
        s.watch(self.o)
        self.connector = Connector(self.o, ctx.working / (path + "-plugin"), s)
        self.device = self.handle = None

    def __enter__(self):
        self.recorder = Recorder()
        self.model = self.recorder.__enter__()
        self.o.config(self.model, self.extra, binding=self.binding)
        with (self.o.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(self.connector.config(self.ctx, self.tools, self.schema))
        return self

    def __exit__(self, *exc):
        # What the connector received, kept beside the run's other evidence.
        log = self.connector.folder / "frames.jsonl"
        if log.exists():
            (self.ctx.output / (self.path + "-frames.jsonl")).write_bytes(log.read_bytes())
        if (self.o.svc.data / "core.sqlite").exists():
            # Diagnostics only: an older schema without these tables or columns must not turn the
            # scenario's own verdict into a dump error.
            dump = {}
            for name, sql in (("controls", "SELECT * FROM work_native_controls ORDER BY rowid"),
                              ("delegations", "SELECT * FROM work_delegations"),
                              ("works", "SELECT id,parent,status FROM work_nodes"),
                              ("calls", "SELECT target,state,result FROM operations WHERE action='external' ORDER BY rowid")):
                try:
                    dump[name] = self.o.rows(sql)
                except Exception as error:
                    dump[name] = {"unreadable": repr(error)}
            self.ctx.write(self.path + "-controls.json", dump)
        return self.recorder.__exit__(*exc)

    @property
    def mine(self):
        return self.device["device_id"]

    def ready(self):
        (self.connector.folder / "ready.json").unlink(missing_ok=True)

    def link(self):
        self.s.until("the connector plugin starts", self.o, (self.connector.folder / "ready.json").is_file)
        if self.device is None:
            code = self.o.op("personal", "issue", self.o.actor, str(uuid.uuid4()), "connector")["code"]
            self.device = http_json(self.o, "/agents/v1/pair", body={"code": code, "device_label": "work computer"})
        proof = http_json(self.o, "/core/v1/entry/exchange", self.device["token"],
                          {"purpose": "connector", "plugin": "connector"})["proof"]
        self.handle = self.connector.rpc("device.connect", {"proof": proof})["result"]["handle"]

    @contextmanager
    def running(self, environment=None):
        self.ready()
        with self.o.svc.running(environment=environment):
            self.link()
            yield self

    @contextmanager
    def back(self):
        """The owner runs again after the connector's configuration changed: the operator approves its declaration
        again, if it changed, and enables it."""
        self.ready()
        with self.o.svc.running():
            body = {"plugin_id": "connector"}
            state = self.o.op("control", "read", "plugin.get", json.dumps(body))
            if state["status"] == "discovered":
                self.o.op("control", "write", "plugin.approve", json.dumps({
                    **body, "request_id": str(uuid.uuid4()), "expected_revision": state["revision"],
                    "permissions": state["requested_permissions"]}))
                state = self.o.op("control", "read", "plugin.get", json.dumps(body))
            self.o.op("control", "write", "plugin.enable", json.dumps({
                **body, "request_id": str(uuid.uuid4()), "expected_revision": state["revision"]}))
            self.link()
            yield self

    def offline(self):
        """The computer's connection closes: controls for it wait."""
        self.connector.rpc("device.close", {"handle": self.handle})

    def started(self, words, *specs):
        """A Work the model starts with one delegation per spec, each first control taken and sent."""
        s, o, c = self.s, self.o, self.connector
        o.human(words)
        _, q = s.wire("the model is asked for the delegations", o, self.model)
        calls = [call("start", "manage_task", {"action": "start", "goal": words})]
        calls += [call(f"d{n}", "start_subtask", {"goal": goal, "executor": {"agent": "claude", "device": self.mine}, **extra})
                  for n, (goal, extra) in enumerate(specs)]
        _, q, seen = self.ask(q, *calls)
        records = [seen[f"d{n}"].get("child_id") for n in range(len(specs))]
        s.check("each delegation is registered", all(records))
        prompts = {}
        for _ in specs:
            frame = c.take("a delegation's first control is written out")
            prompts[frame["params"]["arguments"]["delegation"]] = frame
            c.sent(frame)
        return records, seen["d0"].get("parent_work_id"), [prompts[r] for r in records], q

    @contextmanager
    def killed(self):
        """The owner runs until the case kills it, as a power loss would."""
        self.ready()
        server = subprocess.Popen([*self.o.svc.checked_argv(), "run"], stdout=subprocess.PIPE, text=True)
        try:
            self.o.svc.address = json.loads(server.stdout.readline())["listen"]
            self.link()
            yield self
        finally:
            server.kill()
            server.wait(timeout=10)
            server.stdout.close()

    def crash(self, phase, during):
        """Run the owner as the crash child, act on it, and see it killed at `phase`'s commit barrier."""
        self.ready()
        with ThreadPoolExecutor(max_workers=1) as pool:
            death = pool.submit(kill_writer, self.ctx, self.o.svc.data, "work_delivery_crash_child", phase, {})
            self.s.until("the crash child's connector plugin starts", self.o,
                         (self.connector.folder / "ready.json").is_file)
            self.o.svc.address = child_address(self.ctx, self.o, "work_delivery_crash_child-" + phase)
            self.link()
            during()
            death.result()

    def notify(self, record, event, payload, wait=True):
        params = {"handle": self.handle, "operation": record, "event_key": event, "payload": payload}
        return self.connector.rpc("native.notify", params) if wait else self.connector.send("native.notify", params)

    def ask(self, q, *calls):
        """Answer the model's request with `calls`; the request that carries their results, and the results by
        call ID. Another Work's request that comes first is let end."""
        reply(q, calls=list(calls))
        what = "the model is asked again after " + ", ".join(c["id"] for c in calls)
        for _ in range(3):
            body, q = self.s.wire(what, self.o, self.model)
            seen = results(body, {c["id"] for c in calls})
            if seen:
                return body, q, seen
            reply(q, "好的")
        self.s.check(what, False)


def request(prompt, permission, tool="Bash"):
    return {"kind": "request", "control": key(prompt), "permission_id": permission, "request": "permission",
            "tool": tool, "answer_at": "yuki_or_user"}


def delegated(b, extra=None, words="让电脑上的 Claude 修一下登录的 bug"):
    """A Work the model starts and a delegation record under it, its first control taken by the connector."""
    s, o = b.s, b.o
    o.human(words)
    _, q = s.wire("the model is asked for the delegation", o, b.model)
    args = {"goal": "修复登录 bug", "context": "报错在 login.py", "executor": {"agent": "claude", "device": b.mine},
            "cwd": "/work/app", **(extra or {})}
    body, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "修好登录"}),
                          call("d1", "start_subtask", args))
    d1 = seen["d1"]
    s.equal("start_subtask with an executor registers a delegation record",
            (d1.get("ok", True), d1.get("status")), (True, "dispatching"))
    prompt = b.connector.take("the record's first control is written out")
    return d1["child_id"], d1["parent_work_id"], prompt, q


def review(ctx, s):
    doc = json.loads((ctx.root / REVIEW).read_text(encoding="utf-8"))
    s.behaviour()
    numbers = [p["number"] for p in doc["pull_requests"]]
    s.equal("the source review reads every pull request the card's source_ref names",
            sorted(numbers), [577, 616, 637, 639, 656, 658, 659, 670, 672, 712, 725, 740])
    s.check("the source review reads the tool-kernel document", any(d["path"].endswith("tool-kernel.md") for d in doc["documents"]))
    findings = [f for p in doc["pull_requests"] for f in p["findings"]]
    s.check("every finding is verified or pending", all(f["status"] in ("verified", "pending") for f in findings))
    s.check("every pending finding says why", all(f.get("reason") for f in findings if f["status"] == "pending"))
    return doc


# K00 1 ---------------------------------------------------------------------------------------------------------
def k00_admission(ctx, s):
    """A private request the Host admits keeps one Work through a crash and a redelivery."""
    o = Owner(ctx, "k1", 63)
    s.watch(o)
    with o.svc.running():
        first = o.human("帮我查一下我有哪些定时任务")
    frame = {"source": "P-1", "account": o.user["account"], "bot_stage": o.bot["assignment"], "reply_bot": "100",
             "occurred": 100, "observed": 100, "kind": "message", "sender": {"nickname": "Alice"},
             "segments": [{"type": "text", "text": "帮我查一下我有哪些定时任务"}]}
    with Recorder() as model:
        # A retired segment limit of one request is read and ignored: the Work runs on its one root budget.
        o.config(model, "[work_segments]\nmodel_requests=1\nresume_delay_ms=2000\n", binding=False)
        with ThreadPoolExecutor(max_workers=1) as pool:
            death = pool.submit(kill_writer, ctx, o.svc.data, "work_delivery_crash_child", "host-admitted", {})
            _, q = s.wire("the model is asked for the private request", o, model)
            reply(q, calls=[call("look", "get_schedules", {})])
            death.result()
        s.behaviour()
        works = o.rows("SELECT w.id,w.goal,w.status,w.parent IS NULL FROM work_nodes w")
        s.equal("the Host admits one Work for the private request before its first tool runs",
                [(goal, status, root) for _, goal, status, root in works],
                [("", "active", 1)])
        work = works[0][0]
        s.equal("the admission names the original input and says the Host made it",
                o.rows("SELECT event,work,admission FROM work_accept_sources"), [(first, work, "host")])
        execution = o.rows("SELECT id FROM executions WHERE source=?", first)[0][0]
        s.equal("the admitted Work is bound to the original execution under the input's occurrence",
                o.rows("SELECT execution,occurrence,kind FROM work_runs WHERE work=?", work),
                [(execution, f"admit:{first}", "accept")])
        s.equal("the crash came before the admitted call ran", o.rows(
            "SELECT o.state FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id"
            " WHERE i.execution=? AND i.call_id='look'", execution), [("intent",)])
        with o.svc.running():
            body, q = s.wire("the restarted owner asks the model again", o, model)
            s.check("after the restart the original call runs once and its result reaches the model",
                    "look" in results(body, {"look"}))
            redelivered = o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), "--accept")["event"]
            s.equal("the redelivered message is the original input, not a new one", redelivered, first)
            second = o.human("顺便看看明天的")
            s.until("the interjection is taken in", o, lambda: o.rows("SELECT 1 FROM main_inputs WHERE event=?", second))
            reply(q, calls=[call("again", "get_schedules", {})])
            body, q = s.wire("the model is asked after the interjection", o, model)
            s.check("the interjection joins the admitted Work's next request", "顺便看看明天的" in texts(body))
            reply(q, "都查好了")
            s.until("the original execution finishes", o, lambda: o.rows(
                "SELECT 1 FROM executions WHERE source=? AND state='completed'", first))
        s.equal("the interruption, the redelivery and the interjection leave one Work, completed",
                o.rows("SELECT id,status FROM work_nodes"), [(work, "completed")])
        s.equal("both inputs fed the one original execution",
                o.rows("SELECT event,execution FROM main_inputs ORDER BY event"), [(first, execution), (second, execution)])
        s.equal("the one execution ran three requests with no segment cut",
                o.rows("SELECT count(*) FROM model_requests r JOIN activations a ON a.id=r.activation WHERE a.execution=?",
                       execution), [(3,)])
        s.equal("no segment was opened", o.rows("SELECT count(*) FROM main_segments"), [(0,)])
        s.equal("each admitted call ran once", o.rows(
            "SELECT count(*) FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id"
            " WHERE i.execution=? AND o.state='confirmed'", execution), [(2,)])
        with o.svc.running():
            projected = http_json(o, "/client/v1/works/" + work, phone(o))
        s.equal("the Client sees that the Host admitted this Work, so its chat view can leave it out",
                projected.get("admission"), "host_execution")
    return {"work": work, "first": first, "second": second, "execution": execution}


# K00 2 ---------------------------------------------------------------------------------------------------------
def k00_receipt(ctx, s):
    """A control's receipt and the control input it owes the issuing Work commit together or not at all."""
    with Bench(ctx, s, "k2") as b:
        o, c = b.o, b.connector
        with b.running():
            record, parent, prompt, q = delegated(b)
            c.sent(prompt)
            b.notify(record, "req-1", request(prompt, "p1"))
            _, q, seen = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
            respond = c.take("the answer is written out")
            c.sent(respond)
            control = key(respond)
            reply(q, calls=[call("w2", "wait", {"for": [{"run": record}]})])
            s.until("the parent waits on its record", o, lambda: o.rows(ARMED, parent))
        rejected = {"kind": "control_receipt", "control": control, "outcome": "rejected"}
        # The device refuses the answer. Its receipt is written, then the owner dies before the control
        # input it owes the issuing Work commits.
        b.crash("control-receipt-written", lambda: b.notify(record, "rcpt-1", rejected, wait=False))
        s.behaviour()
        s.equal("after the crash the control has no receipt",
                o.rows("SELECT receipt FROM work_native_controls WHERE key=?", control), [(None,)])
        s.equal("after the crash the issuing Work has no control input",
                o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='control'", parent), [(0,)])
        s.equal("after the crash the issuing Work still waits", o.rows(
            "SELECT count(*) FROM work_waits WHERE work=? AND state='armed'", parent), [(1,)])
        s.equal("after the crash the event was never recorded",
                o.rows("SELECT count(*) FROM work_delegation_events WHERE work=? AND event_key='rcpt-1'", record), [(0,)])
        with b.running():
            again = b.notify(record, "rcpt-1", rejected)
            s.equal("the resent receipt is accepted as new after the rollback",
                    (again["result"]["accepted"], again["result"]["replay"]), (True, False))
            s.equal("the receipt and the control input commit together, once, under the control's original key",
                    (o.rows("SELECT json_extract(receipt,'$.outcome') FROM work_native_controls WHERE key=?", control),
                     o.rows("SELECT source_key FROM work_mail WHERE work=? AND kind='control'", parent)),
                    ([("rejected",)], [("control:" + control,)]))
            twice = b.notify(record, "rcpt-1", rejected)
            s.equal("a repeated receipt is a replay and writes no second input",
                    (twice["result"]["replay"], o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='control'", parent)),
                    (True, [(1,)]))
            body, q = s.wire("the refused control wakes the issuing Work", o, b.model)
            s.check("the refused control wakes the issuing Work that waited on its run", "rejected" in texts(body))
            reply(q, "好的")
    return {"barrier": "control-receipt-written", "control": control}


# K00 3 ---------------------------------------------------------------------------------------------------------
def k00_waiting_for_you(ctx, s):
    """A wait on a delegation that has a permission its parent has not answered is refused, never slept on."""
    with Bench(ctx, s, "k3") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        seen = b.notify(record, "req-1", request(prompt, "p1"))
        s.equal("a native request is accepted once the core commits it", seen["result"]["accepted"], True)
        s.behaviour()
        _, q, seen = b.ask(q, call("w1", "wait", {"for": [{"run": record}]}))
        refused = seen["w1"]
        s.equal("waiting on a delegation that waits for an answer is refused as run_waiting_for_you",
                (refused.get("ok"), refused.get("error")), (False, "run_waiting_for_you"))
        s.check("the refusal lists the unanswered permission", "p1" in json.dumps(refused, ensure_ascii=False))
        s.equal("no wait was registered", o.rows(
            "SELECT count(*) FROM work_waits WHERE work=? AND state IN('proposed','armed')", parent), [(0,)])
        reply(q, "好的")
    return refused


# K00 4 ---------------------------------------------------------------------------------------------------------
def k00_observe(ctx, s):
    """An observation never steers, from the model or from the Client; a session ID alone is not native."""
    with Bench(ctx, s, "k4") as b, b.running():
        o, c = b.o, b.connector
        o.human("帮我盯着终端里那个 Claude 会话")
        _, q = s.wire("the model is asked to watch", o, b.model)
        body, q, seen = b.ask(q, call("o1", "start_subtask", {"goal": "看着用户的会话", "relationship": "observe",
                                                              "executor": {"agent": "claude", "device": b.mine},
                                                              "session": "native-sess-9"}),
                              call("bare", "start_subtask", {"goal": "接着那个会话", "session": "native-sess-9"}))
        s.check("start_subtask registers an observation", "child_id" in seen["o1"])
        observed = seen["o1"]["child_id"]
        watch = c.take("the observation is written out")
        c.sent(watch)
        s.behaviour()
        s.equal("an observation is a root record with no scope",
                o.rows("SELECT w.parent,d.relationship,d.scope,d.session FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?",
                       observed), [(None, "observe", None, "native-sess-9")])
        s.equal("an observation is written out as a watch", watch["params"]["arguments"]["intent"], "watch")
        s.equal("a bare session that names no record is not read as a native ID without an agent",
                (seen["bare"].get("ok"), seen["bare"].get("error")), (False, "unknown_session"))
        before = len(c.frames())
        _, q, refused = b.ask(q, call("steer", "message_task", {"id": observed, "text": "停下", "mode": "steer"}),
                              call("say", "message_task", {"id": observed, "text": "换个做法"}),
                              call("deny", "message_task", {"id": observed, "reply_to": "q1", "answer": "deny"}))
        for name in ("steer", "say", "deny"):
            s.equal(f"an observation refuses {name} as observe_only",
                    (refused[name].get("ok"), refused[name].get("error")), (False, "observe_only"))
        status, answer = http(o, "POST", f"/client/v1/works/{observed}/inputs", phone(o),
                              {"request_id": str(uuid.uuid4()), "text": "从手机上让它停下"})
        s.equal("the Client's input to an observation is refused as observe_only",
                (status, answer.get("problem", {}).get("code")), (409, "observe_only"))
        s.equal("nothing an observation refuses becomes a control, a Main or a connector call",
                (o.rows("SELECT count(*) FROM work_native_controls WHERE work=? AND intent!='watch'", observed),
                 o.rows("SELECT count(*) FROM work_runs WHERE work=?", observed), len(c.frames())),
                ([(0,)], [(0,)], before))
        _, q, _ = b.ask(q, call("stop", "manage_task", {"action": "cancel", "id": observed}))
        stop = c.take("stopping the observation is written out")
        s.equal("stopping an observation only detaches it", stop["params"]["arguments"]["intent"], "detach")
        c.sent(stop)
        reply(q, "已停止")
    return refused


# K00 5 ---------------------------------------------------------------------------------------------------------
def k00_refs(ctx, s):
    """A closed Work takes no new ref; the collector frees owner-less objects only, never a paid reader's."""
    with Bench(ctx, s, "k5") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-1"})
        c.sent(prompt)
        b.notify(record, "p-read", {"kind": "progress", "text": "第一步：拆出接口"})
        _, q, seen = b.ask(q, call("look", "get_tasks", {"id": record}))
        s.check("get_tasks on a record reads its card and timeline", "第一步" in json.dumps(seen["look"], ensure_ascii=False))
        b.notify(record, "p-unread", {"kind": "progress", "text": "第二步：搬代码"})
        objects = dict(o.rows("SELECT event_key,object FROM work_delegation_events WHERE work=?", record))
        s.equal("each timeline object is owned by its record",
                o.rows("SELECT count(*) FROM work_protocol_refs WHERE owner=? AND kind='work'", record), [(2,)])
        s.check("an object shown to a paid request has that request's execution as a reader",
                (objects["p-read"],) in o.rows("SELECT object FROM work_protocol_refs WHERE kind='reader'"))
        s.behaviour()
        _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
        cancel = c.take("the cancel is written out")
        s.equal("cancelling a record writes out a cancel", cancel["params"]["arguments"]["intent"], "cancel")
        c.sent(cancel)
        s.equal("a cancelled record releases every ref it owned",
                o.rows("SELECT count(*) FROM work_protocol_refs WHERE owner=? AND kind='work'", record), [(0,)])
        late = b.notify(record, "p-late", {"kind": "progress", "text": "第三步：迟到的进展"})
        s.equal("a late event after close is accepted", late["result"]["accepted"], True)
        late_object = o.rows("SELECT object FROM work_delegation_events WHERE work=? AND event_key='p-late'", record)[0][0]
        s.equal("a closed Work takes no new ref", o.rows("SELECT count(*) FROM work_protocol_refs WHERE owner=?", record), [(0,)])
        # An object nobody owns is kept for a day after it was written (upstream protocol_store.py:42, :528).
        early = o.op("media", "gc")
        s.equal("within a day the collector leaves the owner-less objects",
                (early["protocol_objects_removed"], {row[0] for row in o.rows("SELECT digest FROM work_protocol_objects")}
                 >= {objects["p-unread"], late_object}), (0, True))
        with closing(sqlite3.connect(o.svc.data / "core.sqlite", timeout=10)) as db, db:
            db.execute("UPDATE work_protocol_objects SET prepared=prepared-2*86400000")
        collected = o.op("media", "gc")
        present = {row[0] for row in o.rows("SELECT digest FROM work_protocol_objects")}
        s.check("the collector freed the owner-less objects", collected.get("protocol_objects_removed", 0) >= 2)
        s.equal("the unread and the late objects are gone; the object a paid request was shown stays",
                (objects["p-unread"] in present, late_object in present, objects["p-read"] in present), (False, False, True))
        for number in range(4):
            b.notify(record, f"after-cancel-{number}", {"kind": "progress", "text": f"late {number}"})
        _, q, seen = b.ask(q, call("cancelled-page", "get_tasks", {"id": record, "view": "timeline"}))
        cancelled = seen["cancelled-page"]
        s.equal("a cancellation has a notice boundary without a settling frame",
                (cancelled["card"]["after_result"], cancelled["result"]["state"],
                 [e for e in cancelled["timeline"]["events"] if e.get("result")]),
                ({"events": 5}, "cancelled", []))
        ctx.write("cancelled-timeline.json", cancelled)
        reply(q, "已取消")
    return {"collected": collected, "kept": objects["p-read"], "freed": [objects["p-unread"], late_object]}


# The Host contract ---------------------------------------------------------------------------------------------
def contract(ctx, s):
    """start_subtask with an executor, its write-out, an answer, the turn end, a late event and #712's resume."""
    found = {}
    with Bench(ctx, s, "ct") as b, b.running():
        o, c = b.o, b.connector
        s.behaviour()
        o.human("让电脑上的 Claude 修一下登录的 bug")
        _, q = s.wire("the model is asked for the delegation", o, b.model)
        body, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "修好登录"}),
                              call("d1", "start_subtask", {"goal": "修复登录 bug", "context": "报错在 login.py",
                                                           "executor": {"agent": "claude", "device": b.mine},
                                                           "cwd": "/work/app"}))
        d1 = found["start_subtask"] = seen["d1"]
        s.equal("start_subtask with an executor registers a delegation record that is dispatching",
                (d1.get("ok", True), d1.get("status"), d1.get("relationship")), (True, "dispatching", "delegate"))
        record, parent = d1["child_id"], d1["parent_work_id"]
        s.equal("a delegation omitting scope is fixed at full access", d1.get("scope"), FULL_ACCESS)
        prompt = c.take("the prompt is written out")
        args = found["write_out"] = prompt["params"]["arguments"]
        s.equal("the write-out reaches the plugin holding the device as agent_control with the executor facts",
                (prompt["params"]["name"], args["intent"], args["delegation"], args["device_id"], args["agent"],
                 args["cwd"], args["scope"], args.get("session"), args.get("fork")),
                ("agent_control", "prompt", record, b.mine, "claude", "/work/app", FULL_ACCESS, None, False))
        s.check("the prompt carries the goal and its context", "修复登录 bug" in args["text"] and "login.py" in args["text"])
        s.check("the model had its answer while the write-out still waited on the connector",
                o.rows("SELECT state FROM work_native_controls WHERE key=?", args["key"]) in ([("pending",)], [("writing",)]))
        c.sent(prompt)
        s.equal("no Main ever runs for a delegation record", o.rows("SELECT count(*) FROM work_runs WHERE work=?", record), [(0,)])
        b.notify(record, "req-1", request(prompt, "p1"))
        s.equal("the record waits on its parent", o.rows("SELECT state FROM work_delegations WHERE work=?", record),
                [("waiting_parent",)])
        body, q, seen = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow", "text": "可以运行"}))
        s.check("the request card reaches the parent's next request", "Bash" in texts(body))
        s.equal("an answer is queued with nothing else left to answer",
                (seen["a1"].get("ok", True), seen["a1"].get("remaining")), (True, []))
        respond = c.take("the answer is written out")
        s.equal("the answer is written out as a respond control for that request",
                tuple(respond["params"]["arguments"][k] for k in ("intent", "permission_id", "answer")), ("respond", "p1", "allow"))
        c.sent(respond)
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        s.equal("a submitted answer settles the request and writes no control input",
                (o.rows("SELECT answer_state FROM work_delegation_requests WHERE work=? AND permission='p1'", record),
                 o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='control'", parent)), ([("answered",)], [(0,)]))
        reply(q, calls=[call("w4", "wait", {"for": [{"run": record}]})])
        s.until("the parent waits on its record", o, lambda: o.rows(ARMED, parent))
        b.notify(record, "progress-1", {"kind": "progress", "text": "正在改 login.py"})
        s.equal("progress only enters the timeline: the parent keeps waiting", o.rows(
            "SELECT count(*) FROM work_waits WHERE work=? AND state='armed'", parent), [(1,)])
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了", "session_id": "native-ct"})
        s.equal("the record completes when its run ends with nothing unanswered",
                o.rows("SELECT w.status,w.summary,d.state FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?",
                       record), [("completed", "登录修好了", "completed")])
        body, q = s.wire("the result wakes the parent", o, b.model)
        s.check("the result wakes the waiting parent", "登录修好了" in texts(body))
        def read_page(q, name, cursor=None):
            args = {"id": record, "view": "timeline", "limit": 4}
            if cursor is not None:
                args["cursor"] = cursor
            _, q, seen = b.ask(q, call(name, "get_tasks", args))
            return q, seen[name]

        q, fresh = read_page(q, "current-turn")
        s.equal("the first read marks the settling frame and counts no activity after it",
                (fresh["card"]["after_result"], fresh.get("result"),
                 [e["event_key"] for e in fresh["timeline"]["events"] if e.get("result")]),
                ({"events": 0}, None, ["end-1"]))
        replay = b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了", "session_id": "native-ct"})
        found["late"] = b.notify(record, "late-1", {"kind": "progress", "text": "又看了一眼"})["result"]
        s.equal("a repeated turn end is a replay; a late event is kept apart and delivers nothing",
                (replay["result"]["replay"], o.rows("SELECT late FROM work_delegation_events WHERE work=? AND event_key='late-1'", record),
                 o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='child_terminal'", parent)), (True, [(1,)], [(1,)]))
        for number in range(2, 9):
            b.notify(record, f"late-{number}", {"kind": "progress", "text": f"late update {number}"})
        q, paged = read_page(q, "later-page")
        s.equal("later activity cannot rebadge a progress event as the terminal result",
                (paged["card"]["after_result"], paged["result"]["text"],
                 [e["event_key"] for e in paged["timeline"]["events"] if e.get("result")]),
                ({"events": 8}, "登录修好了", []))
        q, middle = read_page(q, "middle-page", paged["timeline"]["next_cursor"])
        q, oldest = read_page(q, "original-page", middle["timeline"]["next_cursor"])
        events = [event for page in (paged, middle, oldest) for event in page["timeline"]["events"]]
        s.equal("the original result is marked once across all three pages",
                ([e["event_key"] for e in events if e.get("result")], len(set(e["event_key"] for e in events))),
                (["end-1"], len(events)))
        s.equal("eight late updates still produce one parent result",
                o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='child_terminal'", parent), [(1,)])
        s.equal("a late event never reopens the record", o.rows("SELECT status FROM work_nodes WHERE id=?", record), [("completed",)])
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "登录修好了"})])
        s.until("the parent finishes", o, lambda: o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        # #712: a later Work resumes the record; the resumed run's result belongs to it.
        follow = o.human("再让它补个测试")
        _, q = s.wire("the model is asked to resume", o, b.model)
        body, q, seen = b.ask(q, call("start2", "manage_task", {"action": "start", "goal": "补测试"}),
                              call("r1", "manage_task", {"action": "resume", "id": record, "text": "补一个登录测试"}))
        s.check("the resume is accepted", seen["r1"].get("ok", True))
        resumed = c.take("the resume is written out")
        s.equal("the resume continues the record's session as a new prompt",
                (resumed["params"]["arguments"]["intent"], resumed["params"]["arguments"]["delegation"]), ("prompt", record))
        c.sent(resumed)
        resumer = o.rows("SELECT work_id FROM executions WHERE source=?", follow)[0][0]
        s.equal("the record now belongs to the resumer, its original parent being finished",
                o.rows("SELECT parent FROM work_nodes WHERE id=?", record), [(resumer,)])
        reply(q, calls=[call("w5", "wait", {"for": [{"run": record}]})])
        s.until("the resumer waits on the record", o, lambda: o.rows(ARMED, resumer))
        b.notify(record, "end-2", {"kind": "turn_end", "control": key(resumed), "text": "测试补好了"})
        body, q = s.wire("the resumed result wakes the resumer", o, b.model)
        s.check("the resumed run's result goes to the resumer", "测试补好了" in texts(body))
        s.equal("the finished original parent receives nothing more", o.rows(
            "SELECT count(*) FROM work_mail WHERE work=? AND kind='child_terminal'", parent), [(1,)])
        q, again = read_page(q, "resumed-page")
        s.equal("a resumed result replaces the prior boundary",
                (again["card"]["after_result"], [e["event_key"] for e in again["timeline"]["events"] if e.get("result")]),
                ({"events": 0}, ["end-2"]))
        found["result_boundary"] = {"initial": fresh, "later": paged, "original": oldest, "resumed": again}
        reply(q, calls=[call("finish2", "manage_task", {"action": "finish", "result": "测试补好了"})])
        s.until("the resumer finishes", o, lambda: o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", resumer))
    return found


# B1: the write-out of a control ----------------------------------------------------------------------------------
def write_out_crash(ctx, s):
    """The owner dies after the plugin took a control and before the core heard back: on restart the core reads
    the device journal by the control's key, as EXT-012's get(operation_id) gives it, settles the control under
    that key from the stored receipt, and sends it no second time."""
    with Bench(ctx, s, "b1a") as b:
        o, c = b.o, b.connector
        with b.killed():
            record, parent, prompt, q = delegated(b)
        s.behaviour()
        with b.running():
            asked = c.take("the restarted owner settles the control it lost track of")
            s.equal("the restarted owner reads the original journal by the control's key instead of sending it again",
                    (intent(asked), asked["params"]["arguments"].get("operation_id")), ("get", key(prompt)))
            c.answer(asked, journal("running", pending=True, admitted=True, session_id="native-b1", execution_id="turn-b1"))
            s.until("the journal's status settles the control", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE key=? AND state='settled'", key(prompt)))
            s.equal("the stored receipt settles the control under its original key and the record owns its session",
                    (o.rows("SELECT json_extract(receipt,'$.status') FROM work_native_controls WHERE key=?", key(prompt)),
                     o.rows("SELECT state,session FROM work_delegations WHERE work=?", record)),
                    ([("running",)], [("running", "native-b1")]))
            s.equal("the plugin received the prompt once under its key",
                    (len(c.keyed(key(prompt), "prompt")), o.rows("SELECT attempts FROM work_native_controls WHERE key=?", key(prompt))),
                    (1, [(1,)]))
    return {"control": key(prompt), "query": asked["params"]["arguments"]}


def write_out_unknown(ctx, s):
    """A journal that does not know the control, a refused read and a lost answer keep the control unknown: it is
    never resent and never failed, later controls of the record still go, and it is read again until a status
    settles it under its original key."""
    with Bench(ctx, s, "r2b1") as b:
        o, c = b.o, b.connector
        with b.killed():
            record, parent, prompt, q = delegated(b)
        s.behaviour()
        with b.running():
            def reads(n):
                found = [f for f in c.frames() if intent(f) != "prompt" and key(f) == key(prompt)]
                return found[n] if len(found) > n else None
            first = s.until("the restarted owner reads the journal", o, lambda: reads(0))
            s.equal("the first read asks the journal by the original key", (intent(first), key(first)), ("get", key(prompt)))
            c.answer(first, journal("not_found"))
            s.until("not_found leaves the control unknown", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE key=? AND state='unknown'", key(prompt)))
            user_token, input_key = phone(o), str(uuid.uuid4())
            status, answer = http(o, "POST", f"/client/v1/works/{record}/inputs", user_token,
                                  {"request_id": input_key, "text": "顺便把日志也看一下"})
            s.equal("the Client's input to the record is queued", status, 200)
            saved = http_json(o, "/client/v1/requests/" + input_key, user_token)
            s.equal("accepted Work input has a completed command receipt",
                    (saved["operation_kind"], saved["status"], saved["target"]),
                    ("client.work_input", "succeeded", record))
            later = s.until("a later control of the same record is written out", o,
                            lambda: [f for f in c.frames() if intent(f) == "queue"])[0]
            s.equal("an unknown control does not hold back the record's later controls",
                    later["params"]["arguments"].get("text"), "顺便把日志也看一下")
            c.sent(later)
            second = s.until("the unknown control is read again", o, lambda: reads(1))
            s.equal("the second read asks the same key under a fresh call",
                    (intent(second), second["params"]["handle"] != first["params"]["handle"]), ("get", True))
            c.answer(second, error="connection_unavailable")
            third = s.until("a refused read leaves it to be read again", o, lambda: reads(2))
            s.equal("the third read asks the same key", intent(third), "get")
            c.answer(third, journal("running", pending=True, admitted=True, session_id="native-r2b1"))
            s.until("the status settles the control", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE key=? AND state='settled'", key(prompt)))
            s.equal("the control was sent once, never failed, and its record runs on the session the journal names",
                    (len(c.keyed(key(prompt), "prompt")), o.rows("SELECT attempts FROM work_native_controls WHERE key=?", key(prompt)),
                     o.rows("SELECT w.status,d.state,d.session FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?", record)),
                    (1, [(1,)], [("active", "running", "native-r2b1")]))
    return {"control": key(prompt), "reads": [first["params"]["arguments"], second["params"]["arguments"]]}


def write_out_refused(ctx, s):
    """A plugin that answers {ok:false} did not write the control: the core records the refusal and tells the
    issuing Work, in one transaction."""
    with Bench(ctx, s, "b1b") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        s.behaviour()
        c.answer(prompt, error="device_offline")
        s.until("the plugin's answer settles the control", o, lambda: o.rows(
            "SELECT 1 FROM work_native_controls WHERE key=? AND state NOT IN('pending','writing')", key(prompt)))
        s.equal("a business refusal is a refused control, never a sent one",
                o.rows("SELECT state,json_extract(receipt,'$.error') FROM work_native_controls WHERE key=?", key(prompt)),
                [("refused", "device_offline")])
        s.equal("the issuing Work is told, under the control's key",
                o.rows("SELECT source_key,json_extract(body,'$.outcome') FROM work_mail WHERE work=? AND kind='control'", parent),
                [("control:" + key(prompt), "refused")])
        reply(q, "好的")
    return {"control": key(prompt)}


# B2 ------------------------------------------------------------------------------------------------------------
def write_out_authorization(ctx, s):
    """A control queued while the device was the requester's is not written once the device is revoked."""
    with Bench(ctx, s, "b2") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        _, q, seen = b.ask(q, call("more", "message_task", {"id": record, "text": "顺便把日志也看一下"}))
        queued = seen["more"].get("control")
        s.check("the second control is queued behind the first", queued is not None)
        token = phone(o)
        status, _ = http(o, "DELETE", "/client/v1/devices/" + b.mine, token)
        s.equal("the owner revokes the computer", status, 200)
        s.behaviour()
        c.answer(prompt, {"accepted": True})
        s.until("the queued control is decided", o, lambda: c.keyed(queued) or o.rows(
            "SELECT 1 FROM work_native_controls WHERE key=? AND state NOT IN('pending','writing')", queued))
        s.equal("a control whose device was revoked after it was queued never reaches the plugin",
                (len(c.keyed(queued)), o.rows("SELECT state,json_extract(receipt,'$.error') FROM work_native_controls WHERE key=?", queued)),
                (0, [("refused", "device_not_authorized")]))
        reply(q, "好的")
    return {"control": queued}


# B3 ------------------------------------------------------------------------------------------------------------
def wait_ownership(ctx, s):
    """A Work that does not own a delegation learns nothing about its requests from a wait on it."""
    with Bench(ctx, s, "b3") as b, b.running():
        o, c = b.o, b.connector
        o.human("让电脑上的 Claude 修一下登录的 bug，再开个子任务旁观")
        _, q = s.wire("the model is asked", o, b.model)
        reply(q, calls=[call("start", "manage_task", {"action": "start", "goal": "修好登录"}),
                        call("d1", "start_subtask", {"goal": "修复登录 bug", "executor": {"agent": "claude", "device": b.mine}}),
                        call("side", "start_subtask", {"goal": "旁观的子任务"})])
        # The parent's next request carries the batch's results; the sibling's first request does not.
        asked = [s.wire("the parent and its sibling Work are asked", o, b.model) for _ in range(2)]
        mine = [(body, q) for body, q in asked if results(body, {"d1"})]
        side = [(body, q) for body, q in asked if not results(body, {"d1"})]
        s.check("the parent and its sibling Work are both asked", len(mine) == 1 and len(side) == 1)
        seen = results(mine[0][0], {"d1", "side"})
        record = seen["d1"].get("child_id")
        s.check("a delegation record and a sibling Work start", record is not None and "child_id" in seen["side"])
        prompt = c.take("the prompt is written out")
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1", tool="SecretTool"))
        q = side[0][1]
        s.behaviour()
        _, q, seen = b.ask(q, call("peek", "wait", {"for": [{"run": record}]}))
        peek = json.dumps(seen["peek"], ensure_ascii=False)
        s.equal("a wait on a run this Work does not own is refused as not owned",
                (seen["peek"].get("ok"), "run_waiting_for_you" in peek), (False, False))
        s.check("the refusal names no permission, tool or time of a run it does not own",
                "p1" not in peek and "SecretTool" not in peek)
        reply(q, "好的")
    return seen["peek"]


# B4 ------------------------------------------------------------------------------------------------------------
def wait_window(ctx, s):
    """A permission that arrives after the wait is proposed and before it is armed still wakes the parent."""
    with Bench(ctx, s, "b4", tools=("probe",)) as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        # The wait is proposed by the first call; the probe holds the batch open until the case answers it.
        reply(q, calls=[call("w1", "wait", {"for": [{"run": record}]}), call("hold", "probe", {})])
        held = c.take("the probe holds the batch", name="probe")
        s.until("the wait is proposed", o, lambda: o.rows("SELECT 1 FROM work_waits WHERE work=? AND state='proposed'", parent))
        s.behaviour()
        b.notify(record, "req-1", request(prompt, "p1"))
        s.equal("the permission came while the wait was proposed, not yet armed",
                o.rows("SELECT state FROM work_waits WHERE work=?", parent), [("proposed",)])
        c.answer(held, {"done": True})
        body, q = s.wire("the parent is woken by the permission that came before its wait armed", o, b.model, timeout=8)
        s.check("the woken parent sees the request", "Bash" in texts(body))
        s.equal("the wait that armed after the permission woke", o.rows(
            "SELECT state FROM work_waits WHERE work=?", parent), [("woke",)])
        reply(q, "好的")
    return {"record": record}


# B5 ------------------------------------------------------------------------------------------------------------
def completion_blocked(ctx, s):
    """A turn end that arrives before the last answer's receipt completes the record when that receipt comes."""
    with Bench(ctx, s, "b5a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        _, q, _ = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
        respond = c.take("the answer is written out")
        c.sent(respond)
        s.behaviour()
        end = {"kind": "turn_end", "control": key(prompt), "text": "登录修好了"}
        b.notify(record, "end-1", end)
        s.equal("a turn end with an answer still in flight does not finish the record",
                o.rows("SELECT status FROM work_nodes WHERE id=?", record), [("active",)])
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        s.equal("the receipt that removes the last blocker completes the record with the turn's own result",
                o.rows("SELECT w.status,w.summary,d.state FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?",
                       record), [("completed", "登录修好了", "completed")])
        b.notify(record, "end-1", end)
        s.equal("the result reaches the parent once, a replayed turn end included", o.rows(
            "SELECT count(*) FROM work_mail WHERE work=? AND kind='child_terminal'", parent), [(1,)])
        reply(q, "好的")
    return {"record": record}


def completion_deferred(ctx, s):
    """#712: a Work that stops its delegation and finishes completes only after the delegation's native turn ends, with
    the finish it already accepted and no further model request. A result that came back instead is read first
    (#924): tests/harness/delegation_results.py."""
    with Bench(ctx, s, "b5b") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        s.behaviour()
        reply(q, calls=[call("cancel", "manage_task", {"action": "cancel", "id": record, "text": "不需要了"}),
                        call("finish", "manage_task", {"action": "finish", "result": "交给 Claude 了"})])
        c.sent(c.take("the cancel is written out"))
        s.until("the parent's run ends", o, lambda: o.rows(
            "SELECT 1 FROM executions x JOIN work_runs r ON r.execution=x.id WHERE r.work=? AND x.state='completed'", parent))
        s.equal("the parent's finish waits for the delegation it still owns",
                o.rows("SELECT status FROM work_nodes WHERE id=?", parent), [("active",)])
        paid = o.rows("SELECT count(*) FROM model_requests")
        b.notify(record, "end-1", {"kind": "cancelled", "control": key(prompt), "text": "停下了"})
        s.until("the delegation's end completes the parent", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        s.equal("the parent completes with the finish it accepted", o.rows("SELECT summary FROM work_nodes WHERE id=?", parent),
                [("交给 Claude 了",)])
        s.equal("completing the accepted finish buys no model request", o.rows("SELECT count(*) FROM model_requests"), paid)
    return {"record": record}


# B6 ------------------------------------------------------------------------------------------------------------
def turns(ctx, s):
    """A native event belongs to the turn its control opened: an old turn's end never closes a resumed one."""
    with Bench(ctx, s, "b6") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "done-1", {"kind": "completed", "control": key(prompt), "text": "第一轮完成", "session_id": "native-b6"})
        s.until("the first turn completes the record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", record))
        _, q, _ = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "再来一轮"}))
        resumed = c.take("the resume is written out")
        c.sent(resumed)
        s.behaviour()
        b.notify(record, "old-end", {"kind": "turn_end", "control": key(prompt), "text": "旧回合的总结"})
        s.equal("the first turn's late end leaves the resumed turn running",
                o.rows("SELECT status FROM work_nodes WHERE id=?", record), [("active",)])
        b.notify(record, "bare-end", {"kind": "turn_end", "text": "不知道是哪一轮的总结"})
        s.equal("an end that names no turn only enters the timeline: the resumed turn keeps running",
                (o.rows("SELECT status FROM work_nodes WHERE id=?", record),
                 o.rows("SELECT count(*) FROM work_delegation_events WHERE work=? AND event_key='bare-end'", record)),
                ([("active",)], [(1,)]))
        s.equal("the old turn's end is kept apart as late and delivers nothing",
                (o.rows("SELECT late FROM work_delegation_events WHERE work=? AND event_key='old-end'", record),
                 o.rows("SELECT count(*) FROM work_mail WHERE work=? AND kind='child_terminal' AND body='旧回合的总结'", parent)),
                ([(1,)], [(0,)]))
        b.notify(record, "new-end", {"kind": "turn_end", "control": key(resumed), "text": "第二轮完成"})
        s.equal("the resumed turn's own end completes it",
                o.rows("SELECT status,summary FROM work_nodes WHERE id=?", record), [("completed", "第二轮完成")])
        reply(q, "好的")
    return {"record": record}


# B7 ------------------------------------------------------------------------------------------------------------
def new_session(ctx, s):
    """A new native session is owned once the device reports it, and only one record may own it."""
    with Bench(ctx, s, "b7a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(prompt), "outcome": "accepted",
                                    "session": "native-new-1"})
        s.equal("the record owns the session the device created for it",
                o.rows("SELECT session FROM work_delegations WHERE work=?", record), [("native-new-1",)])
        _, q, seen = b.ask(q, call("d2", "start_subtask", {"goal": "也来改", "session": "native-new-1",
                                                           "executor": {"agent": "claude", "device": b.mine}}))
        s.equal("a second owner of that session is refused with the current owner",
                (seen["d2"].get("ok"), seen["d2"].get("error"), seen["d2"].get("owner")), (False, "conflict", record))
        reply(q, "好的")
    return {"record": record}


def fork(ctx, s):
    """A fork sends fork only when it creates its session, owns the session the device reports, and never
    owns the session it forked from."""
    with Bench(ctx, s, "b7b") as b, b.running():
        c = b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-src", "fork": True})
        c.sent(prompt)
        s.behaviour()
        first = prompt["params"]["arguments"]
        s.equal("the creating prompt forks from the source session and names no session of its own",
                (first.get("fork"), first.get("fork_from"), first.get("session")), (True, "native-src", None))
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(prompt), "outcome": "accepted",
                                    "session": "native-fork-1"})
        _, q, seen = b.ask(q, call("more", "message_task", {"id": record, "text": "再加一个测试"}),
                           call("d2", "start_subtask", {"goal": "原会话的另一件事", "session": "native-src",
                                                        "executor": {"agent": "claude", "device": b.mine}}))
        s.check("the session forked from stays free for another record", seen["d2"].get("ok", True) is not False)
        later = c.take("the next control of the fork is written out")
        while later["params"]["arguments"]["delegation"] != record:
            c.sent(later)
            later = c.take("the next control of the fork is written out")
        s.equal("a later control goes to the forked session and forks nothing",
                (later["params"]["arguments"].get("session"), later["params"]["arguments"].get("fork")), ("native-fork-1", False))
        reply(q, "好的")
    return {"record": record}


# B8 ------------------------------------------------------------------------------------------------------------
def observed_turn_end(ctx, s):
    """An observation that asked for turn ends tells its original conversation, and steers nothing."""
    with Bench(ctx, s, "b8") as b, b.running():
        o, c = b.o, b.connector
        o.human("盯着终端里那个 Claude 会话，回合结束告诉我")
        _, q = s.wire("the model is asked to watch", o, b.model)
        _, q, seen = b.ask(q, call("o1", "start_subtask", {"goal": "看着用户的会话", "relationship": "observe",
                                                           "executor": {"agent": "claude", "device": b.mine},
                                                           "session": "native-sess-8", "notify_turn_end": True}))
        observed = seen["o1"].get("child_id")
        watch = c.take("the observation is written out")
        c.sent(watch)
        reply(q, "好的，我盯着")
        s.behaviour()
        b.notify(observed, "turn-1", {"kind": "turn_end", "control": key(watch), "text": "终端里的回合结束了"})
        body, q = s.wire("the observed turn end reaches the original conversation", o, b.model, timeout=8)
        s.check("one ordinary Main in the original conversation tells the user", "终端里的回合结束了" in texts(body))
        s.equal("the observation keeps watching and nothing was sent to the observed session",
                (o.rows("SELECT status FROM work_nodes WHERE id=?", observed), len(c.frames())), ([("active",)], 1))
        reply(q, "终端那边的回合结束了")
    return {"observation": observed}


# B9 ------------------------------------------------------------------------------------------------------------
def cascade_cancel(ctx, s):
    """Cancelling a Work cancels its delegation on the device; the session stays owned until the device says so."""
    with Bench(ctx, s, "b9a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-c"})
        c.sent(prompt)
        reply(q, calls=[call("stop", "manage_task", {"action": "cancel"})])
        s.until("the parent's own cancel is accepted", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='cancelled'", parent))
        s.behaviour()
        cancel = c.take("cancelling the parent writes out the delegation's cancel")
        s.equal("the parent's cancel reaches the delegation's device as a cancel",
                (cancel["params"]["arguments"]["intent"], cancel["params"]["arguments"]["delegation"]), ("cancel", record))
        c.sent(cancel)
        o.human("换个任务，也用那个会话")
        _, q = s.wire("the model is asked for another delegation", o, b.model)
        args = {"goal": "另一件事", "session": "native-sess-c", "executor": {"agent": "claude", "device": b.mine}}
        _, q, seen = b.ask(q, call("start2", "manage_task", {"action": "start", "goal": "另一件事"}), call("d2", "start_subtask", args))
        s.equal("before the device confirms the cancel the session keeps its owner",
                (seen["d2"].get("error"), seen["d2"].get("owner")), ("conflict", record))
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "cancelled"})
        _, q, seen = b.ask(q, call("d3", "start_subtask", args))
        s.check("once the device confirms the cancel the session is free", seen["d3"].get("ok", True) is not False)
        reply(q, "好的")
    return {"record": record}


def refused_cancel(ctx, s):
    """A cancel the device refuses leaves the session with its owner."""
    with Bench(ctx, s, "b9b") as b, b.running():
        c = b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r"})
        c.sent(prompt)
        s.behaviour()
        _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
        cancel = c.take("the cancel is written out")
        c.sent(cancel)
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "rejected"})
        _, q, seen = b.ask(q, call("d2", "start_subtask", {"goal": "也来改", "session": "native-sess-r",
                                                           "executor": {"agent": "claude", "device": b.mine}}))
        s.equal("a session whose cancel the device refused still has its owner",
                (seen["d2"].get("ok"), seen["d2"].get("error"), seen["d2"].get("owner")), (False, "conflict", record))
        reply(q, "好的")
    return {"record": record}


# B10 -----------------------------------------------------------------------------------------------------------
def resumable_history(ctx, s):
    """A record that can still be resumed keeps its timeline when its root closes after it; a resumer reads it."""
    with Bench(ctx, s, "b10") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "p-unread", {"kind": "progress", "text": "没人读过的进展"})
        unread = o.rows("SELECT object FROM work_delegation_events WHERE work=? AND event_key='p-unread'", record)[0][0]
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了", "session_id": "native-b10"})
        # The parent reads its record's end, which shows it no timeline object, then finishes.
        body, q, _ = b.ask(q, call("idle", "get_schedules", {}))
        s.check("the parent reads its record's end", "登录修好了" in texts(body))
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "登录修好了"})])
        s.until("the root completes after its record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        s.behaviour()
        o.op("media", "gc")
        s.equal("the completed record keeps its unread timeline object after its root closed",
                o.rows("SELECT count(*) FROM work_protocol_objects WHERE digest=?", unread), [(1,)])
        o.human("让它接着补测试")
        _, q = s.wire("the model is asked to resume", o, b.model)
        _, q, seen = b.ask(q, call("start2", "manage_task", {"action": "start", "goal": "补测试"}),
                           call("r1", "manage_task", {"action": "resume", "id": record, "text": "补测试"}),
                           call("look", "get_tasks", {"id": record}))
        s.check("the resumer reads the history the record had before", "没人读过的进展" in json.dumps(seen["look"], ensure_ascii=False))
        reply(q, "好的")
    return {"kept": unread}


# B11 and S2 ----------------------------------------------------------------------------------------------------
# The device receipt a native prompt gets once the device admits it (the connector's Codex driver).
ADMITTED = '{"session_id":"sess-4","execution_id":"turn-6","status":"running","pending":true,"admitted":true}'
DETACHED = '{"admitted":true,"detached":true,"pending":false,"status":"detached"}'


def v4_source(path, revision, *, executor, events_columns):
    """v4 data as its pinned producer writes it: actions from its list (watch, prompt, steer, queue, respond,
    cancel, detach), executor facts as subtasks.py records them, a takeover only as a relationship, and each
    operation's result as the device receipt the connector returns. A watcher that watched a session and then
    detached from it, with no executor facts, never owned it."""
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"""
            CREATE TABLE alembic_version(version_num TEXT);
            INSERT INTO alembic_version VALUES('{revision}');
            CREATE TABLE runtime_work(id TEXT PRIMARY KEY, parent_work_id TEXT, generation INTEGER, state TEXT, reason TEXT);
            CREATE TABLE runtime_subagents(work_id TEXT PRIMARY KEY, archived_at REAL{", executor_json TEXT" if executor else ""});
            CREATE TABLE runtime_protocol_refs(work_id TEXT, sha256 TEXT, PRIMARY KEY(work_id, sha256));
            CREATE TABLE external_agent_instances(id TEXT PRIMARY KEY, device_id TEXT, local_id TEXT);
            CREATE TABLE external_agent_operations(id TEXT PRIMARY KEY, instance_id TEXT, session_id TEXT, work_id TEXT,
                action TEXT, run_id TEXT, result_json TEXT, created_at TEXT, detached_at TEXT);
            CREATE TABLE external_agent_events(id INTEGER PRIMARY KEY, device_id TEXT, event_id TEXT, operation_id TEXT,
                kind TEXT, payload_json TEXT{", instance_id TEXT, native_session_id TEXT" if events_columns else ""});
            INSERT INTO runtime_work VALUES('root-done',NULL,1,'completed',NULL),('root-cancel',NULL,1,'cancelled',NULL),
                ('root-failed',NULL,1,'failed','provider_error'),('root-odd',NULL,1,'interrupted',NULL),
                ('worker-done','root-failed',1,'completed',NULL),('delegated','root-failed',1,'running',NULL),
                ('unsure','root-failed',1,'waiting_external',NULL),('old-owner','root-failed',1,'cancelled',NULL),
                ('new-owner','root-failed',1,'running',NULL),('gone-owner','root-failed',1,'cancelled',NULL),
                ('taker','root-failed',1,'running',NULL),('done-owner','root-failed',1,'completed',NULL),
                ('orig5','root-failed',1,'interrupted',NULL),('take5','root-failed',1,'running',NULL),
                ('watcher','root-failed',1,'running',NULL);
            INSERT INTO runtime_protocol_refs VALUES('root-done','a'),('root-cancel','b'),('root-failed','c'),('worker-done','d');
            INSERT INTO external_agent_instances VALUES('inst-1','dev-1','local-1');
            INSERT INTO external_agent_operations VALUES
                ('op-1','inst-1','sess-1','delegated','prompt','run-1',NULL,'2026-11-20T00:00:01Z',NULL),
                ('op-1b','inst-1','sess-1','delegated','respond',NULL,'{{"status":"rejected"}}','2026-11-20T00:00:05Z',NULL),
                ('op-2','inst-1','sess-2','unsure','prompt','run-2','{{"status":"unknown"}}','2026-11-20T00:00:02Z',NULL),
                ('op-3','inst-1','sess-3','old-owner','prompt','run-3',NULL,'2026-11-20T00:00:03Z',NULL),
                ('op-4','inst-1','sess-3','new-owner','prompt','run-4',NULL,'2026-11-20T00:00:04Z',NULL),
                ('op-5','inst-1','sess-4','gone-owner','prompt','run-5',NULL,'2026-11-20T00:00:06Z',NULL),
                ('op-6','inst-1','sess-4','taker','prompt','run-6','{ADMITTED}','2026-11-20T00:00:07Z',NULL),
                ('op-7','inst-1','sess-6','done-owner','prompt','run-7','{{"status":"completed"}}','2026-11-20T00:00:08Z',NULL),
                ('op-8','inst-1','sess-5','orig5','prompt','run-8',NULL,'2026-11-20T00:00:09Z',NULL),
                ('op-9','inst-1','sess-5','take5','prompt','run-9',NULL,'2026-11-20T00:00:10Z',NULL),
                ('op-10','inst-1','sess-7','watcher','watch','run-10',NULL,'2026-11-20T00:00:11Z',NULL),
                ('op-11','inst-1','sess-7','watcher','detach',NULL,'{DETACHED}','2026-11-20T00:00:12Z','2026-11-20T00:00:12Z');
        """)
        facts = {"worker-done": None, "watcher": None,
                 "delegated": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "delegate", "session_id": "sess-1"},
                 "unsure": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "delegate", "session_id": "sess-2"},
                 "old-owner": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "delegate", "session_id": "sess-3"},
                 "new-owner": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "takeover", "session_id": "sess-3"},
                 "gone-owner": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "delegate", "session_id": "sess-4"},
                 "taker": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "takeover", "session_id": "sess-4"},
                 "done-owner": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "delegate", "session_id": "sess-6"},
                 "orig5": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "delegate", "session_id": "sess-5"},
                 "take5": {"device_id": "dev-1", "instance_id": "inst-1", "relationship": "takeover", "session_id": "sess-5"}}
        for work, fact in facts.items():
            db.execute("INSERT INTO runtime_subagents VALUES(?,?" + (",?" if executor else "") + ")",
                       (work, None) + ((json.dumps(fact) if fact else None,) if executor else ()))
        payload = json.dumps({"instance_id": "local-1", "session_id": "native-7"})
        if events_columns:
            db.execute("INSERT INTO external_agent_events VALUES(1,'dev-1','e1','op-1','turn_end',?,'inst-1','native-7')", (payload,))
        else:
            db.execute("INSERT INTO external_agent_events VALUES(1,'dev-1','e1','op-1','turn_end',?)", (payload,))
        db.commit()


def legacy(ctx, s):
    """Old v4 Work data decodes by the revision it was written under; a session keeps the owner it can prove."""
    o = Owner(ctx, "b11", 63)
    s.watch(o)
    s.behaviour()
    decoded = {}
    for revision, executor, columns in (("0156", False, False), ("0158", False, False), ("0159", True, True)):
        path = ctx.working / f"v4-{revision}.sqlite"
        v4_source(path, revision, executor=executor, events_columns=columns)
        decoded[revision] = o.svc.command("inspect-work", "--source", str(path))
    refs = {r: sorted((x["work"], x["object"]) for x in d["protocol_refs"]) for r, d in decoded.items()}
    s.equal("0156 data is read under 0158's rule: a completed non-worker and a cancelled Work hold no refs",
            refs["0156"], [("root-failed", "c"), ("worker-done", "d")])
    s.equal("0158 data keeps the refs it stored", refs["0158"],
            [("root-cancel", "b"), ("root-done", "a"), ("root-failed", "c"), ("worker-done", "d")])
    s.equal("before 0159 every worker is Yuki's own",
            [d["executor"] for d in decoded["0158"]["works"] if d["id"] == "delegated"], [None])
    s.equal("from 0159 a worker keeps the native agent that ran it",
            [d["executor"]["relationship"] for d in decoded["0159"]["works"] if d["id"] == "delegated"], ["delegate"])
    s.equal("an event's session is read from its payload before 0159 and from its columns after",
            [decoded[r]["events"][0]["native_session"] for r in ("0158", "0159")], ["native-7", "native-7"])
    s.equal("a state v4 never named stays unknown, never failed",
            [w["state"] for w in decoded["0159"]["works"] if w["id"] == "root-odd"], ["unknown"])
    s.equal("an operation whose outcome is unknown stays unknown, never failed",
            [x["outcome"] for x in decoded["0159"]["operations"] if x["id"] == "op-2"], ["unknown"])
    # A live delegation or takeover owns its session, whatever its last operation's outcome; a closed
    # record owns none; an unconfirmed takeover never displaces a live owner, a confirmed one does.
    s.equal("before 0159 a watch and its detach never make the watcher an owner",
            [x["session"] for x in decoded["0158"]["native_sessions"] if x["owner"] == "watcher"], [])
    s.equal("a native session belongs to the owner its owning operation, relationship and device facts prove",
            decoded["0159"]["native_sessions"],
            [{"session": "sess-1", "owner": "delegated", "proven_takeover": False},
             {"session": "sess-2", "owner": "unsure", "proven_takeover": False},
             {"session": "sess-3", "owner": "new-owner", "proven_takeover": False},
             {"session": "sess-4", "owner": "taker", "proven_takeover": True},
             {"session": "sess-5", "owner": "orig5", "proven_takeover": False}])
    later = ctx.working / "v4-0172.sqlite"
    with closing(sqlite3.connect(later)) as db:
        db.executescript("CREATE TABLE alembic_version(version_num TEXT); INSERT INTO alembic_version VALUES('0172');")
    s.check("a revision after A1's 0171 is refused", "0172" in o.svc.command("inspect-work", "--source", str(later), accepted=False))
    return decoded


def inspect_without_data(ctx, s):
    """inspect-work reads only its source: it needs no data directory."""
    path = ctx.working / "v4-s2.sqlite"
    v4_source(path, "0159", executor=True, events_columns=True)
    s.behaviour()
    ran = subprocess.run([str(cargo_binary(ctx.root, profile="ci")), "inspect-work", "--source", str(path)], capture_output=True, text=True, timeout=20)
    s.equal("inspect-work runs with no --data", (ran.returncode, ran.stderr), (0, ""))
    s.equal("and reads its source", json.loads(ran.stdout or "{}").get("revision"), "0159")


# B12 -----------------------------------------------------------------------------------------------------------
def legacy_work_id(ctx, s):
    """The Host never admits a Work for an execution that already carries an older Work ID."""
    with Bench(ctx, s, "b12a") as b, b.running():
        o = b.o
        event = o.human("帮我查一下我有哪些定时任务")
        _, q = s.wire("the model is asked", o, b.model)
        write_db(o, "UPDATE executions SET work_id='legacy-a' WHERE source=?", event)
        s.behaviour()
        reply(q, calls=[call("look", "get_schedules", {})])
        body, q = s.wire("the call runs and its result reaches the model", o, b.model)
        s.check("the call's result reaches the model", "look" in results(body, {"look"}))
        s.equal("the execution keeps its older Work ID and no Work is admitted for it",
                (o.rows("SELECT work_id FROM executions WHERE source=?", event), o.rows("SELECT count(*) FROM work_accept_sources")),
                ([("legacy-a",)], [(0,)]))
        reply(q, "查好了")


def legacy_results(ctx, s):
    """An older Work ID never widens what a stored result may be read from."""
    with Bench(ctx, s, "b12b", tools=("probe",), extra="result_page_budget=1200\n") as b, b.running():
        o, c = b.o, b.connector
        first = o.human("把那份很长的报告拿来")
        _, q = s.wire("the model is asked", o, b.model)
        reply(q, calls=[call("big", "probe", {})])
        c.answer(c.take("the probe is called", name="probe"), {"report": "a long report line. " * 1500})
        body, q = s.wire("the long result reaches the model", o, b.model)
        handle = results(body, {"big"})["big"].get("artifact_handle")
        s.check("the long result is stored behind read_more", handle is not None)
        reply(q, "拿到了")
        s.until("the first request finishes", o, lambda: o.rows(
            "SELECT 1 FROM executions WHERE source=? AND state='completed'", first))
        # An execution an older reader left with its own Work ID, never imported as a Work here.
        write_db(o, "UPDATE executions SET work_id='legacy-a' WHERE source=?", first)
        s.behaviour()
        o.human("再读一下那份报告后面的部分")
        _, q = s.wire("the model is asked again", o, b.model)
        _, q, seen = b.ask(q, call("more", "read_result", {"handle": handle}))
        s.equal("a result stored under an older Work ID is not readable from a Host-admitted turn",
                (seen["more"].get("ok"), "current execution scope" in json.dumps(seen["more"])), (False, True))
        reply(q, "读不到")


# B13 -----------------------------------------------------------------------------------------------------------
def quoted_request(ctx, s):
    """A Work nobody named is shown by the words of its request, and those leave with the message."""
    with Bench(ctx, s, "b13b") as b, b.running():
        o = b.o
        secret = "帮我查一下青瓷展的门票"
        asked = o.human(secret)
        _, q = s.wire("the model is asked for the private request", o, b.model)
        _, q, _ = b.ask(q, call("quiet-look", "get_schedules", {}))
        reply(q, "查好了")
        s.until("the private request finishes", o, lambda: o.rows(
            "SELECT 1 FROM executions WHERE source=? AND state='completed'", asked))
        work, = o.rows("SELECT work FROM work_accept_sources WHERE event=?", asked)[0]
        reset = o.human("/ai new")
        s.until("a new session begins", o, lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", reset))
        reader = o.human("看看之前那件事")
        first_wire, q = s.wire("the model is asked in the new session", o, b.model)
        s.behaviour()
        _, q, seen = b.ask(q, call("lookup", "get_tasks", {"id": work}))
        reply(q, "看过了")
        s.until("the look is over", o, lambda: o.rows(
            "SELECT 1 FROM executions WHERE source=? AND state='completed'", reader))
        kept = """SELECT count(*) FROM model_requests r JOIN activations a ON a.id=r.activation JOIN executions x ON x.id=a.execution
                  WHERE x.source=? AND instr(r.request_json,?)>0"""
        before = o.rows(kept, reader, secret)[0][0]
        o.op("privacy", "erase", "quoted-request", o.actor, json.dumps([asked]))
        s.equal("forgetting a message clears the turn that was shown it as the request of a Work",
                (secret in texts(first_wire), seen["lookup"].get("request"), before > 0, o.rows(kept, reader, secret)[0][0],
                 o.rows("SELECT count(*) FROM model_tool_intents i JOIN executions x ON x.id=i.execution WHERE x.source=?"
                        " AND instr(i.paired_receipt,?)>0", reader, secret)[0][0]), (False, secret, True, 0, 0))


def independent_input(ctx, s):
    """After the Host admits a request, the model's start names that Work once, and one for a new request is queued."""
    with Bench(ctx, s, "b13") as b, b.running():
        o = b.o
        o.human("帮我查一下我有哪些定时任务")
        _, q = s.wire("the model is asked", o, b.model)
        _, q, _ = b.ask(q, call("look", "get_schedules", {}))
        admitted = o.rows("SELECT work FROM work_accept_sources WHERE admission='host'")
        s.check("the Host admitted a Work for the request", len(admitted) == 1)
        s.behaviour()
        _, q, seen = b.ask(q, call("name", "manage_task", {"action": "start", "goal": "查定时任务"}))
        # Upstream's work_control._queue_work: the Host's Work has no goal yet, so the start gives it one.
        s.equal("a start for the request the Host already admitted names that Work and accepts no other",
                (seen["name"].get("work_id"), seen["name"].get("status"), seen["name"].get("queued"),
                 o.rows("SELECT id,goal FROM work_nodes")),
                (admitted[0][0], "running", False, [(admitted[0][0], "查定时任务")]))
        _, q, seen = b.ask(q, call("again", "manage_task", {"action": "start", "goal": "再查一次"}))
        s.equal("a start for the request the Host already admitted is refused",
                (seen["again"].get("ok"), seen["again"].get("error")), (False, "work_already_active_use_update"))
        second = o.human("另外帮我订个明早七点的闹钟")
        s.until("the new request is taken in", o, lambda: o.rows("SELECT 1 FROM main_inputs WHERE event=?", second))
        body, q, _ = b.ask(q, call("peek", "get_schedules", {}))
        s.check("the new request joins the admitted Work's next request", "七点的闹钟" in texts(body))
        _, q, seen = b.ask(q, call("alarm", "manage_task", {"action": "start", "goal": "订明早七点的闹钟"}))
        s.equal("an independently asked new request is queued as its own Work",
                (seen["alarm"].get("ok", True), seen["alarm"].get("queued")), (True, True))
        s.equal("the queued Work is accepted from the new request",
                o.rows("SELECT event FROM work_accept_sources WHERE work=?", seen["alarm"].get("work_id")), [(second,)])
        reply(q, "好的")


    with Bench(ctx, s, "b13-selection") as b, b.running():
        o = b.o
        o.human("先查一下今天的定时任务")
        _, q = s.wire("another owner request arrives", o, b.model)
        _, q, _ = b.ask(q, call("look", "get_schedules", {}))
        first = o.human("帮我整理行程")
        second = o.human("还有明天的计划")
        s.until("both additional inputs arrive", o, lambda: o.rows(
            "SELECT count(*) FROM main_inputs WHERE event IN (?,?)", first, second) == [(2,)])
        body, q, _ = b.ask(q, call("peek", "get_tasks", {}))
        s.check("both inputs reach the same foreground", "整理行程" in texts(body) and "明天的计划" in texts(body))
        s.behaviour()
        _, q, seen = b.ask(q,
                           call("ambiguous", "manage_task", {"action": "start", "goal": "整理行程"}),
                           call("forged", "manage_task", {"action": "start", "goal": "整理行程", "event_id": second + 5000}))
        s.equal("two inputs require an explicit, seen event",
                (seen["ambiguous"].get("error"), seen["forged"].get("error")),
                ("work_input_event_required", "independent_work_source_invalid"))
        s.equal("neither refusal spawned a Work", o.rows("SELECT count(*) FROM work_nodes"), [(1,)])
        _, q, seen = b.ask(q,
                           call("plan", "manage_task", {"action": "start", "goal": "整理行程", "event_id": first}),
                           call("map", "manage_task", {"action": "start", "goal": "行程地图", "event_id": first}))
        ids = [seen[k].get("work_id") for k in ("plan", "map")]
        s.check("one response can commission two independent goals from the named input", all(ids) and ids[0] != ids[1])
        claims = o.rows("SELECT event,work FROM work_accept_sources WHERE admission='model' ORDER BY rowid")
        s.equal("the older, named input owns both goals", claims, [(first, key) for key in ids])
        _, q, seen = b.ask(q, call("reused", "manage_task",
                                   {"action": "start", "goal": "再次整理", "event_id": first}))
        s.equal("a later response cannot spend the same input again",
                seen["reused"].get("error"), "work_already_active_use_update")
        ctx.write("foreground-ownership.json", {"requests": [first, second], "claims": claims})
        reply(q, "好的")


# Round 2 --------------------------------------------------------------------------------------------------------
# A control is bound to its record, the turn it was issued for, its source event and the provider and revision that
# may carry it; one dispatch check, at the last transaction before the plugin, decides whether it still goes out.
def decided(o, control):
    return lambda: o.rows("SELECT 1 FROM work_native_controls WHERE key=? AND state NOT IN('pending','writing')", control)


def dispatch_paused(ctx, s):
    """R2-B2: a control queued while the computer was away does not go out once the Work that issued it is paused."""
    with Bench(ctx, s, "r2b2") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.offline()
        _, q, seen = b.ask(q, call("more", "message_task", {"id": record, "text": "顺便把日志也看一下"}))
        queued = seen["more"].get("control")
        s.check("the control is queued while the computer is away", queued is not None)
        reply(q, "好的")
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        o.op("work", "suspend", owner, o.actor, parent, "用户先暂停一下")
        s.behaviour()
        b.link()
        s.until("the queued control is decided", o, lambda: c.keyed(queued) or decided(o, queued)())
        s.equal("a control whose issuing Work was paused before it went out never reaches the plugin",
                (len(c.keyed(queued)), o.rows("SELECT state FROM work_native_controls WHERE key=?", queued)), (0, [("refused",)]))
    return {"control": queued}


def cleanup_without_plugin(ctx, s):
    """R2-B3: a cancel goes under the authority the record's own run was started with, never a borrowed one; when
    that plugin can no longer carry it the cancel is refused and handed back to the Work that issued it, and the
    record keeps its session."""
    with Bench(ctx, s, "r2b3") as b:
        o, c = b.o, b.connector
        with b.running():
            record, parent, prompt, q = delegated(b, {"session": "native-sess-r2b3"})
            c.sent(prompt)
            reply(q, "交给 Claude 了")
        cfg = o.svc.data / "yuki.toml"
        text = cfg.read_text(encoding="utf-8")
        cfg.write_text(text[:text.index('\n[[plugins]]\nid="connector"')] + "\n", encoding="utf-8")
        s.behaviour()
        with o.svc.running():
            o.human("别让它改了，把那个委派取消掉")
            _, q = s.wire("the model is asked to cancel the record", o, b.model)
            _, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "取消那个委派"}),
                               call("stop", "manage_task", {"action": "cancel", "id": record}))
            cancel = s.until("the record's cancel is decided", o, lambda: o.rows(
                "SELECT key FROM work_native_controls WHERE work=? AND intent='cancel' AND state NOT IN('pending','writing')", record))
            s.equal("a cancel the record's plugin can no longer carry is refused, never left to wait",
                    o.rows("SELECT state,json_extract(receipt,'$.error') FROM work_native_controls WHERE key=?", cancel[0][0]),
                    [("refused", "plugin_unavailable")])
            s.equal("the Work that issued it is told under the control's key", o.rows(
                "SELECT source_key FROM work_mail WHERE kind='control' AND json_extract(body,'$.work_id')=?", record),
                [("control:" + cancel[0][0],)])
            s.equal("the record keeps its session", o.rows("SELECT state,session FROM work_delegations WHERE work=?", record),
                    [("dispatching", "native-sess-r2b3")])
            reply(q, "好的")
    return {"control": cancel[0][0]}


def client_input_withdrawn(ctx, s):
    """R2-B4: a Client input queued while the computer is away is bound to its source event; once the person erases
    that event the control never goes out and keeps no text."""
    with Bench(ctx, s, "r2b4") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, "交给 Claude 了")
        b.offline()
        status, answer = http(o, "POST", f"/client/v1/works/{record}/inputs", phone(o),
                              {"request_id": str(uuid.uuid4()), "text": "从手机补一句：别动 README"})
        answer = answer.get("data", answer)
        s.equal("the Client's input is queued for the record", (status, answer.get("input_id") is not None), (200, True))
        queued, event = answer["input_id"], answer["event_id"]
        o.op("privacy", "erase", "withdraw-client-input", o.actor, json.dumps([event]))
        s.behaviour()
        b.link()
        s.until("the withdrawn input's control is decided", o, lambda: c.keyed(queued) or decided(o, queued)())
        s.equal("an input erased before it went out never reaches the plugin and keeps no text",
                (len([f for f in c.frames() if "别动 README" in json.dumps(f, ensure_ascii=False)]),
                 o.rows("SELECT state,json_extract(body,'$.text') FROM work_native_controls WHERE key=?", queued)),
                (0, [("refused", None)]))
    return {"control": queued}


# Completion is decided from actual dispatch, native terminal state and ownership across every descendant.
def completion_refused_start(ctx, s):
    """R2-B5: a delegation whose first prompt was refused never started: it fails, and its parent's finish completes."""
    with Bench(ctx, s, "r2b5a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        s.behaviour()
        c.answer(prompt, error="device_offline")
        s.until("the refusal settles the prompt", o, decided(o, key(prompt)))
        s.equal("a record whose first prompt was refused fails and holds no session",
                o.rows("SELECT w.status,d.state,d.reason FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?", record),
                [("failed", "failed", "device_offline")])
        # The refusal reached the parent while its request was out: it is asked once more, then finishes.
        reply(q, "知道了")
        _, q = s.wire("the parent hears of the refusal", o, b.model)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "没派出去"})])
        s.until("the parent's finish completes it", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
    return {"record": record}


def completion_owned_session(ctx, s):
    """R2-B5: a record closed here whose device has not let its session go still holds a native run: its parent's
    finish waits for that run's end, then completes as accepted with no model request."""
    with Bench(ctx, s, "r2b5b") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r2b5"})
        c.sent(prompt)
        _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
        cancel = c.take("the cancel is written out")
        c.sent(cancel)
        s.behaviour()
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "已经叫停"})])
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        s.equal("the parent's finish waits while the device has not let the cancelled record's session go",
                o.rows("SELECT status FROM work_nodes WHERE id=?", parent), [("active",)])
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "rejected"})
        s.equal("a rejected cancel leaves the parent waiting", o.rows("SELECT status FROM work_nodes WHERE id=?", parent), [("active",)])
        paid = o.rows("SELECT count(*) FROM model_requests")
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "还是跑完了"})
        s.until("the native run's end completes the parent", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        s.equal("the parent completes with its accepted finish and no model request",
                (o.rows("SELECT summary FROM work_nodes WHERE id=?", parent), o.rows("SELECT count(*) FROM model_requests")),
                ([("已经叫停",)], paid))
    return {"record": record}


def completion_grandchild(ctx, s):
    """R2-B5/B6: a Work completes only after every native run under it, at any depth, has ended; the accepted
    finish of the Work that had stopped the run then commits in its transaction, without a model request. That finish
    is itself a result, which the Work above reads before its own finish commits (#924, U1)."""
    with Bench(ctx, s, "r2b5c") as b, b.running():
        o, c = b.o, b.connector
        o.human("开个子任务，让它找电脑上的 Claude 修登录")
        _, q = s.wire("the model is asked", o, b.model)
        reply(q, calls=[call("start", "manage_task", {"action": "start", "goal": "修好登录"}),
                        call("child", "start_subtask", {"goal": "找电脑上的 Claude 修登录"})])
        asked = [s.wire("the parent and its child Work are asked", o, b.model) for _ in range(2)]
        mine = [(body, q) for body, q in asked if results(body, {"child"})]
        theirs = [(body, q) for body, q in asked if not results(body, {"child"})]
        s.check("the parent and its child Work are both asked", len(mine) == 1 and len(theirs) == 1)
        middle = results(mine[0][0], {"child"})["child"].get("child_id")
        parent = o.rows("SELECT parent FROM work_nodes WHERE id=?", middle)[0][0]
        _, cq, seen = b.ask(theirs[0][1], call("d1", "start_subtask", {"goal": "修复登录 bug",
                                                                       "executor": {"agent": "claude", "device": b.mine}}))
        record = seen["d1"].get("child_id")
        prompt = c.take("the grandchild's prompt is written out")
        c.sent(prompt)
        _, cq, _ = b.ask(cq, call("stop-d", "manage_task", {"action": "cancel", "id": record}))
        c.sent(c.take("the grandchild's cancel is written out"))
        reply(cq, calls=[call("fin-c", "manage_task", {"action": "finish", "result": "子任务交给 Claude 了"})])
        s.until("the child Work's run ends", o, lambda: o.rows(
            "SELECT 1 FROM executions x JOIN work_runs r ON r.execution=x.id WHERE r.work=? AND x.state='completed'", middle))
        s.equal("the child Work's finish waits for its delegation", o.rows("SELECT status FROM work_nodes WHERE id=?", middle),
                [("active",)])
        s.behaviour()
        reply(mine[0][1], calls=[call("fin-p", "manage_task", {"action": "finish", "result": "都安排好了"})])
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        s.equal("the parent's finish waits for its grandchild's native run", o.rows("SELECT status FROM work_nodes WHERE id=?", parent),
                [("active",)])
        def paid(work):
            return o.rows("SELECT count(*) FROM model_requests q JOIN work_runs r ON q.activation='main:'||r.execution "
                          "WHERE r.work=?", work)[0][0]
        before = paid(middle), paid(parent)
        b.notify(record, "end-1", {"kind": "cancelled", "control": key(prompt), "text": "停下了"})
        body, q = s.wire("the parent is asked over its child Work's finish", o, b.model)
        s.equal("the parent's one request shows the finish its child Work had accepted",
                (texts(body).count("子任务交给 Claude 了"), o.rows("SELECT status FROM work_nodes WHERE id=?", middle)),
                (1, [("completed",)]))
        reply(q, calls=[call("fin-p2", "manage_task", {"action": "finish", "result": "都安排好了"})])
        s.until("the parent completes after its child Work", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        # The child Work's finish commits without a request; its parent had not seen it, so it was asked once.
        s.equal("both accepted finishes commit as accepted, with no model request",
                (o.rows("SELECT summary FROM work_nodes WHERE id IN(?,?) ORDER BY id=?", middle, parent, parent),
                 (paid(middle), paid(parent))),
                ([("子任务交给 Claude 了",), ("都安排好了",)], (before[0], before[1] + 1)))
    return {"record": record, "child": middle, "parent": parent}


# A control acts on the turn it was issued for; a session is let go only when the device stopped it.
def cancel_delivered(ctx, s):
    """R2-B7: a cancel the device only received has not stopped the session: its owner keeps it."""
    with Bench(ctx, s, "r2b7a") as b, b.running():
        c = b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r2b7"})
        c.sent(prompt)
        _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
        cancel = c.take("the cancel is written out")
        c.sent(cancel)
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "delivered"})
        _, q, seen = b.ask(q, call("d2", "start_subtask", {"goal": "也来改", "session": "native-sess-r2b7",
                                                           "executor": {"agent": "claude", "device": b.mine}}))
        s.equal("a cancel the device only received leaves the session with its owner",
                (seen["d2"].get("ok"), seen["d2"].get("error"), seen["d2"].get("owner")), (False, "conflict", record))
        reply(q, "好的")
    return {"record": record}


def resume_after_release(ctx, s):
    """R2-B7: a record its parent gave up as failed is resumed only once the device let its session go, so the old
    turn's cancel can never release the new turn's owner. (A released record is cancelled, and is not resumed.)"""
    with Bench(ctx, s, "r2b7b") as b, b.running():
        c = b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r2b7b"})
        c.sent(prompt)
        _, q, _ = b.ask(q, call("rel", "manage_task", {"action": "fail", "id": record, "text": "这一轮放弃"}))
        stop = c.take("the given-up turn's cancel is written out")
        c.sent(stop)
        s.behaviour()
        _, q, seen = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "接着改"}))
        s.equal("a resume before the device let the session go is refused",
                (seen["r1"].get("ok"), seen["r1"].get("error")), (False, "session_release_pending"))
        s.equal("the refused resume writes nothing out", len(c.frames()), 2)
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(stop), "outcome": "cancelled"})
        _, q, seen = b.ask(q, call("r2", "manage_task", {"action": "resume", "id": record, "text": "接着改"}))
        s.check("once the device let it go the record resumes", seen["r2"].get("ok", True) is not False)
        resumed = c.take("the resume is written out")
        s.equal("the resume opens a new turn on the record", (intent(resumed), resumed["params"]["arguments"]["delegation"]),
                ("prompt", record))
        c.sent(resumed)
        reply(q, "好的")
    return {"record": record}


# Events are decoded as the producer writes them; a permission an owner must answer ends any wait.
def observed_failure(ctx, s):
    """R2-B9: an observed session's failed turn, as the Codex producer reports it on a continuous watch (progress with
    execution_status failed), always reaches the original conversation, even when turn ends were not asked for."""
    with Bench(ctx, s, "r2b9") as b, b.running():
        o, c = b.o, b.connector
        o.human("盯着终端里那个 Codex 会话")
        _, q = s.wire("the model is asked to watch", o, b.model)
        _, q, seen = b.ask(q, call("o1", "start_subtask", {"goal": "看着用户的会话", "relationship": "observe",
                                                           "executor": {"agent": "codex", "device": b.mine},
                                                           "session": "native-sess-r2b9"}))
        observed = seen["o1"].get("child_id")
        watch = c.take("the observation is written out")
        c.sent(watch)
        reply(q, "好的，我盯着")
        s.behaviour()
        notices = lambda: o.rows("SELECT count(*) FROM work_nodes WHERE goal LIKE ?", f"告诉用户观察记录 {observed}%")
        b.notify(observed, "turn-ok", {"kind": "progress", "control": key(watch), "status": "idle", "pending": True,
                                       "execution_status": "completed"})
        s.equal("a finished observed turn is not reported when turn ends were not asked for", notices(), [(0,)])
        b.notify(observed, "turn-bad", {"kind": "progress", "control": key(watch), "status": "idle", "pending": True,
                                        "execution_status": "failed", "text": "测试挂了"})
        body, q = s.wire("the observed failure reaches the original conversation", o, b.model, timeout=8)
        s.check("one ordinary Main tells the user of the failed turn", "测试挂了" in texts(body))
        s.equal("the observation keeps watching and only the watch was sent",
                (o.rows("SELECT status FROM work_nodes WHERE id=?", observed), notices(), len(c.frames())), ([("active",)], [(1,)], 1))
        reply(q, "终端里的回合失败了")
    return {"observation": observed}


def wait_all_permission(ctx, s):
    """R2-B10: a wait for all of two delegations ends on a permission either asks the parent, on the already-armed path
    and on the path that arms it; ordinary ends keep the all rule."""
    with Bench(ctx, s, "r2b10", tools=("probe",)) as b, b.running():
        o, c = b.o, b.connector
        (a, other), parent, (pa, po), q = b.started("让电脑上的两个 Claude 修登录和注册", ("修登录", {}), ("修注册", {}))
        both = {"for": [{"run": a}, {"run": other}], "all": True}
        reply(q, calls=[call("w1", "wait", both)])
        s.until("the parent waits for both", o, lambda: o.rows(ARMED, parent))
        s.behaviour()
        b.notify(a, "req-a1", request(pa, "pa1"))
        body, q = s.wire("a permission on the armed wait for all ends it", o, b.model, timeout=8)
        s.check("the woken parent sees the first request", "pa1" in texts(body))
        _, q, _ = b.ask(q, call("a1", "message_task", {"id": a, "reply_to": "pa1", "answer": "allow"}))
        respond = c.take("the first answer is written out")
        c.sent(respond)
        b.notify(a, "rcpt-a1", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        # The wait is proposed by the first call; the probe holds the batch open until the case answers it.
        reply(q, calls=[call("w2", "wait", both), call("hold", "probe", {})])
        held = c.take("the probe holds the batch", name="probe")
        s.until("the wait is proposed", o, lambda: o.rows("SELECT 1 FROM work_waits WHERE work=? AND state='proposed'", parent))
        b.notify(a, "req-a2", request(pa, "pa2"))
        c.answer(held, {"done": True})
        body, q = s.wire("a permission that came before the wait for all armed ends it", o, b.model, timeout=8)
        s.check("the woken parent sees the second request", "pa2" in texts(body))
        _, q, _ = b.ask(q, call("a2", "message_task", {"id": a, "reply_to": "pa2", "answer": "allow"}))
        respond = c.take("the second answer is written out")
        c.sent(respond)
        b.notify(a, "rcpt-a2", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        reply(q, calls=[call("w3", "wait", both)])
        s.until("the parent waits for both again", o, lambda: o.rows(ARMED, parent))
        b.notify(other, "end-o", {"kind": "turn_end", "control": key(po), "text": "注册修好了"})
        s.equal("an ordinary end of one keeps the wait for all", o.rows(ARMED, parent), [(1,)])
        b.notify(a, "end-a", {"kind": "turn_end", "control": key(pa), "text": "登录修好了"})
        body, q = s.wire("the end of the last one ends the wait for all", o, b.model, timeout=8)
        s.check("the woken parent sees both results", "注册修好了" in texts(body) and "登录修好了" in texts(body))
        reply(q, "都修好了")
    return {"records": [a, other]}


def request_resolved(ctx, s):
    """R2-B11: an answer the native side reports already resolved closes its request for good: it never reopens, and
    a wait on the record is not refused for it."""
    with Bench(ctx, s, "r2b11a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        _, q, _ = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
        respond = c.take("the answer is written out")
        c.sent(respond)
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "rejected",
                                    "error": "request_resolved"})
        s.equal("a request the native side resolved is closed, never reopened",
                o.rows("SELECT answer_state FROM work_delegation_requests WHERE work=? AND permission='p1'", record), [("resolved",)])
        reply(q, calls=[call("w1", "wait", {"for": [{"run": record}]})])
        s.until("the parent waits on its record, not refused for a resolved request", o, lambda: o.rows(ARMED, parent))
    return {"record": record}


def request_of_failed_turn(ctx, s):
    """R2-B11: a request open when its turn failed belongs to that turn: the resumed turn neither lists it nor waits on it."""
    with Bench(ctx, s, "r2b11b") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        b.notify(record, "fail-1", {"kind": "failed", "control": key(prompt), "text": "环境坏了", "session_id": "native-r2b11b"})
        s.until("the failed turn fails the record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", record))
        _, q, seen = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "环境修好了，再来"}))
        resumed = c.take("the resume is written out")
        c.sent(resumed)
        s.behaviour()
        _, q, seen = b.ask(q, call("look", "get_tasks", {"id": record}))
        s.equal("the resumed record lists no request of the failed turn",
                (seen["look"].get("delegation") or {}).get("requests"), [])
        reply(q, calls=[call("w1", "wait", {"for": [{"run": record}]})])
        s.until("the parent waits on the resumed record", o, lambda: o.rows(ARMED, parent))
    return {"record": record}


# Model, Client and Operator cancel through one entry, which walks the target and every descendant.
def client_cancel(ctx, s):
    """R2-B12: the Client cancelling a delegation record itself sends its device the cancel."""
    with Bench(ctx, s, "r2b12a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r2b12"})
        c.sent(prompt)
        reply(q, "交给 Claude 了")
        token = phone(o)
        revision = http_json(o, "/client/v1/works/" + record, token).get("revision")
        s.behaviour()
        status, _ = http(o, "POST", f"/client/v1/works/{record}/cancel", token,
                         {"request_id": str(uuid.uuid4()), "expected_revision": revision})
        s.equal("the Client's cancel is accepted", status, 200)
        cancel = c.take("the Client's cancel reaches the record's device")
        s.equal("the record's device gets a cancel", (intent(cancel), cancel["params"]["arguments"]["delegation"]), ("cancel", record))
        s.equal("until the device confirms, the session keeps its owner",
                o.rows("SELECT w.status,d.state FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?", record),
                [("cancelled", "dispatching")])
    return {"record": record}


def operators(o, token):
    """An Operator that may read and mutate Work, holding `token`: the environment to run the owner with."""
    (o.svc.data / "operators.toml").write_text(
        '[[operators]]\nprincipal_id="' + str(uuid.uuid4()) + '"\ntoken_env="CONTROL_WORK"\n'
        'capabilities=["control.work.read","control.work.mutate"]\n')
    cfg = o.svc.data / "yuki.toml"
    cfg.write_text('operator_registry_file="operators.toml"\n' + cfg.read_text(encoding="utf-8"), encoding="utf-8")
    return {**os.environ, "CONTROL_WORK": token}


def operator_cancel(ctx, s):
    """R2-B12: the Operator cancelling a Work sends each delegation under it its device's cancel."""
    token = "fixture-core064-operator-token-00000000000000"
    with Bench(ctx, s, "r2b12b") as b:
        o, c = b.o, b.connector
        with b.running(operators(o, token)):
            record, parent, prompt, q = delegated(b, {"session": "native-sess-r2b12b"})
            c.sent(prompt)
            reply(q, "交给 Claude 了")
            owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
            s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
            _, detail = http(o, "GET", "/admin/v1/works/" + parent, token)
            s.behaviour()
            status, _ = http(o, "POST", f"/admin/v1/works/{parent}/cancel", token,
                             {"request_id": str(uuid.uuid4()), "expected_revision": detail.get("data", detail).get("revision")})
            s.equal("the Operator's cancel is accepted", status, 200)
            cancel = c.take("the Operator's cancel reaches the delegation's device")
            s.equal("the delegation's device gets a cancel", (intent(cancel), cancel["params"]["arguments"]["delegation"]),
                    ("cancel", record))
    return {"record": record}


def resume_live_parent(ctx, s):
    """A second round moves its record while the first Work still waits for a follow-up."""
    with Bench(ctx, s, "live-parent") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, calls=[call("w1", "wait", {"for": [{"run": record}]})])
        s.until("the original parent waits", o, lambda: o.rows(ARMED, parent))
        b.notify(record, "first", {"kind": "turn_end", "control": key(prompt),
                                   "text": "第一轮完成", "session_id": "live-round"})
        body, q = s.wire("the parent reads its result", o, b.model)
        s.check("the first result reaches the first parent", "第一轮完成" in texts(body))
        reply(q, calls=[call("w2", "wait", {"for": [{"run": record}]})])
        s.until("the parent waits past the read result", o, lambda: o.rows(ARMED, parent))
        follow = o.human("让它再查一下测试")
        _, q = s.wire("a separate request arrives", o, b.model)
        _, q, seen = b.ask(q, call("other", "manage_task", {"action": "start", "goal": "查测试"}),
                           call("again", "manage_task", {"action": "resume", "id": record, "text": "查测试"}))
        s.behaviour()
        owner = o.rows("SELECT work_id FROM executions WHERE source=?", follow)[0][0]
        s.equal("the live parent no longer owns the resumed delegation",
                (seen["again"].get("transferred"), o.rows("SELECT parent FROM work_nodes WHERE id=?", record)),
                (True, [(owner,)]))
        resumed = c.take("a fresh prompt goes to the same session")
        c.sent(resumed)
        reply(q, calls=[call("w3", "wait", {"for": [{"run": record}]})])
        s.until("the new owner also waits", o, lambda: o.rows(ARMED, owner))
        s.equal("moving the record alone leaves both waits armed",
                o.rows("SELECT count(*) FROM work_waits WHERE state='armed'"), [(2,)])
        ending = {"kind": "turn_end", "control": key(resumed), "text": "第二轮完成"}
        b.notify(record, "second", ending)
        b.notify(record, "second", ending)
        for n in range(2):
            _, q = s.wire("a waiter wakes after the second result", o, b.model)
            reply(q, calls=[call("finish" + str(n), "manage_task", {"action": "finish", "result": "处理完毕"})])
        s.until("both parents can finish independently", o, lambda: o.rows(
            "SELECT count(*) FROM work_nodes WHERE id IN (?,?) AND status='completed'", parent, owner) == [(2,)])
        recipients = o.rows("SELECT work,body FROM work_mail WHERE kind='child_terminal' ORDER BY id")
        s.equal("each result is delivered just once to its own parent",
                recipients, [(parent, "第一轮完成"), (owner, "第二轮完成")])
        ctx.write("delegation-wait-ownership.json", {"record": record, "rounds": recipients})


def resume_next_generation(ctx, s):
    """R2-B13: #712's named case. A Work of the next conversation generation (after /ai new) resumes a record without
    taking it: the record keeps its parent, root and budget."""
    with Bench(ctx, s, "r2b13") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, calls=[call("w1", "wait", {"for": [{"run": record}]})])
        s.until("the parent waits on its record", o, lambda: o.rows(ARMED, parent))
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了", "session_id": "native-r2b13"})
        _, q = s.wire("the record's end wakes the parent", o, b.model)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "登录修好了"})])
        s.until("the parent finishes", o, lambda: o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        before = o.rows("SELECT parent,root,budget FROM work_nodes WHERE id=?", record)
        reset = o.human("/ai new")
        s.until("the conversation moves to its next generation", o, lambda: o.rows(
            "SELECT 1 FROM main_controls WHERE event=?", reset))
        s.behaviour()
        o.human("再让它补个测试")
        _, q = s.wire("the model is asked to resume", o, b.model)
        _, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "补登录测试"}),
                           call("r1", "manage_task", {"action": "resume", "id": record, "text": "补一个登录测试"}))
        s.check("the resume is accepted", seen["r1"].get("ok", True) is not False)
        s.equal("a resume from the next generation keeps the record's parent, root and budget",
                (o.rows("SELECT parent,root,budget FROM work_nodes WHERE id=?", record), seen["r1"].get("transferred")),
                (before, False))
        resumed = c.take("the resume is written out")
        c.sent(resumed)
        reply(q, "好的")
    return {"record": record}


# Round 3 --------------------------------------------------------------------------------------------------------
# One receipt table, keyed by the control's intent and what the receipt says, reads every receipt: the device's own,
# the journal's fold, the plugin's refusal of the write and a native event that resolves a request. Only a final
# row ends a control; a later receipt under the same key may still advance an intermediate one.
def unplug(o):
    """Take the connector plugin out of the owner's configuration; the text to put back."""
    cfg = o.svc.data / "yuki.toml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text[:text.index('\n[[plugins]]\nid="connector"')] + "\n", encoding="utf-8")
    return text


def frame_of(c, wanted):
    """The first frame the connector received that `wanted` accepts, or None."""
    return next((f for f in c.frames() if wanted(f)), None)


def cancel_confirmed(ctx, s):
    """R3-B1: a cancel the device only received is still open: the device's cancelled under the same key lets the
    session go."""
    with Bench(ctx, s, "r3b1a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r3b1"})
        c.sent(prompt)
        _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
        cancel = c.take("the cancel is written out")
        c.sent(cancel)
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "delivered"})
        s.equal("a cancel the device only received keeps the session with its owner",
                o.rows("SELECT state FROM work_delegations WHERE work=?", record), [("dispatching",)])
        b.notify(record, "rcpt-2", {"kind": "control_receipt", "control": key(cancel), "outcome": "cancelled"})
        s.equal("the device's cancelled under the same key settles the cancel and lets the session go",
                (o.rows("SELECT state,json_extract(receipt,'$.outcome') FROM work_native_controls WHERE key=?", key(cancel)),
                 o.rows("SELECT state FROM work_delegations WHERE work=?", record)),
                ([("settled", "cancelled")], [("cancelled",)]))
        reply(q, "好的")
    return {"record": record}


def answer_submitted(ctx, s):
    """R3-B1: an answer the device only accepted is still in flight; its response_submitted under the same key
    answers the request."""
    with Bench(ctx, s, "r3b1b") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        _, q, _ = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
        respond = c.take("the answer is written out")
        c.sent(respond)
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "accepted"})
        s.equal("an answer the device only accepted is still in flight",
                o.rows("SELECT answer_state FROM work_delegation_requests WHERE work=? AND permission='p1'", record),
                [("answering",)])
        b.notify(record, "rcpt-2", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        s.equal("the device's response_submitted under the same key answers the request",
                (o.rows("SELECT answer_state FROM work_delegation_requests WHERE work=? AND permission='p1'", record),
                 o.rows("SELECT state FROM work_native_controls WHERE key=?", key(respond))),
                ([("answered",)], [("settled",)]))
        reply(q, "好的")
    return {"record": record}


def journal_fold(ctx, s):
    """R3-B2: the journal is read as the producer folds it (fold_receipt). A status the device still calls unknown
    keeps the control to be read again; a run the journal says completed ends the record's turn as its end event
    would: the record completes with the run's result, lets its session go, and its parent hears."""
    with Bench(ctx, s, "r3b2") as b:
        o, c = b.o, b.connector
        with b.killed():
            record, parent, prompt, q = delegated(b)
        s.behaviour()
        with b.running():
            def reads(n):
                found = [f for f in c.frames() if intent(f) == "get" and key(f) == key(prompt)]
                return found[n] if len(found) > n else None
            first = s.until("the restarted owner reads the journal", o, lambda: reads(0))
            c.answer(first, journal("unknown", reason="native_sdk_connection_lost", admitted=True, pending=True,
                                    session_id="native-r3b2", state_sequence=4))
            second = s.until("a status the journal still calls unknown is read again", o, lambda: reads(1))
            s.equal("until then the control is unknown and the record has not started",
                    (o.rows("SELECT state FROM work_native_controls WHERE key=?", key(prompt)),
                     o.rows("SELECT state FROM work_delegations WHERE work=?", record)), ([("unknown",)], [("dispatching",)]))
            c.answer(second, journal("completed", admitted=True, pending=False, session_id="native-r3b2",
                                     text="登录修好了", state_sequence=9))
            s.until("the journal's completed run ends the turn", o, lambda: o.rows(
                "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", record))
            s.equal("the record completes with the run's result and no longer holds its session; its parent hears",
                    (o.rows("SELECT w.summary,d.state FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?",
                            record),
                     o.rows("SELECT body FROM work_mail WHERE work=? AND kind='child_terminal'", parent),
                     o.rows("SELECT state FROM work_native_controls WHERE key=?", key(prompt))),
                    ([("登录修好了", "completed")], [("登录修好了",)], [("settled",)]))
    return {"record": record}


def journal_read_admission(ctx, s):
    """R3-B3: a journal read goes out only under the admission of the control it asks about: with the plugin that
    carried the control now at another revision, no read goes out and the control stays unknown."""
    with Bench(ctx, s, "r3b3") as b:
        o, c = b.o, b.connector
        with b.killed():
            record, parent, prompt, q = delegated(b)
        # The connector is upgraded: one more tool makes a new revision of the same plugin.
        with (o.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write('[[plugins.tools]]\nname="probe"\ndescription="loopback probe"\ncacheable=false\n'
                      'parallel_read=false\nschema={type="object"}\n')
        s.behaviour()
        with b.back():
            # The computer is connected now. A read held back before it connected proves nothing, and the next one
            # counted may have been in flight then: wait for the one after, which only the revision can hold back.
            since = o.rows("SELECT reads FROM work_native_controls WHERE key=?", key(prompt))[0][0]
            s.until("the restarted owner decides whether it may read the journal", o, lambda: frame_of(
                c, lambda f: intent(f) == "get") or o.rows("SELECT 1 FROM work_native_controls WHERE key=? AND reads>=?",
                                                           key(prompt), since + 2))
            s.equal("no journal read goes to the plugin at another revision, and the control stays unknown",
                    ([intent(f) for f in c.frames()], o.rows("SELECT state FROM work_native_controls WHERE key=?", key(prompt))),
                    (["prompt"], [("unknown",)]))
    return {"record": record}


GET_ONLY = '{type="object",properties={intent={const="get"}},required=["intent"]}'


def manifest_schema(ctx, s):
    """R3-B4: a control goes out only with arguments the frozen agent_control schema of the execution it answers to
    accepts, as any Host call does: a plugin that declares only get never receives a prompt."""
    with Bench(ctx, s, "r3b4", schema=GET_ONLY) as b, b.running():
        o, c = b.o, b.connector
        o.human("让电脑上的 Claude 修一下登录的 bug")
        _, q = s.wire("the model is asked for the delegation", o, b.model)
        _, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "修好登录"}),
                           call("d1", "start_subtask", {"goal": "修复登录 bug",
                                                        "executor": {"agent": "claude", "device": b.mine}}))
        record = seen["d1"].get("child_id")
        s.check("the delegation is registered", record is not None)
        s.behaviour()
        s.until("the prompt is decided", o, lambda: c.frames() or o.rows(
            "SELECT 1 FROM work_native_controls WHERE work=? AND state NOT IN('pending','writing')", record))
        s.equal("a prompt outside the plugin's declared schema never reaches it and is refused",
                (len(c.frames()), o.rows("SELECT state,json_extract(receipt,'$.error') FROM work_native_controls WHERE work=?",
                                         record)),
                (0, [("refused", "control_outside_manifest")]))
        reply(q, "好的")
    return {"record": record}


def writing_left_behind(ctx, s):
    """R3-B5: a control a dead process left writing is unknown to the next one, so it never holds back the record's
    later controls: with the plugin gone, a cancel queued behind it is refused as plugin_unavailable."""
    with Bench(ctx, s, "r3b5") as b:
        o = b.o
        with b.killed():
            record, parent, prompt, q = delegated(b, {"session": "native-sess-r3b5"})
            _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
            s.equal("the cancel waits behind the prompt being written",
                    o.rows("SELECT intent,state FROM work_native_controls WHERE work=? ORDER BY rowid", record),
                    [("prompt", "writing"), ("cancel", "pending")])
        unplug(o)
        s.behaviour()
        with o.svc.running():
            s.until("the cancel is decided", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE work=? AND intent='cancel' AND state NOT IN('pending','writing')", record))
            s.equal("the prompt left writing is unknown, and the cancel behind it is refused as plugin_unavailable",
                    o.rows("SELECT intent,state,json_extract(receipt,'$.error') FROM work_native_controls WHERE work=? ORDER BY rowid",
                           record),
                    [("prompt", "unknown", None), ("cancel", "refused", "plugin_unavailable")])
    return {"record": record}


def detach_not_held(ctx, s):
    """R3-B6: the device's original_operation_not_found for a detach, relayed as the plugin's refusal, is read by the
    detach's own row: nothing native is left to let go, so the record no longer holds its session."""
    with Bench(ctx, s, "r3b6a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-sess-r3b6a"})
        c.sent(prompt)
        _, q, _ = b.ask(q, call("rel", "manage_task", {"action": "release", "id": record}))
        detach = c.take("the release is written out")
        s.behaviour()
        c.answer(detach, error="original_operation_not_found")
        s.until("the plugin's answer decides the detach", o, decided(o, key(detach)))
        s.equal("a detach of an operation the device does not hold lets the session go",
                (o.rows("SELECT state FROM work_native_controls WHERE key=?", key(detach)),
                 o.rows("SELECT state FROM work_delegations WHERE work=?", record)), ([("settled",)], [("released",)]))
        reply(q, "好的")
    return {"record": record}


def cleanup_again(ctx, s):
    """R3-B6: a closed record whose cancel was definitely refused still holds its session; once its plugin is back,
    the Work API's cancel goes out again and the device's confirmation lets the session go."""
    with Bench(ctx, s, "r3b6b") as b:
        o, c = b.o, b.connector
        with b.running():
            record, parent, prompt, q = delegated(b, {"session": "native-sess-r3b6b"})
            c.sent(prompt)
            reply(q, "交给 Claude 了")
        text = unplug(o)
        with o.svc.running():
            o.human("别让它改了，把那个委派取消掉")
            _, q = s.wire("the model is asked to cancel the record", o, b.model)
            _, q, _ = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "取消那个委派"}),
                            call("stop", "manage_task", {"action": "cancel", "id": record}))
            s.until("the cancel the plugin cannot carry is refused", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE work=? AND intent='cancel' AND state='refused'", record))
            reply(q, "好的")
        (o.svc.data / "yuki.toml").write_text(text, encoding="utf-8")
        s.behaviour()
        with b.back():
            o.human("插件回来了，再取消一次")
            _, q = s.wire("the model is asked to cancel again", o, b.model)
            _, q, seen = b.ask(q, call("start2", "manage_task", {"action": "start", "goal": "再取消一次"}),
                               call("stop2", "manage_task", {"action": "cancel", "id": record}))
            s.check("cancelling the closed record that still holds its session issues a new cancel",
                    seen["stop2"].get("control") is not None)
            cancel = c.take("the new cancel reaches the device")
            s.equal("the new cancel goes to the record's device", (intent(cancel), key(cancel)), ("cancel", seen["stop2"].get("control")))
            c.sent(cancel)
            b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "cancelled"})
            s.equal("the device's confirmation lets the session go",
                    o.rows("SELECT state FROM work_delegations WHERE work=?", record), [("cancelled",)])
            reply(q, "好的")
    return {"record": record}


# Premise 2: what depends on a control reaching the device waits for its outcome, or is undone when it is refused.
def finish_superseded(ctx, s):
    """R3-B7: a finish a Work deferred while its delegation ran is superseded by an input accepted after it: when the
    delegation ends, the Work stays open for the run that input woke, and that run's finish is the one that commits."""
    with Bench(ctx, s, "r3b7") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "交给 Claude 了"})])
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        s.equal("the parent's finish waits for its delegation", o.rows("SELECT status FROM work_nodes WHERE id=?", parent),
                [("active",)])
        s.behaviour()
        status, _ = http(o, "POST", f"/client/v1/works/{parent}/inputs", phone(o),
                         {"request_id": str(uuid.uuid4()), "text": "再加一条：顺便补个测试"})
        s.equal("the Client's input to the parent is accepted", status, 200)
        body, q = s.wire("the input wakes the parent", o, b.model)
        s.check("the woken run reads the input", "顺便补个测试" in texts(body))
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了"})
        s.equal("the delegation's end leaves the parent open for the run the input woke",
                o.rows("SELECT status FROM work_nodes WHERE id=?", parent), [("active",)])
        reply(q, calls=[call("finish2", "manage_task", {"action": "finish", "result": "登录修好了，测试也补了"})])
        # The delegation's result reached the woken run after its request went out: the run reads it before it ends.
        body, q = s.wire("the woken run is asked again with its delegation's result", o, b.model)
        s.check("the woken run reads the delegation's result", "登录修好了" in texts(body))
        reply(q, calls=[call("finish3", "manage_task", {"action": "finish", "result": "登录修好了，测试也补了"})])
        s.until("the woken run's finish completes the parent", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        s.equal("the parent completes with the later finish", o.rows("SELECT summary FROM work_nodes WHERE id=?", parent),
                [("登录修好了，测试也补了",)])
    return {"record": record}


def refused_after_finish(ctx, s):
    """R3-B8: the device refused a delegation's first prompt after the issuing Work's finish was deferred on it: the
    refusal is delivered to the issuing Work first, under the control's key, and only then does its finish commit.
    The issuing Work reads the refusal before it finishes (#924)."""
    with Bench(ctx, s, "r3b8") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "交给 Claude 了"})])
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        s.equal("the parent's finish waits for its delegation", o.rows("SELECT status FROM work_nodes WHERE id=?", parent),
                [("active",)])
        s.behaviour()
        c.answer(prompt, error="device_offline")
        s.until("the refusal settles the prompt", o, decided(o, key(prompt)))
        read_and_finish(s, b, parent, "交给 Claude 了")
        s.equal("the issuing Work hears the refusal under the control's key, then its accepted finish commits",
                (o.rows("SELECT source_key,json_extract(body,'$.outcome') FROM work_mail WHERE work=? AND kind='control'", parent),
                 o.rows("SELECT status,summary FROM work_nodes WHERE id=?", parent)),
                ([("control:" + key(prompt), "refused")], [("completed", "交给 Claude 了")]))
    return {"record": record}


def wait_all_after_control(ctx, s):
    """R3-B9: a wait for all of two delegations ends on a permission either asks, even after a control result already
    hit that delegation's term."""
    with Bench(ctx, s, "r3b9") as b, b.running():
        o, c = b.o, b.connector
        (a, other), parent, (pa, po), q = b.started("让电脑上的两个 Claude 修登录和注册", ("修登录", {}), ("修注册", {}))
        _, q, _ = b.ask(q, call("st", "message_task", {"id": a, "text": "先别动数据库", "mode": "steer"}))
        steer = c.take("the steer is written out")
        c.sent(steer)
        reply(q, calls=[call("w1", "wait", {"for": [{"run": a}, {"run": other}], "all": True})])
        s.until("the parent waits for both", o, lambda: o.rows(ARMED, parent))
        b.notify(a, "rcpt-st", {"kind": "control_receipt", "control": key(steer), "outcome": "rejected"})
        s.equal("the refused steer hits its delegation's term and the wait for all goes on",
                (o.rows("SELECT count(*) FROM work_wait_terms t JOIN work_waits w ON w.id=t.wait WHERE w.work=? AND w.state='armed' AND t.hit IS NOT NULL",
                        parent), o.rows(ARMED, parent)), ([(1,)], [(1,)]))
        s.behaviour()
        b.notify(a, "req-a1", request(pa, "pa1", tool="SecretMigrate"))
        body, q = s.wire("a permission on the delegation whose term a control already hit ends the wait", o, b.model, timeout=8)
        s.check("the woken parent sees the permission", "SecretMigrate" in texts(body))
        reply(q, "好的")
    return {"records": [a, other]}


def request_resolved_natively(ctx, s):
    """R3-B10: a permission the native terminal answered (the Codex producer's progress with native_method
    serverRequest/resolved and its request ID) is resolved for the current turn, and the turn end that waited on it
    applies."""
    with Bench(ctx, s, "r3b10") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "7"))
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了"})
        s.equal("a turn end with the permission open does not complete the record",
                o.rows("SELECT status FROM work_nodes WHERE id=?", record), [("active",)])
        s.behaviour()
        b.notify(record, "resolved-1", {"kind": "progress", "control": key(prompt), "native_method": "serverRequest/resolved",
                                         "admitted": True, "native": {"threadId": "native-r3b10", "requestId": 7}})
        s.equal("the native resolution closes the request and the waiting turn end completes the record",
                (o.rows("SELECT answer_state FROM work_delegation_requests WHERE work=? AND permission='7'", record),
                 o.rows("SELECT status,summary FROM work_nodes WHERE id=?", record)),
                ([("resolved",)], [("completed", "登录修好了")]))
        reply(q, "好的")
    return {"record": record}


def request_per_turn(ctx, s):
    """R3-B11: a permission ID a new turn reuses is a new question for the parent: its card is keyed by the turn, so
    it neither conflicts with the old turn's card nor reuses it."""
    with Bench(ctx, s, "r3b11") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        b.notify(record, "fail-1", {"kind": "failed", "control": key(prompt), "text": "环境坏了", "session_id": "native-r3b11"})
        s.until("the failed turn fails the record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", record))
        _, q, _ = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "环境修好了，再来"}))
        resumed = c.take("the resume is written out")
        c.sent(resumed)
        s.behaviour()
        again = b.notify(record, "req-2", request(resumed, "p1", tool="Edit"))
        s.equal("the new turn's request under a reused ID is accepted", (again.get("result") or {}).get("accepted"), True)
        s.equal("the parent gets one request card per turn",
                [json.loads(body)["request"]["tool"] for (body,) in o.rows(
                    "SELECT body FROM work_mail WHERE work=? AND kind='delegation_request' ORDER BY id", parent)], ["Bash", "Edit"])
        reply(q, "好的")
    return {"record": record}


def resume_refused(ctx, s):
    """R3-B12: a resume is staged until the device has its prompt: one the device definitely refuses leaves the record
    as it was, under its parent with its result, and the resuming Work hears of it."""
    with Bench(ctx, s, "r3b12") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "交给 Claude 了"})])
        # The record ends after the parent's finish was deferred, not while its run could still read the result.
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了", "session_id": "native-r3b12"})
        read_and_finish(s, b, parent, "交给 Claude 了")
        s.until("the parent completes after its record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))
        shape = "SELECT parent,root,budget,status,summary,terminal_operation FROM work_nodes WHERE id=?"
        before = o.rows(shape, record)
        o.human("再让它补个测试")
        _, q = s.wire("the model is asked to resume", o, b.model)
        _, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "补测试"}),
                           call("r1", "manage_task", {"action": "resume", "id": record, "text": "补一个登录测试"}))
        s.equal("the resume is issued from a later Work of the same conversation", seen["r1"].get("transferred"), True)
        resumed = c.take("the resume is written out")
        s.behaviour()
        c.answer(resumed, error="device_offline")
        s.until("the refusal settles the resume", o, decided(o, key(resumed)))
        s.equal("a resume the device refused leaves the record as it was, its session let go",
                (o.rows(shape, record), o.rows("SELECT state FROM work_delegations WHERE work=?", record)), (before, [("completed",)]))
        s.equal("the resuming Work hears the refusal under the control's key",
                o.rows("SELECT source_key FROM work_mail WHERE kind='control' AND json_extract(body,'$.work_id')=?", record),
                [("control:" + key(resumed),)])
        reply(q, "好的")
    return {"record": record}


def fork_refused(ctx, s):
    """R3-B13: a fork whose creating prompt the device refused created nothing: the next prompt still forks from the
    source session."""
    with Bench(ctx, s, "r3b13a") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b, {"session": "native-src-a", "fork": True})
        c.answer(prompt, error="device_offline")
        s.until("the refused prompt fails the record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", record))
        s.behaviour()
        _, q, _ = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "再试一次"}))
        resumed = c.take("the resume is written out")
        args = resumed["params"]["arguments"]
        s.equal("the next prompt forks from the source session and names no session of its own",
                (args.get("intent"), args.get("fork"), args.get("fork_from"), args.get("session")),
                ("prompt", True, "native-src-a", None))
        c.sent(resumed)
        reply(q, "好的")
    return {"record": record}


def fork_unknown(ctx, s):
    """R3-B13: a fork whose creating prompt has an unknown outcome may have created its session: no later prompt asks
    for it again, and none goes out while that session's identity is unknown (E-B6 goes on to learn it)."""
    with Bench(ctx, s, "r3b13b") as b:
        o, c = b.o, b.connector
        with b.killed():
            record, parent, prompt, q = delegated(b, {"session": "native-src-b", "fork": True})
        with b.running():
            first = s.until("the restarted owner reads the journal", o, lambda: frame_of(c, lambda f: intent(f) == "get"))
            c.answer(first, journal("not_found"))
            s.until("not_found leaves the prompt unknown", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE key=? AND state='unknown' AND reads>0", key(prompt)))
            o.human("别等了，让那个委派失败，然后再试一次")
            _, q = s.wire("the model is asked about the record", o, b.model)
            _, q, _ = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "重试那个委派"}),
                            call("fail", "manage_task", {"action": "fail", "id": record, "text": "不等了"}))
            cancel = s.until("the failed record's cancel is written out", o, lambda: frame_of(c, lambda f: intent(f) == "cancel"))
            c.sent(cancel)
            b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "cancelled"})
            s.until("the device lets the session go", o, lambda: o.rows(
                "SELECT 1 FROM work_delegations WHERE work=? AND state='cancelled'", record))
            s.behaviour()
            _, q, seen = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "再试一次"}))
            s.equal("after a fork of unknown outcome no prompt asks for the fork again: the resume waits for the session's "
                    "identity", (seen["r1"].get("error"), later_prompts(c, prompt)), ("session_unknown", []))
            reply(q, "好的")
    return {"record": record}


def legacy_takeover_refused(ctx, s):
    """R3-B14: a session its original owner names only in its executor facts stays with it when a takeover's prompt
    was refused: only the device's admission of a takeover replaces the original owner."""
    o = Owner(ctx, "r3b14", 63)
    s.watch(o)
    path = ctx.working / "v4-r3b14.sqlite"
    v4_source(path, "0159", executor=True, events_columns=True)
    refused = json.dumps({"status": "failed", "admitted": False, "error": {"code": "session_busy", "message": "busy"}})
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO runtime_work VALUES('orig8','root-failed',1,'running',NULL),('take8','root-failed',1,'running',NULL)")
        db.execute("INSERT INTO external_agent_operations VALUES('op-12','inst-1','sess-8','take8','prompt','run-12',?,"
                   "'2026-11-20T00:00:13Z',NULL)", (refused,))
        for work, relationship in (("orig8", "delegate"), ("take8", "takeover")):
            db.execute("INSERT INTO runtime_subagents VALUES(?,NULL,?)", (work, json.dumps(
                {"device_id": "dev-1", "instance_id": "inst-1", "relationship": relationship, "session_id": "sess-8"})))
        db.commit()
    s.behaviour()
    decoded = o.svc.command("inspect-work", "--source", str(path))
    s.equal("the original owner keeps a session a refused takeover asked for",
            [x for x in decoded["native_sessions"] if x["session"] == "sess-8"],
            [{"session": "sess-8", "owner": "orig8", "proven_takeover": False}])
    return {"native_sessions": decoded["native_sessions"]}


def operator_reads_failed_record(ctx, s):
    """R3-B15: the Operator reads a native record that failed: its actions come from its delegation state, never from
    a Main run it never had."""
    token = "fixture-core064-operator-token-00000000000015"
    with Bench(ctx, s, "r3b15") as b:
        o, c = b.o, b.connector
        with b.running(operators(o, token)):
            record, parent, prompt, q = delegated(b)
            c.answer(prompt, error="device_offline")
            s.until("the refused prompt fails the record", o, lambda: o.rows(
                "SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", record))
            s.behaviour()
            status, detail = http(o, "GET", "/admin/v1/works/" + record, token)
            detail = detail.get("data", detail)
            s.equal("the failed record reads with its state, and it offers no resume the Operator could not make",
                    (status, detail.get("state"), (detail.get("actions") or {}).get("resume")), (200, "failed", False))
            reply(q, "好的")
    return {"record": record}


def observation_stopped(ctx, s):
    """R3-B16: the Client and the Operator stopping an observation are told the state it actually took: an
    observation only detaches, and is over as cancelled, as upstream's manage_external leaves it."""
    token = "fixture-core064-operator-token-00000000000016"
    with Bench(ctx, s, "r3b16") as b:
        o, c = b.o, b.connector
        with b.running(operators(o, token)):
            o.human("盯着终端里那两个 Claude 会话")
            _, q = s.wire("the model is asked to watch", o, b.model)
            _, q, seen = b.ask(q, *[call(name, "start_subtask", {"goal": "看着用户的会话", "relationship": "observe",
                                                                  "executor": {"agent": "claude", "device": b.mine},
                                                                  "session": "native-sess-" + name}) for name in ("o1", "o2")])
            first, second = seen["o1"].get("child_id"), seen["o2"].get("child_id")
            for _ in range(2):
                c.sent(c.take("an observation is written out"))
            reply(q, "好的，我盯着")
            token_c = phone(o)
            revision = http_json(o, "/client/v1/works/" + first, token_c).get("revision")
            _, detail = http(o, "GET", "/admin/v1/works/" + second, token)
            s.behaviour()
            cancel_key = str(uuid.uuid4())
            status, client = http(o, "POST", f"/client/v1/works/{first}/cancel", token_c,
                                  {"request_id": cancel_key, "expected_revision": revision})
            saved = http_json(o, "/client/v1/requests/" + cancel_key, token_c)
            s.equal("completed cancel can settle the desktop outbox after a lost response",
                    (saved["operation_kind"], saved["status"], saved["target"]),
                    ("client.work_cancel", "succeeded", first))
            status2, admin = http(o, "POST", f"/admin/v1/works/{second}/cancel", token,
                                  {"request_id": str(uuid.uuid4()), "expected_revision": detail.get("data", detail).get("revision")})
            s.equal("both stops are accepted", (status, status2), (200, 200))
            s.equal("each is told the state the observation took, which is the state it has",
                    (client.get("data", client).get("state"),
                     (admin.get("data", admin).get("effective_state") or {}).get("status"),
                     o.rows("SELECT status FROM work_nodes WHERE id IN(?,?) ORDER BY id=?", first, second, second)),
                    ("cancelled", "cancelled", [("cancelled",), ("cancelled",)]))
    return {"observations": [first, second]}


# Round e ---------------------------------------------------------------------------------------------------------
# The orders the CORE-064 land review found: the same facts as earlier scenarios, in an order a handler did not
# expect. Each transaction ends in one reconcile that derives the record's state, its questions and the completions
# above it from what is stored, so each order converges where the expected one does.
def later_prompts(c, prompt):
    """The prompts written out after the record's first."""
    return [f for f in c.frames() if intent(f) == "prompt" and key(f) != key(prompt)]


def read_and_finish(s, b, parent, result):
    """The parent whose finish waited is asked once more over what came back (#924), and finishes with `result`."""
    _, q = s.wire("the parent reads what came back before it completes", b.o, b.model)
    reply(q, calls=[call("read-finish", "manage_task", {"action": "finish", "result": result})])
    s.until("the parent that read it completes", b.o, lambda: b.o.rows(
        "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))


def ended_parent(o, s, parent, prompt, b, record, session):
    """The parent finishes while its record runs; the record's turn ends on `session`, the parent reads its result and
    completes."""
    owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
    s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
    b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了", "session_id": session})
    read_and_finish(s, b, parent, "交给 Claude 了")
    s.until("the parent completes after its record", o, lambda: o.rows(
        "SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", parent))


def resumer_finished(ctx, s):
    """E-B1: the Work that resumed a record finished while the device still held the resume's prompt; the device then
    refused it. The record goes back under its parent, and the resumer, which holds nothing now, completes with the
    finish it accepted."""
    with Bench(ctx, s, "eb1") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "交给 Claude 了"})])
        ended_parent(o, s, parent, prompt, b, record, "native-eb1")
        o.human("再让它补个测试")
        _, q = s.wire("the model is asked to resume", o, b.model)
        _, q, seen = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "补测试"}),
                           call("r1", "manage_task", {"action": "resume", "id": record, "text": "补一个登录测试"}))
        s.equal("the resume is issued from a later Work of the same conversation", seen["r1"].get("transferred"), True)
        resumer = seen["r1"].get("parent_work_id")
        resumed = c.take("the resume is written out")
        reply(q, calls=[call("finish2", "manage_task", {"action": "finish", "result": "让它补测试了"})])
        run = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", resumer)[0][0]
        s.until("the resumer's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", run))
        s.equal("the resumer's finish waits for the record it now holds",
                o.rows("SELECT status FROM work_nodes WHERE id=?", resumer), [("active",)])
        s.behaviour()
        c.answer(resumed, error="device_offline")
        s.until("the refusal settles the resume", o, decided(o, key(resumed)))
        s.equal("the refused resume puts the record back under its parent, and the resumer completes with its finish",
                (o.rows("SELECT parent FROM work_nodes WHERE id=?", record),
                 o.rows("SELECT status,summary FROM work_nodes WHERE id=?", resumer)),
                ([(parent,)], [("completed", "让它补测试了")]))
    return {"record": record}


def cancelled_during_resume(ctx, s):
    """E-B2: a record cancelled while the device held its resume's prompt stays cancelled when the device refuses that
    prompt: the resume's undo applies only while the record is as the resume left it."""
    with Bench(ctx, s, "eb2") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "交给 Claude 了"})])
        ended_parent(o, s, parent, prompt, b, record, "native-eb2")
        o.human("再让它补个测试")
        _, q = s.wire("the model is asked to resume", o, b.model)
        _, q, _ = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "补测试"}),
                        call("r1", "manage_task", {"action": "resume", "id": record, "text": "补一个登录测试"}))
        resumed = c.take("the resume is written out")
        _, q, _ = b.ask(q, call("cancel", "manage_task", {"action": "cancel", "id": record}))
        s.equal("the record is cancelled while its resume waits on the device",
                o.rows("SELECT status FROM work_nodes WHERE id=?", record), [("cancelled",)])
        s.behaviour()
        c.answer(resumed, error="device_offline")
        s.until("the refusal settles the resume", o, decided(o, key(resumed)))
        s.equal("the device's refusal of the resume leaves the record cancelled",
                o.rows("SELECT status FROM work_nodes WHERE id=?", record), [("cancelled",)])
        _, q, seen = b.ask(q, call("r2", "manage_task", {"action": "resume", "id": record, "text": "再来"}))
        s.equal("the cancelled record cannot be resumed", seen["r2"].get("error"), "resume_work_not_authorized")
        reply(q, "好的")
    return {"record": record}


def answer_refused_after_finish(ctx, s):
    """E-B3: the parent answered its record's last question and finished; the device then refused the answer. The
    question asks the parent again and wakes it, so neither waits on the other."""
    with Bench(ctx, s, "eb3") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        _, q, seen = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
        s.equal("the answer leaves nothing to answer", seen["a1"].get("remaining"), [])
        respond = c.take("the answer is written out")
        c.sent(respond)
        reply(q, calls=[call("finish", "manage_task", {"action": "finish", "result": "答完了"})])
        owner = o.rows("SELECT owner_execution FROM work_nodes WHERE id=?", parent)[0][0]
        s.until("the parent's run ends", o, lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", owner))
        s.equal("the parent's finish waits for its record", o.rows("SELECT status FROM work_nodes WHERE id=?", parent),
                [("active",)])
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "rejected"})
        body, q = s.wire("the reopened question wakes the parent", o, b.model, timeout=8)
        s.check("the woken parent is asked the question again, and hears its answer was refused",
                "p1" in texts(body) and "rejected" in texts(body))
        _, q, seen = b.ask(q, call("a2", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
        s.equal("the parent answers it again", (seen["a2"].get("ok", True), seen["a2"].get("remaining")), (True, []))
        c.sent(c.take("the second answer is written out"))
        reply(q, "好的")
    return {"record": record}


def resolved_before_request(ctx, s):
    """E-B4: the native terminal resolved a permission before its request reached the core. The resolution is kept
    for its turn, so the late request does not open it: the record does not wait on its parent, and its turn end
    completes it."""
    with Bench(ctx, s, "eb4") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        s.behaviour()
        b.notify(record, "resolved-1", {"kind": "progress", "control": key(prompt), "native_method": "serverRequest/resolved",
                                         "admitted": True, "native": {"threadId": "native-eb4", "requestId": 7}})
        b.notify(record, "req-1", request(prompt, "7"))
        s.equal("the late request leaves the permission resolved, and the record does not wait on its parent",
                (o.rows("SELECT answer_state FROM work_delegation_requests WHERE work=? AND permission='7'", record),
                 o.rows("SELECT state FROM work_delegations WHERE work=?", record)), ([("resolved",)], [("dispatching",)]))
        b.notify(record, "end-1", {"kind": "turn_end", "control": key(prompt), "text": "登录修好了"})
        s.equal("the turn end completes the record", o.rows("SELECT status,summary FROM work_nodes WHERE id=?", record),
                [("completed", "登录修好了")])
        reply(q, "好的")
    return {"record": record}


def failed_with_question(ctx, s):
    """E-B5: a record whose turn failed with a question open asks its parent nothing more: its card lists no request,
    and a wait on it is not refused for one."""
    with Bench(ctx, s, "eb5") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "7"))
        b.notify(record, "fail-1", {"kind": "failed", "control": key(prompt), "text": "环境坏了"})
        s.until("the failed turn fails the record", o, lambda: o.rows(
            "SELECT 1 FROM work_nodes WHERE id=? AND status='failed'", record))
        s.behaviour()
        _, q, seen = b.ask(q, call("look", "get_tasks", {"id": record}))
        s.equal("the failed record lists no request", (seen["look"].get("delegation") or {}).get("requests"), [])
        reply(q, calls=[call("w1", "wait", {"for": [{"run": record}]})])
        s.until("the wait on the failed record is taken, not refused", o, lambda: o.rows(
            "SELECT 1 FROM work_waits WHERE work=? AND state IN('armed','woke')", parent))
        _, q = s.wire("the failure wakes the parent", o, b.model)
        reply(q, "好的")
    return {"record": record}


def fork_identity_unknown(ctx, s):
    """E-B6: a fork whose creating prompt has an unknown outcome may have made a session the record cannot name. No
    prompt continues the record until the device journal, read under that prompt's original key, names the session;
    then the next prompt continues it and forks nothing."""
    with Bench(ctx, s, "eb6") as b:
        o, c = b.o, b.connector
        with b.killed():
            record, parent, prompt, q = delegated(b, {"session": "native-src-e", "fork": True})
        with b.running():
            reads = lambda: [f for f in c.frames() if intent(f) == "get" and key(f) == key(prompt)]
            # Each read is answered as it comes, so none times out; five of them space the next one out by 16 s.
            for n in range(5):
                c.answer(s.until("the journal is read under the prompt's original key", o, lambda: reads()[n:n + 1])[0],
                         journal("not_found"))
            s.until("not_found leaves the prompt unknown", o, lambda: o.rows(
                "SELECT 1 FROM work_native_controls WHERE key=? AND state='unknown' AND reads>=5", key(prompt)))
            o.human("别等了，让那个委派失败，然后再试一次")
            _, q = s.wire("the model is asked about the record", o, b.model)
            _, q, _ = b.ask(q, call("start", "manage_task", {"action": "start", "goal": "重试那个委派"}),
                            call("fail", "manage_task", {"action": "fail", "id": record, "text": "不等了"}))
            cancel = s.until("the failed record's cancel is written out", o, lambda: frame_of(c, lambda f: intent(f) == "cancel"))
            c.sent(cancel)
            b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(cancel), "outcome": "cancelled"})
            s.until("the device lets the session go", o, lambda: o.rows(
                "SELECT 1 FROM work_delegations WHERE work=? AND state='cancelled'", record))
            s.behaviour()
            _, q, seen = b.ask(q, call("r1", "manage_task", {"action": "resume", "id": record, "text": "再试一次"}))
            s.equal("no prompt continues the record while its session's identity is unknown",
                    (seen["r1"].get("error"), seen["r1"].get("control"), later_prompts(c, prompt)),
                    ("session_unknown", key(prompt), []))
            deadline = time.monotonic() + 30
            while not reads()[5:] and time.monotonic() < deadline:
                time.sleep(0.05)
            s.check("the journal is read again under the prompt's original key", reads()[5:])
            c.answer(reads()[5], journal("running", admitted=True, pending=True, session_id="native-fork-e"))
            s.until("the journal names the fork's session", o, lambda: o.rows(
                "SELECT 1 FROM work_delegations WHERE work=? AND session='native-fork-e'", record))
            _, q, _ = b.ask(q, call("r2", "manage_task", {"action": "resume", "id": record, "text": "再试一次"}))
            resumed = s.until("the resume is written out", o, lambda: (later_prompts(c, prompt) or [None])[0])
            args = resumed["params"]["arguments"]
            s.equal("the next prompt continues the session the journal named and forks nothing",
                    (args.get("session"), args.get("fork"), args.get("fork_from")), ("native-fork-e", False, None))
            reply(q, "好的")
    return {"record": record}


def last_answer_runs(ctx, s):
    """E-B7: once its turn's last question is answered the record runs again: get_tasks reads it as running with
    nothing to answer."""
    with Bench(ctx, s, "eb7") as b, b.running():
        o, c = b.o, b.connector
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "req-1", request(prompt, "p1"))
        s.equal("the question makes the record wait on its parent",
                o.rows("SELECT state FROM work_delegations WHERE work=?", record), [("waiting_parent",)])
        _, q, _ = b.ask(q, call("a1", "message_task", {"id": record, "reply_to": "p1", "answer": "allow"}))
        respond = c.take("the answer is written out")
        c.sent(respond)
        s.behaviour()
        b.notify(record, "rcpt-1", {"kind": "control_receipt", "control": key(respond), "outcome": "response_submitted"})
        _, q, seen = b.ask(q, call("look", "get_tasks", {"id": record}))
        card = seen["look"].get("delegation") or {}
        s.equal("the answered record reads as running with nothing to answer", (card.get("state"), card.get("requests")),
                ("running", []))
        reply(q, "好的")
    return {"record": record}


K00 = [("K00-1", k00_admission), ("K00-2", k00_receipt), ("K00-3", k00_waiting_for_you), ("K00-4", k00_observe),
       ("K00-5", k00_refs)]
REVIEWED = [("B1-crash", write_out_crash), ("B1-refused", write_out_refused), ("B2", write_out_authorization),
            ("B3", wait_ownership), ("B4", wait_window), ("B5-receipt", completion_blocked), ("B5-deferred", completion_deferred),
            ("B6", turns), ("B7-new", new_session), ("B7-fork", fork), ("B8", observed_turn_end), ("B9-cascade", cascade_cancel),
            ("B9-refused", refused_cancel), ("B10", resumable_history), ("B11", legacy), ("B12-admission", legacy_work_id),
            ("B12-results", legacy_results), ("B13", independent_input), ("B13-quoted", quoted_request), ("S2", inspect_without_data)]
ROUND2 = [("R2-B1-unknown", write_out_unknown), ("R2-B2-paused", dispatch_paused), ("R2-B3-plugin-gone", cleanup_without_plugin),
          ("R2-B4-withdrawn", client_input_withdrawn), ("R2-B5-refused-start", completion_refused_start),
          ("R2-B5-owned-session", completion_owned_session), ("R2-B5-grandchild", completion_grandchild),
          ("R2-B7-delivered", cancel_delivered), ("R2-B7-release", resume_after_release), ("R2-B9-observed-failure", observed_failure),
          ("R2-B10-wait-all", wait_all_permission), ("R2-B11-resolved", request_resolved),
          ("R2-B11-failed-turn", request_of_failed_turn), ("R2-B12-client", client_cancel), ("R2-B12-operator", operator_cancel),
          ("R2-B13-generation", resume_next_generation), ("live-parent", resume_live_parent)]
ROUND3 = [("R3-B1-cancel", cancel_confirmed), ("R3-B1-respond", answer_submitted), ("R3-B2", journal_fold),
          ("R3-B3", journal_read_admission), ("R3-B4", manifest_schema), ("R3-B5", writing_left_behind),
          ("R3-B6-detach", detach_not_held), ("R3-B6-again", cleanup_again), ("R3-B7", finish_superseded),
          ("R3-B8", refused_after_finish), ("R3-B9", wait_all_after_control), ("R3-B10", request_resolved_natively),
          ("R3-B11", request_per_turn), ("R3-B12", resume_refused), ("R3-B13-refused", fork_refused),
          ("R3-B13-unknown", fork_unknown), ("R3-B14", legacy_takeover_refused), ("R3-B15", operator_reads_failed_record),
          ("R3-B16", observation_stopped)]
ROUND_E = [("E-B1", resumer_finished), ("E-B2", cancelled_during_resume), ("E-B3", answer_refused_after_finish),
           ("E-B4", resolved_before_request), ("E-B5", failed_with_question), ("E-B6", fork_identity_unknown),
           ("E-B7", last_answer_runs)]


UNREAD = delegation_results.scenes(Bench, http, http_json, phone, key, results, texts)
OWNERS = delegation_owners.scenes(Bench, key, request, results, texts, ARMED)
WORKERS = worker_questions.scenes(Bench, results, texts, ARMED)
HANDOFFS = handoffs.scenes(Bench, results, texts, ARMED)
GROUPS = group_turns.scenes(results, texts)
PAUSES = pauses.scenes(Bench, key, request, results, texts, delegated, http, http_json, phone)


def client_delegation_routes(ctx, s):
    """Client answers are tied to the original Work, turn and native permission."""
    with Bench(ctx, s, "client-shares") as b, b.running():
        o, c = b.o, b.connector
        token = phone(o)
        path = "/client/v1"
        shares = path + "/agent-shares"
        s.equal("anonymous clients cannot list instance grants", http(o, "GET", shares)[0], 401)
        s.equal("a pairing alone does not register an instance",
                http_json(o, shares, token)["instances"], [])
        s.equal("connector tokens cannot view personal grants",
                http(o, "GET", shares, b.device["token"])[0], 401)
        s.equal("no provider questions before a grant",
                http_json(o, shares + "/requests", token)["requests"], [])
        body = {"request_id": str(uuid.uuid4()), "option_id": "allow"}
        s.equal("an absent provider permission cannot be answered",
                http(o, "POST", shares + "/requests/1/answer", token, body)[0], 404)
        record, parent, prompt, q = delegated(b)
        c.sent(prompt)
        b.notify(record, "permission-client", request(prompt, "private-native-id"))
        s.behaviour()
        listing = path + "/delegations"
        s.equal("invalid delegation groups are refused", http(o, "GET", listing + "?group=all", token)[0], 422)
        item, = http_json(o, listing, token)["delegations"]
        s.equal("delegation retains original Work", item["work_id"], record)
        pending, = item["delegation"]["pending"]
        s.check("public permission is scoped to one turn",
                pending["permission_id"].isdigit() and pending["answer_at"] == "yuki_or_user")
        timeline = path + "/works/" + parent + "/steps"
        s.equal("zero page size refused", http(o, "GET", timeline + "?limit=0", token)[0], 422)
        steps = http_json(o, timeline + "?limit=1", token)
        s.equal("children match their real parent", [row["work_id"] for row in steps["children"]], [record])
        s.check("private arguments are absent from public steps", "login.py" not in json.dumps(steps["steps"]))
        route = path + "/works/" + record + "/native-requests/" + pending["permission_id"] + "/answer"
        s.equal("foreign Work cannot redirect an answer",
                http(o, "POST", route.replace(record, parent), token, body)[0], 404)
        s.equal("two competing answer representations refused",
                http(o, "POST", route, token, dict(body, response={}))[0], 422)
        first = http_json(o, route, token, body)
        answer = c.take("Client answer dispatched through connector")
        c.sent(answer)
        args = answer["params"]["arguments"]
        s.equal("native dispatch uses original IDs and original answer",
                (args["permission_id"], args["answer"], first["operation_id"]),
                ("private-native-id", "allow", key(answer)))
        s.equal("same Client answer replays its queued receipt", http_json(o, route, token, body),
                dict(first, replay=True))
        s.equal("same request cannot switch options", http(o, "POST", route, token, dict(body, option_id="deny"))[0], 409)
        s.equal("duplicate answers never issue a second control", o.rows(
            "SELECT count(*) FROM work_native_controls WHERE work=? AND intent='respond'", record), [(1,)])
        reply(q, "好的")
    return {"work_id": record, "steps_token": steps["steps_token"], "native_answer": first["operation_id"]}


def acp_cancel_route(ctx, s):
    owner = Owner(ctx, "client-cancel", 63)
    s.watch(owner)
    with owner.svc.running():
        token = phone(owner)
        path = "/client/v1/acp/sessions"
        session = http_json(owner, path, token, {"request_id": str(uuid.uuid4())})["session_id"]
        request_id = str(uuid.uuid4())
        cancel = f"{path}/{session}/requests/{request_id}/cancel"
        s.behaviour()
        s.equal("unknown ACP request never cancelled", http(owner, "POST", cancel, token)[0], 404)
        message = {"text": "only this request", "request_id": request_id}
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                   "X-Yuki-Conversation": session}
        req = urllib.request.Request("http://" + owner.svc.address + "/client/v1/messages",
                                     data=json.dumps(message).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=8) as response:
            original = json.load(response)["data"]
        status, result = http(owner, "POST", cancel, token)
        s.equal("only this ACP session can cancel its prompt", status, 200)
        receipt = result["data"]
        s.equal("cancel returns original event and conversation",
                (receipt["event_id"], receipt["conversation_id"]), (original["event_id"], session))
        s.equal("cancel replay is stable", http(owner, "POST", cancel, token)[1]["data"], receipt)
        s.check("unclaimed ACP request withdrawn", receipt["cancelled"] and not receipt["cancelled_work_ids"])
    return {"event": original["event_id"], "withdrawn": receipt["cancelled"]}


def client_share_revocation(ctx, s):
    """Real Host and authenticated wire 5 directory, with an isolated connector peer."""
    from tests.peers.personal.wire4 import Daemon

    with Bench(ctx, s, "client-shared-record") as b, b.running():
        o, c = b.o, b.connector
        provider = str(uuid.uuid4())
        o.op("person", "create", provider)

        def pair(purpose):
            code = o.op("personal", "issue", provider, str(uuid.uuid4()), purpose)["code"]
            route = "/client/v1/pair" if purpose == "chat" else "/agents/v1/pair"
            return http_json(o, route, body={"code": code, "device_label": "sharing fixture"})

        token = pair("chat")["token"]
        recipient = phone(o)
        b.device = pair("connector")
        b.link()
        address, port = o.svc.address.rsplit(":", 1)
        with closing(Daemon((address, int(port)), b.device["token"])) as peer:
            peer.send(dict(type="hello", protocol_version=5, device_id=b.mine,
                           instances=[dict(id="local", label="fixture", driver="test", capabilities=[])]))
            peer.send({"type": "ping"})
            s.equal("resource owner publishes a real directory", peer.receive(), {"type": "pong"})
            shares = "/client/v1/agent-shares"
            instance, = http_json(o, shares, token)["instances"]
            published = http_json(o, shares, token, dict(instance_id=instance["instance_id"],
                                  grantee_person_id=o.actor, label="private", request_id=str(uuid.uuid4())))
            records, parent, prompts, q = b.started("delegate one task", ("isolated grant",
                                            {"executor": {"device": b.mine, "agent": instance["instance_id"]}}))
            record, = records
            prompt, = prompts
            s.behaviour()
            b.notify(record, "first-approval", request(prompt, "p1"))
            requests = http_json(o, shares + "/requests", token)["requests"]
            s.equal("owner receives only its resource question", [r["grant_id"] for r in requests], [published["id"]])
            revoke = shares + "/" + published["id"] + "/revoke"
            data = {"request_id": str(uuid.uuid4())}
            s.equal("recipient cannot revoke another person's grant", http(o, "POST", revoke, recipient, data)[0], 404)
            original = http_json(o, revoke, token, data)
            s.equal("the live parent was told without a native stop",
                    (original["told_records"], len(original["denied"]), original["stopped"]), (1, 1, []))
            denial = c.take("pending resource approval is denied")
            s.equal("the original native prompt is denied", denial["params"]["arguments"]["answer"], "deny")
            c.sent(denial)
            s.equal("replaying revocation does not resend a notice", http_json(o, revoke, token, data), original)
            again = http_json(o, revoke, token, {"request_id": str(uuid.uuid4())})
            s.equal("different request key does not repeat delivery", again["told_records"], 0)
            notices = o.rows("SELECT body FROM work_mail WHERE work=? AND kind='external_agent_share_ended'", parent)
            s.equal("one notification is bound to its original child", [json.loads(r[0])["work_id"] for r in notices], [record])
            b.notify(record, "denied-receipt", {"kind": "control_receipt", "control": key(denial),
                                                "outcome": "rejected", "status": "withheld-native-result"})
            s.equal("a late refusal keeps only its lifecycle outcome", o.rows(
                "SELECT receipt FROM work_native_controls WHERE key=?", key(denial)), [('{"outcome":"rejected"}',)])
            b.notify(record, "late", request(prompt, "new-question"))
            s.equal("no new or reopened approval after revoke", o.rows(
                "SELECT count(*) FROM work_delegation_requests WHERE work=? AND answer_state='open'", record), [(0,)])
            more = {"request_id": str(uuid.uuid4()), "text": "must not queue"}
            s.equal("no new inputs after revocation", http(o, "POST", f"/client/v1/works/{record}/inputs",
                                                           recipient, more)[0], 409)
            b.notify(record, "finished", {"kind": "turn_end", "control": key(prompt), "text": "withheld-native-result"})
            s.equal("the native end settles without exposing its later result", o.rows(
                "SELECT status,coalesce(summary,'') FROM work_nodes WHERE id=?", record), [("completed", "")])
            s.equal("later native content never enters the timeline", o.rows(
                "SELECT count(*) FROM work_delegation_events e JOIN work_protocol_objects p ON p.digest=e.object "
                "WHERE e.work=? AND (p.body LIKE '%withheld-native-result%' OR p.body LIKE '%new-question%')",
                record), [(0,)])
            reply(q, "好的")
    return {"record": record, "parent": parent, "notices": len(notices)}


def acp_batch_cancel(ctx, s):
    """Cancel each position in an admitted merge without spending its sibling's input."""
    owner = Owner(ctx, "client-merged-acp", 63)
    s.watch(owner)
    path = "/client/v1/acp/sessions"
    with Recorder() as model:
        owner.config(model, binding=False)
        cfg = owner.svc.data / "yuki.toml"
        cfg.write_text(cfg.read_text().replace("merge_ms=2", "merge_ms=2500"))
        with owner.svc.running():
            token = phone(owner)
            for remove in (0, 1):
                session = http_json(owner, path, token, {"request_id": str(uuid.uuid4())})["session_id"]
                headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                           "X-Yuki-Conversation": session}
                messages = [{"request_id": str(uuid.uuid4()), "text": f"batch-{remove}-prompt-{n}"} for n in (0, 1)]
                ids = []
                for message in messages:
                    req = urllib.request.Request("http://" + owner.svc.address + "/client/v1/messages",
                                                 data=json.dumps(message).encode(), headers=headers, method="POST")
                    with urllib.request.urlopen(req, timeout=8) as response:
                        ids.append(json.load(response)["data"]["event_id"])
                s.until("both prompts are pending on one owner", owner, lambda: owner.rows(
                    "SELECT execution FROM main_inputs WHERE event IN (?,?) AND consumed=0 "
                    "GROUP BY execution HAVING count(*)=2", *ids))
                s.behaviour()
                cancel = f"{path}/{session}/requests/{messages[remove]['request_id']}/cancel"
                code, result = http(owner, "POST", cancel, token)
                s.equal("the targeted pending input is withdrawn", (code,result["data"]["cancelled"]), (200,True))
                s.equal("same cancellation keeps its original receipt", http(owner,"POST",cancel,token)[1],result)
                wire, q = s.wire("the surviving ACP input alone reaches Main", owner, model)
                text = str(wire["messages"][-1]["content"])
                s.check("only the survivor is the current prompt", messages[1-remove]["text"] in text
                        and messages[remove]["text"] not in text)
                reply(q, "ok")
                owner.finished(ids[1-remove])
                s.equal("the original input has a separate held claim", owner.rows(
                    "SELECT state,cancelled FROM executions WHERE source=?", ids[remove]), [("held",1)])
    return {"positions": [0, 1]}


def run(ctx):
    found, outcomes, kept = {}, {}, {}

    def play(name, scenario):
        s = Scenario(ctx, name)
        try:
            found[name] = scenario(ctx, s)
            s.kept()
            outcomes[name] = {"passed": True}
        except Exception as error:
            first = str(error) if isinstance(error, CaseFailure) else f"{type(error).__name__}: {error}"
            outcomes[name] = {"passed": False, "phase": s.phase, "first_failure": first}
        kept[name] = {"checkpoints": s.checkpoints, "broken": s.broken}

    # The crash children share their barrier files, so these run one after another. Each of the later ones has an owner,
    # a store and a model of its own and kills nothing: four of them run side by side.
    for name, scenario in [("review", review), ("contract", contract)] + K00 + REVIEWED + ROUND2 + ROUND3 + ROUND_E + [
            ("client-delegations", client_delegation_routes), ("client-acp-cancel", acp_cancel_route),
            ("client-share-revocation", client_share_revocation), ("client-acp-batch", acp_batch_cancel)]:
        play(name, scenario)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda scene: play(*scene), UNREAD + OWNERS + WORKERS + HANDOFFS + GROUPS + PAUSES + qq_typing.scenes()))
    ctx.write("scenarios.json", outcomes)
    ctx.write("invariants.json", kept)
    failed = [name for name, outcome in outcomes.items() if not outcome["passed"]]
    if failed:
        raise CaseFailure("scenarios failed: " + ", ".join(failed))
    ctx.write("domain-source-review.json", found["review"])
    ctx.write("delegation-host-contract.json", {"start_subtask": found["contract"]["start_subtask"],
                                                "write_out": found["contract"]["write_out"],
                                                "query": found["B1-crash"]["query"],
                                                "observation": found["K00-4"]})
    ctx.write("control-commit-barriers.json", {**found["K00-2"], "run_waiting_for_you": found["K00-3"],
                                               "late_event": found["contract"]["late"]})
    ctx.write("delegation-review.json", found["contract"]["result_boundary"])
    ctx.write("protocol-ref-gc.json", {**found["K00-5"], "resumable_record_kept": found["B10"]["kept"]})
    return {"admission": found["K00-1"], "scenarios": outcomes, "segments": "retired: one root budget, no segment cut",
            "v4_reader": found["B11"]}
