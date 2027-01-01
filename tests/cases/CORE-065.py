"""Purpose-level fallback, request kinds and refusal classes on the real owner and loopback peers."""

import hashlib
import itertools
import json
import os
import queue
import socket
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tests.harness import bridge_search, drawing, model_fallback, model_provider, model_switch, model_wire, native_sends
from tests.harness.compact import Owner, call, reply
from tests.harness.service import Service, previous_schema
from tests.peers.chat.recorder import Recorder

TASKS = ("chat_agent", "memory_extraction", "memory_self_reflection", "memory_dream",
         "plugin_agent_session", "utility_structured")
QUOTA = {"error": {"type": "insufficient_quota", "code": "credit_balance_exhausted",
                   "message": "fixture quota"}}
USAGE = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}


def sha(raw):
    return hashlib.sha256(raw if isinstance(raw, bytes) else raw.encode()).hexdigest()


def closed_port():
    with closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def base(http):
    return http.url.removesuffix("/chat/completions")


def arrival(http, timeout=12):
    try:
        return http.receive(timeout=timeout)
    except queue.Empty:
        return None


class Cutter:
    """Reads one whole request, then closes the connection before any status line."""

    def __init__(self):
        self.requests = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.sock.close()

    @property
    def url(self):
        return "http://127.0.0.1:" + str(self.sock.getsockname()[1]) + "/v1"

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                head, _, body = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                while len(body) < length:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    body += chunk
                self.requests.append(body)


class Silent:
    """A TCP listener nobody answers, to show whether anything connected to it."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.sock.close()

    @property
    def port(self):
        return self.sock.getsockname()[1]

    def connected(self):
        self.sock.settimeout(0.2)
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return False
        conn.close()
        return True


def toml(value):
    if isinstance(value, dict):
        return "{" + ", ".join(f"{key} = {toml(item)}" for key, item in value.items()) + "}"
    return json.dumps(value)


def profile_owner(ctx, name, http, profiles, fallbacks, extra="", routes=None):
    """An owner whose Main reads the model profile file: profiles maps id -> (base_url, model[, fields]),
    where fields override the profile's defaults; extra is appended to the [main] section, and routes names
    the head of a task that is not the first profile."""
    owner = Owner(ctx, name, 20)
    owner.config(http, extra)
    settings = owner.svc.data / "yuki.toml"
    settings.write_text('model_profiles_file="model_profiles.toml"\n' + settings.read_text())
    lines = ["schema_version = 3"]
    for pid, (url, model, *more) in profiles.items():
        fields = {"protocol": "chat_completions", "timeout_seconds": 10.0, **(more[0] if more else {})}
        provider = fields.pop("provider", "fixture")
        capabilities = fields.pop("capabilities", ["tools"])
        lines += [f"[profiles.{pid}]", f'provider = "{provider}"', f'base_url = "{url}"',
                  'api_key_env = "FALLBACK_FIXTURE_KEY"', f'model = "{model}"', "max_retries = 0",
                  "default_temperature = 0.4", "default_max_output_tokens = 128", 'thinking_mode = "disabled"',
                  f"capabilities = {json.dumps(capabilities)}"]
        lines += [f"{key} = {toml(value)}" for key, value in fields.items()]
    lines.append("[routes]")
    head = next(iter(profiles))
    lines += [f'{task} = "{(routes or {}).get(task, head)}"' for task in TASKS]
    if fallbacks:
        lines.append("[fallbacks]")
        lines += [f"{task} = {json.dumps(chain)}" for task, chain in fallbacks.items()]
    (owner.svc.data / "model_profiles.toml").write_text("\n".join(lines) + "\n")
    secret = owner.svc.data / "model_profiles.secrets.json"
    secret.write_text(json.dumps({"version": 1, "keys": {"FALLBACK_FIXTURE_KEY": "fixture-key"}}))
    secret.chmod(0o600)
    return owner


def shape(value):
    """A request or chain id with its run-specific parts replaced, for evidence."""
    if value is None:
        return None
    if ":logical:" in value:
        return "<execution>:logical:" + value.rsplit(":", 1)[1]
    if value.startswith("main:"):
        return "main:<execution>"
    return value.split(":")[0] + ":<compaction>"


def execution(owner, event):
    return owner.rows("SELECT id FROM executions WHERE source=?", event)[0][0]


def attempts(owner, logical):
    return owner.rows("SELECT ordinal,hop,profile_id,state,status_code,refusal,not_accepted FROM model_attempts "
                      "WHERE logical=? ORDER BY ordinal", logical)


def contract(owner, exec_id):
    value = owner.rows("SELECT c.value FROM core_meta c JOIN activations a ON c.key='model-profile-contract:'||a.profile_contract "
                       "WHERE a.id=?", "main:" + exec_id)[0][0]
    return json.loads(value)


def inspect(owner, logical, label):
    return owner.svc.command("operator", "model", "inspect", logical,
                             name=f"command operator model inspect {label} succeeds")


def walk(ctx, evidence):
    """Fail condition 1: a refusal before acceptance moves on, in the configured order, on one root. A request
    that carries no provider state walks the chain again from the head, and each hop reserves its own body."""
    dead = closed_port()
    backup_model = "backup-model-with-a-longer-name"
    chain = ["mid", "backup"]
    with Recorder() as head, Recorder() as backup:
        owner = profile_owner(ctx, "fallback-walk", head, {
            "head": (base(head), "head-model"),
            "mid": (f"http://127.0.0.1:{dead}/v1", "mid-model"),
            "backup": (base(backup), backup_model),
        }, {"chat_agent": chain, "memory_dream": chain})
        with owner.svc.running():
            event = owner.human("fallback walk source")
            raw, q = head.receive()
            q.put((QUOTA, 0, 429))
            got = arrival(backup)
            ctx.check("a definite refusal moves the logical request to the next profile in order", got is not None)
            braw, bq = got
            bq.put(({"choices": [{"message": {"role": "assistant", "content": None,
                                              "tool_calls": [call("walk-send", "send", {"text": "walk delivery"})]},
                                  "finish_reason": "tool_calls"}], "usage": USAGE}, 0))
            again = arrival(head, 8)
            ctx.write("fallback-walk-next.json", {"head": again is not None, "backup": not backup.wires.empty()})
            ctx.check("a request that carries no provider state walks its chain again from the head", again is not None)
            raw1, q = again
            q.put((QUOTA, 0, 429))
            got = arrival(backup)
            ctx.check("the next request moves along the chain as the first did", got is not None)
            braw1, bq = got
            bq.put(({"choices": [{"message": {"role": "assistant", "content": "backup answer"},
                                  "finish_reason": "stop"}], "usage": USAGE}, 0))
            owner.finished(event)
            exec_id = execution(owner, event)
            logical = exec_id + ":logical:0"
            rows = attempts(owner, logical)
            walked = [(0, "head", "rejected", "quota_exhausted", 1), (1, "mid", "rejected", "connect_failed", 1)]
            ctx.equal("fallback hops run in the configured order, each after a definite refusal",
                      [(r[1], r[2], r[3], r[5], r[6]) for r in rows], walked + [(2, "backup", "paired", None, 0)])
            ctx.equal("the next request walks the same order from the head",
                      [(r[1], r[2], r[3], r[5], r[6]) for r in attempts(owner, exec_id + ":logical:1")],
                      walked + [(2, "backup", "response", None, 0)])
            ctx.equal("a refused connection carries no status and reached no peer", (rows[1][4], head.wires.empty()),
                      (None, True))
            ctx.equal("the fallback hop sends the head's logical bytes under its own model",
                      {**json.loads(raw), "model": backup_model}, json.loads(braw))
            snapshot = inspect(owner, logical, "<fallback logical>")
            ctx.equal("the Main logical request records its kind and chain",
                      (snapshot["request_kind"], snapshot["request_chain"]), ("main", "main:" + exec_id))
            hops = snapshot["physical_attempts"]
            ctx.equal("each physical attempt names its usage source",
                      [h["usage_source"] for h in hops], ["missing", "not_sent", "reported"])
            ctx.check("the head attempt carries the route revision and each fallback its own profile's",
                      hops[0]["revision"] == snapshot["profile_contract"]
                      and len({h["revision"] for h in hops}) == 3
                      and all(h["revision"].startswith("chat-v1:") for h in hops))
            usage = owner.svc.command("operator", "model", "usage", snapshot["root"],
                                      name="command operator model usage <fallback root> succeeds")
            ctx.equal("every physical dispatch of the chain spends the same root budget",
                      (usage["reserved_requests"], usage["attempts"]), (6, 6))
            # Each hop reserves its own body's bytes and output bound. The closed port's body is the head's
            # with its model swapped, and the backup's model name is the longer one.
            units = sum(2 * len(h.encode()) - len("head-model") + len("mid-model") + len(b.encode()) + 3 * 128
                        for h, b in ((raw, braw), (raw1, braw1)))
            ctx.write("fallback-walk-units.json", {"reserved_units": usage["reserved_units"], "bodies": units})
            ctx.equal("each hop reserves the units of the body it sends", usage["reserved_units"], units)
            frozen = contract(owner, exec_id)
            ctx.equal("the frozen Main contract carries the ordered chain",
                      [f["profile_binding"]["id"] for f in frozen["profile_binding"]["fallbacks"]], chain)
            facts = owner.op("profiles", "fallbacks")
            ctx.equal("the fallback fact reports that a fallback answered last", facts.get("model_fallback:chat_agent"),
                      {"chain": ["head"] + chain, "healthy": False, "state": "backup", "durable": True})
            ctx.equal("a purpose sharing the chain reads only its own answers", facts,
                      {"model_fallback:chat_agent": facts.get("model_fallback:chat_agent"),
                       "model_fallback:memory_dream": {"chain": ["head"] + chain, "healthy": None, "state": "unknown",
                                                       "durable": True}})
        evidence["walk"] = {
            "chain": ["head"] + chain,
            "attempts": [dict(h, request_sha256=digest) for h, digest in zip(hops, [sha(raw), None, sha(braw)])],
            "next_request": [sha(raw1), None, sha(braw1)],
            "root": {"reserved_requests": usage["reserved_requests"], "attempts": usage["attempts"],
                     "reserved_units": usage["reserved_units"]},
        }


def main_head(ctx):
    """The head of a chained Main passes the rule every hop passes: a structured request whose schema mode the
    head does not declare is the request's local error (oracle executor L588-618), held before anything is sent."""
    schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
    with Recorder() as head, Recorder() as backup:
        owner = profile_owner(ctx, "fallback-main-head", head, {
            "head": (base(head), "head-model"),
            "backup": (base(backup), "backup-model", {"capabilities": ["tools", "structured_output"]}),
        }, {"chat_agent": ["backup"]})
        with owner.svc.running():
            entry = owner.op("entry", "private", owner.user["assignment"], owner.bot["assignment"])["entry"]
            owner.op("main", "register", "plugin", "head-source", entry)
            exec_id = owner.op("main", "trigger", "head-source", "structured", json.dumps(
                {"text": "structured head", "structured": {"mode": "json_schema", "schema": schema}}))["execution"]
            held = poll(lambda: owner.rows("SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t "
                                           "ON t.execution=x.id WHERE x.id=?", exec_id),
                        [("held", "model_capability_unavailable")])
            sent = arrival(head, 2) or arrival(backup, 1)
            if sent:
                sent[1].put((QUOTA, 0, 429))
            ctx.write("main-head-refusal.json", {"held": held, "sent": sent is not None})
            ctx.equal("a chained Main head that does not declare the request's schema mode holds it locally, unsent",
                      (held, sent is None), ([("held", "model_capability_unavailable")], True))


def gemini_text(text):
    return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": text}]}}]}


def gemini_peer(model):
    return Recorder(f"/v1beta/models/{model}:generateContent")


def gemini_root(http):
    return f"http://127.0.0.1:{http.server.server_port}/v1beta"


def continuation(ctx, evidence):
    """The hop whose answer carries provider state serves every request that carries it, the private
    compaction in its own activation included."""
    with gemini_peer("head-model") as head, gemini_peer("backup-model") as backup:
        owner = profile_owner(ctx, "fallback-continuation", head, {
            "head": (gemini_root(head), "head-model", {"protocol": "gemini"}),
            "backup": (gemini_root(backup), "backup-model", {"protocol": "gemini"}),
        }, {"chat_agent": ["backup"]}, "compact_soft_tokens=1\n")
        with owner.svc.running():
            event = owner.human("continuation source")
            _, q = head.receive()
            q.put((QUOTA, 0, 429))
            _, bq = backup.receive()
            signed = {"functionCall": {"name": "get", "args": {"target": "continuation lookup"}, "id": "signed-call"},
                      "thoughtSignature": "fallback-signature"}
            bq.put(({"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [signed]}}]}, 0))
            private = arrival(backup, 8)
            ctx.write("continuation.json", {"backup": private is not None, "head": not head.wires.empty(),
                                            "compaction": private is not None and "[Host 上下文压缩要求]" in private[0]})
            ctx.check("a private compaction carrying a fallback's provider state goes to that fallback",
                      private is not None and head.wires.empty())
            raw, q = private
            ctx.check("that compaction carries the signed part it continues",
                      "[Host 上下文压缩要求]" in raw and "fallback-signature" in raw)
            q.put((gemini_text("continuation checkpoint"), 0))
            got = arrival(head, 8)
            ctx.check("once the compaction removed the fallback's provider state, the next Main request walks "
                      "from the head", got is not None and backup.wires.empty())
            if got is None:
                got = backup.receive()
            ctx.check("that request no longer carries the fallback's signed part", "fallback-signature" not in got[0])
            got[1].put((gemini_text("continuation done"), 0))
            owner.finished(event)
            hops = owner.rows("SELECT r.request_kind,t.hop,t.profile_id FROM model_attempts t JOIN model_requests r "
                              "ON r.id=t.logical JOIN activations a ON a.id=r.activation WHERE a.execution=? "
                              "ORDER BY t.rowid", execution(owner, event))
            ctx.equal("only the requests that carried the fallback's provider state went to it alone", hops,
                      [("main", 0, "head"), ("main", 1, "backup"), ("execution_compact", 1, "backup"),
                       ("main", 0, "head")])
        evidence["continuation"] = {"protocol": "gemini", "chain": ["head", "backup"],
                                    "attempts": [{"kind": k, "hop": h, "profile_id": p} for k, h, p in hops]}


def owner_limit(ctx, evidence):
    """A request that carries a fallback's provider state is checked against that fallback's own input limit,
    not its head's."""
    with gemini_peer("head-model") as head, gemini_peer("backup-model") as backup:
        owner = profile_owner(ctx, "fallback-owner-limit", head, {
            "head": (gemini_root(head), "head-model", {"protocol": "gemini"}),
            "backup": (gemini_root(backup), "backup-model", {"protocol": "gemini", "max_input_tokens": 60000}),
        }, {"chat_agent": ["backup"]})
        with owner.svc.running():
            event = owner.human("owner limit source")
            _, q = head.receive()
            q.put((QUOTA, 0, 429))
            got = arrival(backup, 8)
            ctx.check("a request within the fallback's own limit is sent to it", got is not None)
            signed = {"functionCall": {"name": "get", "args": {"target": "owner limit lookup"}, "id": "limit-call"},
                      "thoughtSignature": "limit-signature"}
            got[1].put(({"candidates": [{"finishReason": "STOP", "content": {
                "role": "model", "parts": [{"text": "x" * 400000}, signed]}}]}, 0))
            later = sent = arrival(backup, 8)
            while sent:
                sent[1].put((QUOTA, 0, 429))
                sent = arrival(backup, 3)
            exec_id = execution(owner, event)
            owner.until(lambda: owner.rows("SELECT state FROM executions WHERE id=?", exec_id) == [("held",)])
            held = owner.rows("SELECT diagnostic FROM main_turns WHERE execution=?", exec_id)
            ctx.write("owner-limit.json", {"backup_after": later is not None, "head_after": not head.wires.empty(),
                                           "diagnostic": held})
            ctx.equal("a request past its fallback's own limit is held on that fallback, never sent past it",
                      (later is None, head.wires.empty(), held), (True, True, [("model_request_capacity",)]))
        evidence["owner_limit"] = {"max_input_tokens": 60000, "sent_past_limit": later is not None,
                                   "diagnostic": held[0][0] if held else None}


def owner_replay(ctx, evidence):
    """A private compaction plans over the turns its fallback answered, replayed with that fallback's own rules:
    an OpenAI head drops reasoning on replay, the fallback keeps it."""
    with Recorder() as head, Recorder() as backup:
        owner = profile_owner(ctx, "fallback-owner-replay", head, {
            "head": (base(head), "head-model", {"provider": "openai"}),
            "backup": (base(backup), "backup-model"),
        }, {"chat_agent": ["backup"]}, "compact_soft_tokens=1\n")
        with owner.svc.running():
            event = owner.human("owner replay source")
            _, q = head.receive()
            q.put((QUOTA, 0, 429))
            _, bq = backup.receive()
            bq.put(({"choices": [{"message": {"role": "assistant", "content": None,
                                              "reasoning_content": "fallback reasoning",
                                              "tool_calls": [call("replay-get", "get", {"target": "replay lookup"})]},
                                  "finish_reason": "tool_calls"}], "usage": USAGE}, 0))
            got = arrival(backup, 8)
            private = got is not None and "[Host 上下文压缩要求]" in got[0]
            ctx.write("owner-replay.json", {"compaction": private, "head": not head.wires.empty()})
            ctx.check("a private compaction plans over the fallback's own replay of its reasoning turn",
                      private and "fallback reasoning" in got[0] and head.wires.empty())
            while got is not None:
                got[1].put(({"choices": [{"message": {"role": "assistant", "content": "replay answer"},
                                          "finish_reason": "stop"}], "usage": USAGE}, 0))
                got = arrival(backup, 4)
            owner.finished(event)
        evidence["owner_replay"] = {"compaction_on_fallback": private}


def cross_protocol(ctx, evidence):
    """A Main request that carries no provider state walks to a fallback of another protocol, which gets a body
    of its own protocol built from the logical request."""
    with Recorder() as head, Recorder("/v1/responses") as responses:
        owner = profile_owner(ctx, "fallback-cross", head, {
            "head": (base(head), "head-model"),
            "responses": (responses.url.removesuffix("/responses"), "responses-model", {"protocol": "responses"}),
        }, {"chat_agent": ["responses"]})
        with owner.svc.running():
            event = owner.human("cross protocol source")
            raw, q = head.receive()
            q.put((QUOTA, 0, 429))
            got = arrival(responses, 8)
            body = json.loads(got[0]) if got else {}
            ctx.check("a stateless Main request walks to a fallback of another protocol, in that protocol's body",
                      body.get("model") == "responses-model" and "messages" not in body and bool(body.get("input"))
                      and bool(body.get("tools")) and body.get("instructions") is not None)
            if got:
                got[1].put(({"id": "resp_main", "object": "response", "status": "completed",
                             "output": [{"type": "message", "role": "assistant",
                                         "content": [{"type": "output_text", "text": "cross answer"}]}],
                             "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}}, 0))
                owner.finished(event)
            exec_id = execution(owner, event)
            rows = attempts(owner, exec_id + ":logical:0")
            ctx.equal("the Responses fallback answers the Main request after the Chat head's refusal",
                      [(r[1], r[2], r[3]) for r in rows], [(0, "head", "rejected"), (1, "responses", "response")])
        evidence["cross_protocol"] = {"chain": ["head", "responses"], "head_sha256": sha(raw),
                                      "fallback_sha256": sha(got[0]) if got else None}


EXTRACTION = ('\n[extraction]\nmode="{mode}"\ntrigger_count=1\n[extraction.profile]\nendpoint="{url}"\n'
              'model="unused-flat-profile"\nname="Yuki"\nmerge_ms=0\nroot_slots=4\nmax_input_units=300000\n'
              'max_output=4096\n')
CLAIMS = json.dumps({"claims": []})


def extraction_owner(ctx, name, head, profiles, chain, extra="", mode="json_schema"):
    owner = profile_owner(ctx, name, head, profiles, {"memory_extraction": chain}, extra)
    with (owner.svc.data / "yuki.toml").open("a") as settings:
        settings.write(EXTRACTION.format(url=head.url, mode=mode))
    return owner


def poll(read, expected, timeout=12):
    """What read() returns once it equals expected, or its last value when the time runs out."""
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if value == expected or time.monotonic() > deadline:
            return value
        time.sleep(0.05)


USAGE_TOKEN = "fixture-usage-065-0000000000000000000000"


def usage_reader(owner):
    """Lets the Admin usage query read this owner; the token is the environment's USAGE_READER."""
    settings = owner.svc.data / "yuki.toml"
    settings.write_text('operator_registry_file="operators.toml"\n' + settings.read_text())
    (owner.svc.data / "operators.toml").write_text(
        '[[operators]]\nprincipal_id="00000000-0000-4000-8000-000000000651"\ntoken_env="USAGE_READER"\n'
        'capabilities=["control.config.file.content.read"]\n')
    return {**os.environ, "USAGE_READER": USAGE_TOKEN}


def admin_usage(owner, **query):
    end = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    path = "/admin/v1/models/stats?" + urlencode({"range": "24h", "timezone": "UTC", "end": end, **query})
    request = Request("http://" + owner.svc.address + path, headers={"Authorization": "Bearer " + USAGE_TOKEN})
    try:
        with urlopen(request, timeout=10) as answer:
            return answer.status, json.load(answer)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def extraction_chain(ctx, evidence):
    """An extraction chain records its own head, skips unsent the hops its purpose may not reach or that cannot
    hold the request, reserves each sent hop from its own body, and a Responses fallback gets its own body."""
    events = card_module(ctx, "CORE-050")
    # Every hop declares the json_schema mode the extraction's Task needs, so each fallback is skipped for the
    # reason its check names.
    schema = ["tools", "structured_output"]
    with Recorder() as head, Recorder() as small, Recorder() as backup, Silent() as remote:
        # Main may reach HTTPS endpoints; extraction keeps its own loopback-only permission.
        owner = extraction_owner(ctx, "fallback-extraction", head, {
            "head": (base(head), "head-model", {"capabilities": schema}),
            "remote": (f"https://127.0.0.1:{remote.port}/v1", "remote-model", {"capabilities": schema}),
            "small": (base(small), "small-model", {"max_input_tokens": 8, "capabilities": schema}),
            "backup": (base(backup), "backup-model", {"capabilities": schema}),
        }, ["remote", "small", "backup"], "allow_remote=true\n")
        with owner.svc.running(environment=usage_reader(owner)):
            events.event(owner, "extract-chain", "Extraction chain fact")
            raw, q = head.receive()
            logical = owner.rows("SELECT logical FROM extraction_batches")[0][0]
            q.put((QUOTA, 0, 429))
            owner.until(lambda: owner.rows("SELECT 1 FROM model_attempts WHERE logical=? AND ordinal=0 "
                                           "AND state='rejected'", logical))
            first = owner.rows("SELECT profile_id,provider,model FROM model_attempts WHERE logical=? AND ordinal=0",
                               logical)
            ctx.write("extraction-head.json", first)
            ctx.equal("the extraction's first attempt names its own frozen profile, provider and model", first,
                      [("head", "fixture", "head-model")])
            braw, bq = backup.receive()
            bq.put(({"choices": [{"message": {"role": "assistant", "content": CLAIMS}, "finish_reason": "stop"}],
                     "usage": USAGE}, 0))
            owner.until(lambda: owner.rows("SELECT count(*) FROM extraction_batches WHERE state='committed'") == [(1,)])
            ctx.equal("a hop the extraction may not reach and one that cannot hold its request are skipped unsent",
                      (remote.connected(), small.wires.empty()), (False, True))
            rows = attempts(owner, logical)
            ctx.equal("only the hops that were sent leave attempts", [(r[1], r[2], r[3], r[5], r[6]) for r in rows],
                      [(0, "head", "rejected", "quota_exhausted", 1), (3, "backup", "response", None, 0)])
            snapshot = inspect(owner, logical, "<extraction logical>")
            usage = owner.svc.command("operator", "model", "usage", snapshot["root"],
                                      name="command operator model usage <extraction root> succeeds")
            ctx.equal("skipped hops spend nothing and each sent hop reserves its own body",
                      (usage["reserved_requests"], usage["reserved_units"]),
                      (2, len(raw.encode()) + 128 + len(braw.encode()) + 128))
            status, stats = admin_usage(owner, group_by="task")
            tasks = sorted(g["task"] for g in stats.get("data", {}).get("groups", []))
            ctx.write("extraction-usage-by-task.json", {"status": status, "tasks": tasks})
            ctx.equal("Admin usage by purpose reads each request's own purpose", (status, tasks),
                      (200, ["memory_extraction"]))
    with Recorder() as head, Recorder() as plain, Recorder("/v1/responses") as responses:
        owner = extraction_owner(ctx, "fallback-extraction-responses", head, {
            "head": (base(head), "head-model", {"capabilities": schema}),
            "plain": (base(plain), "plain-model"),
            "responses": (responses.url.removesuffix("/responses"), "responses-model",
                          {"protocol": "responses", "capabilities": ["tools", "structured_output"]}),
        }, ["plain", "responses"])
        with owner.svc.running():
            events.event(owner, "extract-responses", "Responses fallback fact")
            _, q = head.receive()
            q.put((QUOTA, 0, 429))
            sent = arrival(plain, 3)
            ctx.check("a fallback that does not declare the Task's schema mode is skipped unsent", sent is None)
            if sent:
                sent[1].put((QUOTA, 0, 429))
            rraw, rq = responses.receive()
            body = json.loads(rraw)
            ctx.check("a Responses fallback of a Chat head gets a Responses body of its own",
                      body["model"] == "responses-model" and "messages" not in body and body["input"]
                      and body["text"]["format"]["type"] == "json_schema")
            rq.put(({"id": "resp_claims", "object": "response", "status": "completed",
                     "output": [{"type": "message", "role": "assistant",
                                 "content": [{"type": "output_text", "text": CLAIMS}]}],
                     "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}}, 0))
            owner.until(lambda: owner.rows("SELECT count(*) FROM extraction_batches WHERE state='committed'") == [(1,)])
            logical = owner.rows("SELECT logical FROM extraction_batches")[0][0]
            ctx.equal("the batch commits from the Responses fallback's answer",
                      [(r[1], r[2], r[3]) for r in attempts(owner, logical)],
                      [(0, "head", "rejected"), (2, "responses", "response")])
    # B6: a head whose own wire options drop tool_choice; its fallback restores it from the Task.
    with Recorder() as head, Recorder() as backup:
        owner = extraction_owner(ctx, "fallback-extraction-choice", head, {
            "head": (base(head), "head-model", {"provider": "deepseek", "structured_output_mode": "function_tool"}),
            "backup": (base(backup), "backup-model", {"provider": "openai"}),
        }, ["backup"])
        with owner.svc.running():
            events.event(owner, "extract-choice", "Forced tool choice fact")
            craw, q = head.receive()
            ctx.check("the head's own wire options drop the forced tool choice", "tool_choice" not in json.loads(craw))
            q.put((QUOTA, 0, 429))
            choice_raw, bq = backup.receive()
            ctx.equal("a fallback restores the Task's forced tool choice from the logical request",
                      json.loads(choice_raw).get("tool_choice"), {"type": "function", "function": {"name": "emit_result"}})
            bq.put(({"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "emit", "type": "function", "function": {"name": "emit_result", "arguments": CLAIMS}}]},
                "finish_reason": "tool_calls"}], "usage": USAGE}, 0))
            owner.until(lambda: owner.rows("SELECT count(*) FROM extraction_batches WHERE state='committed'") == [(1,)])
    # The head passes the rule every fallback passes: one that does not declare the Task's schema mode is the
    # extraction's local error, before anything is reserved or sent (oracle executor L588-618).
    with Recorder() as head, Recorder() as backup:
        owner = extraction_owner(ctx, "fallback-extraction-head", head, {
            "head": (base(head), "head-model"),
            "backup": (base(backup), "backup-model", {"capabilities": schema}),
        }, ["backup"])
        with owner.svc.running():
            events.event(owner, "extract-head", "Head refusal fact")
            batch = poll(lambda: owner.rows("SELECT state,diagnostic FROM extraction_batches"),
                         [("held", "model_capability_unavailable")])
            sent = arrival(head, 2) or arrival(backup, 1)
            if sent:
                sent[1].put((QUOTA, 0, 429))
            paid = owner.rows("SELECT count(*) FROM model_attempts")
            ctx.write("extraction-head-refusal.json", {"batch": batch, "sent": sent is not None, "attempts": paid})
            ctx.equal("a head that does not declare the Task's schema mode is a local error, and nothing is sent",
                      (batch, sent is None, paid), ([("held", "model_capability_unavailable")], True, [(0,)]))
    # text_json: a hop that does not declare structured output is asked for JSON in the prompt alone, as the oracle
    # asks every hop (structured.py L132-155), Messages among them, which has no plain JSON format.
    with Recorder() as head, Recorder("/v1/messages") as messages, Recorder() as plain:
        owner = extraction_owner(ctx, "fallback-extraction-text-json", head, {
            "head": (base(head), "head-model", {"capabilities": schema}),
            "messages": (messages.url.removesuffix("/messages"), "messages-model",
                         {"protocol": "anthropic_messages", "capabilities": schema}),
            "plain": (base(plain), "plain-model"),
        }, ["messages", "plain"], mode="text_json")
        with owner.svc.running():
            events.event(owner, "extract-text-json", "Text JSON fact")
            hraw, q = head.receive()
            q.put((QUOTA, 0, 429))
            second = arrival(messages, 8)
            mbody = json.loads(second[0]) if second else {}
            if second:
                second[1].put((QUOTA, 0, 429))
            got = arrival(plain, 8)
            tbody = json.loads(got[0]) if got else {}
            ctx.write("extraction-text-json.json", {
                "head_format": json.loads(hraw).get("response_format"), "messages_sent": second is not None,
                "plain_format": tbody.get("response_format", "absent"),
                "plain_prompt": "Return one JSON object" in json.dumps(tbody.get("messages"))})
            ctx.equal("a head that declares structured output keeps its native JSON format",
                      json.loads(hraw).get("response_format"), {"type": "json_object"})
            ctx.equal("a Messages fallback, which has no plain JSON format, is asked for JSON in the prompt alone",
                      ("Return one JSON object" in json.dumps(mbody.get("system")),
                       mbody.get("output_config", {}).get("format"), mbody.get("tools")), (True, None, None))
            ctx.check("a fallback that does not declare structured output is asked for JSON in the prompt alone",
                      got is not None and "response_format" not in tbody
                      and "Return one JSON object" in json.dumps(tbody.get("messages")))
            if got:
                got[1].put(({"choices": [{"message": {"role": "assistant", "content": CLAIMS},
                                          "finish_reason": "stop"}], "usage": USAGE}, 0))
                owner.until(lambda: owner.rows("SELECT count(*) FROM extraction_batches WHERE state='committed'")
                            == [(1,)])
    evidence["extraction"] = {"chain": ["head", "remote", "small", "backup"], "sent": [0, 3],
                              "request_sha256": [sha(raw), sha(braw)], "responses_request_sha256": sha(rraw),
                              "forced_choice_request_sha256": sha(choice_raw),
                              "text_json_fallback_request_sha256": sha(got[0]) if got else None}


WORKED = [
    ("nested", {"error": {"type": "server_error"}, "usage": {"server_tool_use": {"web_search_requests": 1}}}),
    ("metadata", {"error": {"type": "server_error"}, "usage": {}, "usageMetadata": {"promptTokenCount": 3}}),
]


def worked(ctx, wire):
    """A refusal that reports any positive usage count, nested or in either usage field, was worked on."""
    for label, body in WORKED:
        with Recorder() as head, Recorder() as backup:
            owner = profile_owner(ctx, "fallback-worked-" + label, head, {
                "head": (base(head), "head-model"),
                "backup": (base(backup), "backup-model"),
            }, {"chat_agent": ["backup"]})
            with owner.svc.running():
                event = owner.human("worked " + label)
                _, q = head.receive()
                q.put((body, 0, 503))
                got = arrival(backup, 3)
                if got:
                    got[1].put(({"error": {"type": "server_error"}}, 0, 503))
                ctx.write(f"worked-{label}.json", {"backup_requests": int(got is not None)})
                ctx.check(f"a 503 reporting {label} usage was worked on and never reaches the fallback", got is None)
                owner.until(lambda: owner.rows("SELECT 1 FROM executions WHERE source=? AND state='held'", event))
                rows = attempts(owner, execution(owner, event) + ":logical:0")
                ctx.equal(f"the worked-on {label} refusal stays one rejected attempt on the head",
                          [(r[1], r[3], r[5], r[6]) for r in rows], [(0, "rejected", "unavailable", 0)])
        wire.setdefault("worked", []).append({"label": label, "status": 503, "body_sha256": sha(json.dumps(body)),
                                              "backup_requests": 0, "attempts": len(rows)})


def cut(ctx, evidence):
    """Fail condition 2: once the request went out, a cut connection is unknown and never switches."""
    with Cutter() as cutter, Recorder() as backup:
        owner = profile_owner(ctx, "fallback-cut", backup, {
            "head": (cutter.url, "head-model"),
            "backup": (base(backup), "backup-model"),
        }, {"chat_agent": ["backup"]})
        with owner.svc.running():
            event = owner.human("cut after sending")
            owner.until(lambda: owner.rows("SELECT 1 FROM executions WHERE source=? AND state='held'", event))
            exec_id = execution(owner, event)
            time.sleep(1.5)
            ctx.check("a connection cut after the request was sent never reaches the fallback",
                      backup.wires.empty() and len(cutter.requests) == 1)
            rows = attempts(owner, exec_id + ":logical:0")
            ctx.equal("the cut attempt stays one unknown attempt on the head",
                      [(r[1], r[2], r[3], r[6]) for r in rows], [(0, "head", "unknown", 0)])
            ctx.equal("the execution holds on the unknown attempt",
                      owner.rows("SELECT diagnostic FROM main_turns WHERE execution=?", exec_id), [("unknown",)])
            snapshot = inspect(owner, exec_id + ":logical:0", "<cut logical>")
            ctx.equal("an unknown attempt keeps unknown usage", snapshot["physical_attempts"][0]["usage_source"],
                      "unknown")
        evidence["cut"] = {"attempts": [dict(h, request_sha256=sha(cutter.requests[0]))
                                        for h in snapshot["physical_attempts"]]}


def classes(ctx, wire):
    """Fail condition 3: refusal classes come from status and structured identifiers; quota never retries."""
    svc = Service(ctx, ctx.working / "classes")
    previous_schema(ctx, svc.data, 5)
    svc.command("migrate")
    counter = itertools.count()

    def op(*args, ok=True, name=None):
        return svc.command("operator", *map(str, args), accepted=ok, name=name)

    with svc.running():
        ctx.write("sqlite-build.json", op("database-info"))
        actor = "00000000-0000-4000-8000-000000000065"
        op("person", "create", actor)
        human = op("account", "open", "qq", "fixture", "human", 1, "--person", actor, "--start", 1)
        bot = op("account", "open", "qq", "fixture", "bot", 1, "--start", 1)

        def dispatched(label, safe=False):
            n = next(counter)
            frame = {"source": "class-" + label, "native_id": str(n), "account": human["account"],
                     "bot_stage": bot["assignment"], "kind": "message",
                     "segments": [{"type": "text", "text": "class " + label}], "occurred": 2 + n, "observed": 3 + n}
            event = op("ingress", "record", json.dumps(frame), "--accept",
                       name=f"class {label} records its source")["event"]
            exec_id = op("ingress", "claim", event, name=f"class {label} claims an execution")["execution"]
            op("model", "root", exec_id, 3, 600, name=f"class {label} opens a root")
            op("model", "activate", exec_id, "act-" + label, "class-profile", name=f"class {label} activates")
            args = ["model", "reserve", "act-" + label, label, 10, 20, "--request",
                    json.dumps({"model": "class-model", "messages": [{"role": "user", "content": label}]})]
            if safe:
                args.append("--safe-rate-limit-once")
            op(*args, name=f"class {label} reserves one logical request")
            op("model", "dispatch", label, label + ":0", name=f"class {label} dispatches")
            return exec_id

        def refuse(label, status, body, usage="null"):
            return op("model", "rejected", label + ":0", status, "--unbilled-before-model", json.dumps(body), usage,
                      name=f"class {label} records the refusal")

        cases = [
            ("quota-type", 429, QUOTA, "quota_exhausted", True),
            ("quota-code", 429, {"error": {"type": "requests", "code": "insufficient_quota"}}, "quota_exhausted", True),
            ("rate", 429, {"error": {"type": "rate_limit_exceeded", "code": "rate_limit_exceeded"}},
             "rate_limited", True),
            ("text-only", 429, {"error": {"type": "rate_limit_exceeded", "message": "insufficient_quota"}},
             "rate_limited", True),
            ("gemini-exhausted", 429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}, "rate_limited", True),
            ("unavailable", 503, {"error": {"type": "server_error"}}, "unavailable", True),
            ("auth", 401, {"error": {"type": "invalid_api_key"}}, "authentication", True),
            ("gateway", 504, {"error": {"type": "timeout"}}, "gateway_timeout", False),
            ("invalid", 400, {"error": {"type": "invalid_request_error"}}, "invalid_request", False),
            ("payment", 402, {"error": {"type": "billing"}}, "rejected", False),
            ("worked", 503, {"error": {"type": "server_error"}, "usage": {"prompt_tokens": 5}}, "unavailable", False),
        ]
        observed = []
        for label, status, body, *_ in cases:
            dispatched(label)
            receipt = refuse(label, status, body)
            observed.append((label, receipt.get("refusal"), receipt.get("not_accepted")))
            wire.setdefault("classes", []).append({"label": label, "status": status,
                                                   "body_sha256": sha(json.dumps(body)),
                                                   "refusal": receipt.get("refusal"),
                                                   "not_accepted": receipt.get("not_accepted")})
        ctx.equal("refusals are classified from the status and structured error identifiers only", observed,
                  [(label, refusal, accepted) for label, _, _, refusal, accepted in cases])
        outside = op("model", "inspect", "rate", name="class rate inspects its logical request")
        ctx.equal("a request outside a Main chain records no kind or chain",
                  (outside.get("request_kind", "absent"), outside.get("request_chain", "absent")), (None, None))
        quota_root = dispatched("quota-retry", safe=True)
        receipt = refuse("quota-retry", 429, QUOTA, json.dumps({"output": 0, "total": 0}))
        ctx.equal("quota exhaustion never earns the unbilled rate-limit retry",
                  (receipt.get("refusal"), receipt["retry_proof"]), ("quota_exhausted", False))
        op("model", "dispatch", "quota-retry", "quota-retry:1", ok=False,
           name="a second paid attempt after quota exhaustion is refused")
        unbilled = svc_rows(svc, "SELECT attempt FROM model_usage_unbilled WHERE attempt='quota-retry:0'")
        ctx.equal("a quota refusal proven unbilled still records its nonbilling fact", unbilled, [("quota-retry:0",)])
        rate_root = dispatched("rate-retry", safe=True)
        receipt = refuse("rate-retry", 429, {"error": {"type": "rate_limit_exceeded"}},
                         json.dumps({"output": 0, "total": 0}))
        ctx.equal("a proven unbilled rate limit still earns its one retry",
                  (receipt.get("refusal"), receipt["retry_proof"]), ("rate_limited", True))
        permit = op("model", "dispatch", "rate-retry", "rate-retry:1", name="the rate-limit retry dispatches")
        retried = op("model", "usage", rate_root, name="the rate-limit retry root reports its usage")
        ctx.equal("the one rate-limit retry reuses its logical reservation",
                  (permit["dispatch_now"], retried["reserved_requests"], retried["attempts"]), (True, 1, 2))
        dispatched("rate-worked", safe=True)
        receipt = refuse("rate-worked", 429, {"error": {"type": "rate_limit_exceeded"}},
                         json.dumps({"input": 5, "output": 3, "total": 8}))
        ctx.equal("a rate limit that reports billed usage earns no retry",
                  (receipt.get("refusal"), receipt["retry_proof"], receipt["not_accepted"]), ("rate_limited", False, False))
        op("model", "dispatch", "rate-worked", "rate-worked:1", ok=False,
           name="a second attempt after a refusal that reported billed usage is refused")
        # CORE-055's contract: a proven unbilled rate limit that counted input keeps its one retry on the
        # same profile, and since the provider worked on it, it never moves to a fallback.
        input_root = dispatched("rate-input", safe=True)
        receipt = refuse("rate-input", 429, {"error": {"type": "rate_limit_exceeded"}}, json.dumps({"input": 5}))
        ctx.equal("a proven unbilled rate limit that counted only input keeps its one retry, as before the chain",
                  (receipt.get("refusal"), receipt["retry_proof"], receipt["not_accepted"]), ("rate_limited", True, False))
        op("model", "dispatch", "rate-input", "rate-input:1", name="the input-counted rate-limit retry dispatches")
        ctx.equal("that retry reuses its logical reservation",
                  op("model", "usage", input_root, name="the input-counted retry root reports its usage")["attempts"], 2)
        # The raw receipt is evidence beside the normalized usage: output, reasoning, a total or a cost reported in
        # either one forbids the retry, and input alone in both keeps it.
        dispatched("rate-raw", safe=True)
        receipt = refuse("rate-raw", 429, {"error": {"type": "rate_limit_exceeded"},
                                           "usage": {"completion_tokens": 3, "total_tokens": 8}})
        ctx.equal("a rate limit whose raw receipt reports output earns no retry, though its normalized usage is null",
                  (receipt.get("refusal"), receipt["retry_proof"]), ("rate_limited", False))
        op("model", "dispatch", "rate-raw", "rate-raw:1", ok=False,
           name="a second attempt after a raw receipt that reported output is refused")
        ctx.equal("nor is that refusal recorded as unbilled",
                  svc_rows(svc, "SELECT attempt FROM model_usage_unbilled WHERE attempt='rate-raw:0'"), [])
        dispatched("rate-raw-input", safe=True)
        receipt = refuse("rate-raw-input", 429, {"error": {"type": "rate_limit_exceeded"},
                                                 "usage": {"prompt_tokens": 5,
                                                           "prompt_tokens_details": {"cached_tokens": 2}}},
                         json.dumps({"input": 5}))
        ctx.equal("a raw receipt that reports input only keeps the one retry",
                  (receipt.get("refusal"), receipt["retry_proof"]), ("rate_limited", True))
        dispatched("quota-old", safe=True)
        refuse("quota-old", 429, QUOTA, json.dumps({"output": 0, "total": 0}))
        dispatched("rate-old", safe=True)
        refuse("rate-old", 429, {"error": {"type": "rate_limit_exceeded"}}, json.dumps({"output": 0, "total": 0}))
        quota = op("model", "usage", quota_root, name="the quota root reports its usage")
        ctx.equal("quota exhaustion leaves one attempt on one reservation",
                  (quota["reserved_requests"], quota["attempts"]), (1, 1))
        dispatched("quota-late", safe=True)
        late = json.dumps({"output": 0, "total": 0})
        op("model", "rejected", "quota-late:0", 429, json.dumps(QUOTA), late,
           name="a quota refusal is first recorded without proof that it was unbilled")
        again = op("model", "rejected", "quota-late:0", 429, "--unbilled-before-model", json.dumps(QUOTA), late,
                   name="the same quota receipt arrives again with that proof")
        ctx.equal("unbilled evidence that arrives later is recorded on its own, and quota still earns no retry",
                  (svc_rows(svc, "SELECT attempt FROM model_usage_unbilled WHERE attempt='quota-late:0'"),
                   again.get("refusal"), again.get("retry_proof")), ([("quota-late:0",)], "quota_exhausted", False))
        op("model", "dispatch", "quota-late", "quota-late:1", ok=False,
           name="the late unbilled evidence buys no second attempt after quota exhaustion")
        wire["retry"] = {"quota": {"refusal": "quota_exhausted", "retry_proof": False, "attempts": quota["attempts"]},
                         "rate_limit": {"refusal": "rate_limited", "retry_proof": True,
                                        "attempts": retried["attempts"]}}
    # The shape these refusals had before 0068: a quota refusal could then carry retry authority.
    with closing(sqlite3.connect(svc.data / "core.sqlite")) as db:
        db.execute("UPDATE model_attempts SET retry_proof=1,refusal=NULL,not_accepted=0 "
                   "WHERE id IN ('quota-old:0','rate-old:0')")
        db.commit()
    with svc.running():
        op("model", "dispatch", "rate-old", "rate-old:1",
           name="an unbilled rate limit stored before 0068 keeps its one retry after upgrade")
        op("model", "dispatch", "quota-old", "quota-old:1", ok=False,
           name="a quota refusal stored before 0068 with retry authority earns no second attempt after upgrade")
        replay = op("model", "rejected", "quota-old:0", 429, "--unbilled-before-model", json.dumps(QUOTA),
                    json.dumps({"output": 0, "total": 0}),
                    name="a quota receipt stored before 0068 replays as the same receipt, without a conflict")
        ctx.equal("the replayed quota receipt is judged by the original and still grants no retry",
                  (replay.get("refusal"), replay.get("retry_proof")), ("quota_exhausted", False))
        op("model", "dispatch", "quota-old", "quota-old:1", ok=False,
           name="the replayed quota receipt buys no second attempt")


def svc_rows(svc, sql, *args):
    with closing(sqlite3.connect((svc.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, args).fetchall()


def kinds(ctx):
    """Main, private compaction and public compaction requests carry their kind and chain."""
    owner = Owner(ctx, "request-kinds", 18)
    with Recorder() as http:
        owner.config(http, "compact_soft_tokens=1\n")
        with owner.svc.running():
            event = owner.human("request kind source")
            _, q = owner.wire(http)
            reply(q, calls=[call("kind-send", "send", {"text": "kind delivery"})])
            _, q = owner.wire(http)
            reply(q, "private checkpoint for kinds")
            _, q = owner.wire(http)
            reply(q, "kinds complete")
            owner.finished(event)
            command = owner.human("/ai compact kind focus")
            _, q = owner.wire(http)
            reply(q, "public checkpoint for kinds")
            owner.finished(command)
            first, second = execution(owner, event), execution(owner, command)
            rows = owner.rows("SELECT r.id,r.request_kind,r.request_chain,a.execution FROM model_requests r "
                              "JOIN activations a ON a.id=r.activation ORDER BY r.rowid")
    by_id = {r[0]: r for r in rows}
    private = [r for r in rows if r[0].startswith("private-compact:")]
    public = [r for r in rows if r[0].startswith("compact:")]
    ctx.equal("Main requests record the main kind",
              sorted({r[1] for r in rows if ":logical:" in r[0]}), ["main"])
    ctx.check("a private compaction records execution_compact on the chain it compacts",
              len(private) == 1 and private[0][1] == "execution_compact"
              and private[0][2] == "main:" + first == by_id[first + ":logical:0"][2])
    ctx.equal("a published compaction starts a new Main chain", by_id[first + ":logical:1"][2], private[0][0])
    ctx.check("a public compaction records public_compact on its execution's chain",
              len(public) == 1 and public[0][1] == "public_compact" and public[0][2] == "main:" + second)
    ctx.write("request-kind-coverage.json", {
        "requests": [{"logical": shape(r[0]), "kind": r[1], "chain": shape(r[2])} for r in rows],
        "kinds": sorted({r[1] for r in rows if r[1]}),
    })


EMPTY = [
    ("openai_responses", "/v1/responses", [
        ("Responses completed with no output item",
         {"id": "resp_empty", "object": "response", "status": "completed", "output": [],
          "usage": {"input_tokens": 3, "output_tokens": 0, "total_tokens": 3}}, "completed")]),
    ("anthropic_messages", "/v1/messages", [
        ("Messages end_turn with no content block",
         {"id": "msg_empty", "type": "message", "role": "assistant", "content": [], "stop_reason": "end_turn",
          "usage": {"input_tokens": 3, "output_tokens": 0}}, "completed")]),
    ("gemini", "/v1beta/models/fixture:generateContent", [
        ("Gemini STOP whose content has no parts",
         {"candidates": [{"finishReason": "STOP", "content": {"role": "model"}}],
          "usageMetadata": {"promptTokenCount": 3}}, "completed"),
        ("Gemini STOP with no content", {"candidates": [{"finishReason": "STOP"}]}, "completed"),
        ("Gemini MAX_TOKENS with no parts",
         {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"role": "model"}}]}, "held"),
        # Last: before the fix this answer ended the owner's transport, and nothing after it would run.
        ("Gemini empty candidates without a block reason", {"candidates": []}, "held")]),
]


def settled(owner, event, timeout=12):
    """The state an execution reached, completed or held, or None when it reached neither in time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = owner.rows("SELECT state FROM executions WHERE source=? AND state IN ('completed','held')", event)
        if rows:
            return rows[0][0]
        time.sleep(0.05)
    return None


def empties(ctx, wire):
    """Fail condition 4: a completed empty answer is legal in every protocol; truncation stays incomplete."""
    observed = wire.setdefault("empty", [])
    with Recorder() as http:
        owner = profile_owner(ctx, "empty-chat", http, {"head": (base(http), "head-model")}, None)
        with owner.svc.running():
            event = owner.human("empty chat")
            _, q = owner.wire(http)
            body = {"choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "stop"}]}
            q.put((body, 0))
            owner.finished(event)
            ctx.check("a profile without fallbacks freezes the contract it had before",
                      "fallbacks" not in contract(owner, execution(owner, event))["profile_binding"])
            observed.append({"protocol": "chat", "case": "Chat stop with empty content",
                             "response_sha256": sha(json.dumps(body)), "execution": "completed"})
            refused = owner.human("refused without fallback")
            _, q = owner.wire(http)
            q.put(({"error": {"type": "server_error"}}, 0, 503))
            owner.until(lambda: owner.rows("SELECT 1 FROM executions WHERE source=? AND state='held'", refused))
            time.sleep(0.5)
            exec_id = execution(owner, refused)
            ctx.equal("without a fallback a definite refusal holds after one request, as before",
                      (http.wires.empty(), [(r[3], r[5]) for r in attempts(owner, exec_id + ":logical:0")],
                       owner.rows("SELECT diagnostic FROM main_turns WHERE execution=?", exec_id)),
                      (True, [("rejected", "unavailable")], [("rejected",)]))
    for protocol, path, bodies in EMPTY:
        owner = Owner(ctx, "empty-" + protocol, 18)
        with Recorder(path) as http:
            owner.config(http, f'protocol="{protocol}"\n')
            with owner.svc.running():
                for name, body, expected in bodies:
                    event = owner.human(name)
                    _, q = owner.wire(http)
                    q.put((body, 0))
                    state = settled(owner, event)
                    exec_id = execution(owner, event)
                    attempt = attempts(owner, exec_id + ":logical:0")[0][3]
                    ctx.equal(name + (" is a legal empty answer" if expected == "completed" else " stays incomplete"),
                              (state, attempt), (expected, "response" if expected == "completed" else "response_held"))
                    observed.append({"protocol": protocol, "case": name, "response_sha256": sha(json.dumps(body)),
                                     "execution": state, "attempt": attempt})


def probe_proxy(ctx):
    """Every model call takes the configured proxy: a chat turn on the shared client, and an Admin probe whose
    connect bound gives it a client of its own."""
    with Recorder() as peer, Recorder() as proxy, ThreadPoolExecutor(max_workers=1) as pool:
        # timeout_seconds 5 bounds the connect phase below the default 10 seconds.
        owner = profile_owner(ctx, "probe-proxy", peer, {"head": (base(peer), "head-model", {"timeout_seconds": 5.0}),
                                                         "chat": (base(peer), "chat-model")},
                              None, routes={"chat_agent": "chat"})
        environment = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        environment["HTTP_PROXY"] = f"http://127.0.0.1:{proxy.server.server_port}"
        with owner.svc.running(environment=environment):
            probe = pool.submit(owner.svc.command, "operator", "control", "write", "model.test",
                                json.dumps({"profile_id": "head"}),
                                name="command operator control write model.test <proxied head> succeeds")
            try:
                path, _, q = proxy.wires.get(timeout=8)
            except queue.Empty:
                path, q = None, None
            ctx.write("probe-proxy.json", {"proxied_path": path, "direct": not peer.wires.empty()})
            ctx.equal("a probe whose connect bound is not the default still goes through the configured proxy",
                      (path, peer.wires.empty()), (peer.url, True))
            reply(q, "OK")
            ctx.check("the proxied probe reads its answer", probe.result(timeout=12)["ok"])
            owner.human("a turn through the proxy")
            try:
                path, _, q = proxy.wires.get(timeout=8)
            except queue.Empty:
                path, q = None, None
            ctx.equal("a chat turn goes through the configured proxy", (path, peer.wires.empty()), (peer.url, True))
            reply(q, "OK")


def card_module(ctx, card):
    import importlib.util
    spec = importlib.util.spec_from_file_location(card, ctx.root / "tests/cases" / (card + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def vector_query(owner, exec_id, op, text):
    """One vector query; its outcome is read from the attempt it leaves, not from its exit."""
    return subprocess.run([*owner.svc.checked_argv(), "operator", "memory", "vector-query", exec_id, owner.actor,
                           op, text], capture_output=True, text=True, timeout=30)


REFUSED_EMBEDDINGS = [
    ("quota", QUOTA, 0, 429),
    ("worked", {"error": {"type": "server_error"}, "usage": {"prompt_tokens": 5}}, 0, 503),
    ("cut", {"error": {"type": "server_error"}}, 16, 503),
    ("zero", {"error": {"type": "server_error"}, "usage": {"prompt_tokens": 0}}, 0, 503),
]


def embedding_statuses(ctx, owner, peer, pool, execution):
    """T0702: what an embedding endpoint refused is asked once, told by its kind, and never in its own words."""
    for status, code, kind in ((401, "embedding_authentication_failed", "authentication"),
                               (429, "embedding_rate_limited", "rate_limited"),
                               (500, "embedding_provider_unavailable", "unavailable")):
        before = len(owner.rows("SELECT id FROM model_attempts"))
        query = pool.submit(vector_query, owner, execution, f"q-status-{status}", f"refused with {status}")
        _, q = peer.receive()
        q.put(({"error": {"message": "fixture-private-key"}}, 0, status))
        told = query.result(timeout=30)
        rows = owner.rows("SELECT state,refusal FROM model_attempts ORDER BY rowid")[before:]
        name = f"an embedding query refused with {status} is sent once, kept as {kind}, and does not say what was answered"
        ctx.equal(name, (rows, peer.wires.empty(), "fixture-private-key" in told.stdout + told.stderr),
                  ([("rejected", kind)], True, False))
        ctx.witness("tests/integration/test_embedding_connection_bundle.py::test_compatible_failure_has_one_request_no_"
                    f"key_echo[{status}-{code}]", name)


def embedding_refusals(ctx, wire):
    """An embedding refusal is classed from its structured error and usage; a cut body stays unknown."""
    vectors = card_module(ctx, "CORE-028")
    owner = Owner(ctx, "embedding-refusals", 20)
    with Recorder("/v1/embeddings") as peer:
        vectors.configure(owner, peer, "refusal-model")
        with owner.svc.running(), ThreadPoolExecutor(max_workers=1) as pool:
            event = owner.human("embedding refusal source")
            exec_id = owner.op("ingress", "claim", event)["execution"]
            owner.op("model", "root", exec_id, 16, 100000)
            for label, body, missing, status in REFUSED_EMBEDDINGS:
                query = pool.submit(vector_query, owner, exec_id, "q-" + label, "refusal " + label)
                _, q = peer.receive()
                q.put((body, missing, status))
                query.result(timeout=30)
            # A success that reports no usage is serialized by the same rule as a refusal.
            query = pool.submit(vector_query, owner, exec_id, "q-silent", "silent success")
            _, q = peer.receive()
            q.put(({"data": [{"index": 0, "embedding": [1.0, 0.0]}]}, 0))
            query.result(timeout=30)
            rows = owner.rows("SELECT t.state,t.refusal,t.not_accepted FROM model_attempts t JOIN embedding_requests e "
                              "ON e.logical=t.logical WHERE e.purpose='query' ORDER BY t.rowid")
            stored = owner.rows("SELECT t.usage_json FROM model_attempts t JOIN embedding_requests e "
                                "ON e.logical=t.logical WHERE e.purpose='query' ORDER BY t.rowid")
            root = owner.rows("SELECT r.root FROM model_requests r JOIN embedding_requests e ON e.logical=r.id "
                              "WHERE e.purpose='query' LIMIT 1")[0][0]
            totals = owner.svc.command("operator", "model", "usage", root,
                                       name="command operator model usage <embedding root> succeeds")
            embedding_statuses(ctx, owner, peer, pool, exec_id)
    # The shape a success without usage was stored in before this rule: an object whose counts are all null.
    with closing(sqlite3.connect(owner.svc.data / "core.sqlite")) as db:
        db.execute("UPDATE model_attempts SET usage_json='{\"input\":null}' WHERE id=(SELECT t.id FROM model_attempts t "
                   "JOIN embedding_requests e ON e.logical=t.logical WHERE e.purpose='query' AND t.state='response')")
        db.commit()
    with owner.svc.running():
        historical = owner.svc.command("operator", "model", "usage", root,
                                       name="command operator model usage reads a historical all-null usage")
    ctx.write("embedding-refusals.json", {"rows": rows, "usage": stored})
    # The registry names the refusal assertions, so they keep their names and the four refusals; the success
    # that follows them is judged under its own name.
    ctx.equal("an embedding refusal keeps its structured error and usage, and a cut body stays unknown", rows[:4],
              [("rejected", "quota_exhausted", 1), ("rejected", "unavailable", 0), ("unknown", None, 0),
               ("rejected", "unavailable", 1)])
    ctx.equal("an embedding refusal that reports no usage stores none, and a reported zero stays zero",
              [s[0] for s in stored[:4]], ["null", json.dumps({"input": 5}, separators=(",", ":")), None,
                                           json.dumps({"input": 0}, separators=(",", ":"))])
    ctx.equal("an embedding success that reports no usage stores none, by the rule a refusal follows",
              (rows[4:], [s[0] for s in stored[4:]]), ([("response", None, 0)], ["null"]))
    ctx.equal("only refusals that reported usage count as attempts with usage",
              (totals["usage_attempts"], totals["fields"]["input"]["reported"],
               totals["fields"]["input"]["known_subtotal"]), (2, 2, 5))
    ctx.equal("a historical usage object whose counts are all null is no attempt with usage",
              (historical["usage_attempts"], historical["fields"]["input"]["reported"]), (2, 2))
    wire["embedding"] = [{"label": label, "status": status, "body_sha256": sha(json.dumps(body)), "cut": bool(missing),
                          "state": row[0], "refusal": row[1], "not_accepted": row[2]}
                         for (label, body, missing, status), row in zip(REFUSED_EMBEDDINGS, rows)]


def source_review(ctx):
    review = json.loads((ctx.root / "tests/fixtures/CORE-065/domain-source-review.json").read_text(encoding="utf-8"))
    lock = json.loads((ctx.root / "baseline/v4/upstream-0171.lock.json").read_text(encoding="utf-8"))
    ids = [s["id"] for s in review["sources"]]
    ctx.equal("the source review covers 0161 and every pull request the card names", sorted(ids),
              sorted(["0161"] + [f"#{n}" for n in (627, 628, 629, 630, 631, 632, 633, 665, 695, 697, 713,
                                                     744, 745, 748)]))
    pinned = next(m for m in lock["migrations"] if m["version"] == "0161")
    upstream = review["sources"][ids.index("0161")]["upstream"]
    ctx.equal("0161 is reviewed at the frozen oracle pin", (upstream["blob_sha"], upstream["sha256"], review["oracle"]["a1"]),
              (pinned["blob_sha"], pinned["sha256"], lock["a1"]))
    named = {p for s in review["sources"] for part in s.get("rust", {}).values() for p in part}
    ctx.equal("every Rust producer, consumer and test the review names exists", sorted(p for p in named
                                                                                     if not (ctx.root / p).exists()), [])
    timeout = review["sources"][ids.index("#697")]
    ctx.equal("#697 registers its refused-connection and its connect-timeout result apart",
              [(r.get("path"), r.get("status"), (r.get("reason") or "").startswith("live witness"))
               for r in timeout.get("results", [])],
              [("connection_refused", "verified", False), ("connect_timeout", "pending", True)])
    ctx.check("every unverified source says why",
              all(s["status"] in ("verified", "kept") or s.get("reason") for s in review["sources"]))
    ctx.write("domain-source-review.json", review)


def run(ctx):
    evidence, wire = {}, {}
    walk(ctx, evidence)
    main_head(ctx)
    worked(ctx, wire)
    continuation(ctx, evidence)
    owner_limit(ctx, evidence)
    owner_replay(ctx, evidence)
    cross_protocol(ctx, evidence)
    cut(ctx, evidence)
    classes(ctx, wire)
    embedding_refusals(ctx, wire)
    extraction_chain(ctx, evidence)
    probe_proxy(ctx)
    empties(ctx, wire)
    drawing.accounting(ctx)
    model_fallback.run(ctx)
    model_switch.run(ctx)
    model_wire.run(ctx)
    model_provider.run(ctx)
    bridge_search.run(ctx)
    native_sends.run(ctx)
    ctx.write("quota-empty-wire.json", wire)
    kinds(ctx)
    source_review(ctx)
    # The worker writes the card's artifact, fallback-physical-attempts.json, from this value.
    return evidence
