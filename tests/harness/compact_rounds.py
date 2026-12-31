"""Whole turns of one QQ group against a scripted model in each wire protocol, measured as upstream measures them.

A play is a probe turn, a round of tool calls and the turn after it. Each request is recorded with its kind, its chain
and the Host's own estimate of it, and the soft trigger is set in chat, relative to the measured prefix."""
import json
import queue
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

from tests.harness.adopted_bot import Deployment, ack, plain_text, prove
from tests.peers.chat.recorder import Recorder

FAR = 10**9
PUBLIC, EXECUTION = "[Host 会话上下文压缩要求]", "[Host 上下文压缩要求]"
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: parts delivered so far."
GOAL = "WORK_GOAL: deliver every part, then wait for review."
# Upstream's name of a wire, the protocol the profile names, and the path it is spoken on.
KINDS = {
    "chat": ("chat", "/v1/chat/completions"),
    "deepseek": ("deepseek_responses", "/v1/responses"),
    "responses": ("openai_responses", "/v1/responses"),
    "anthropic": ("anthropic_messages", "/v1/messages"),
    "gemini": ("gemini", "/v1beta/models/fixture:generateContent"),
}
MAIN = """
[main]
protocol="%s"
endpoint="%s"
model="fixture"
name="Yuki"
max_output=1024
root_slots=400
max_input_units=4000000000
merge_ms=2
%s"""


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for part in value.values() if isinstance(value, dict) else value:
            yield from strings(part)


def _sequence(kind, body):
    """The request as upstream's neutral messages, each content or native part counted as it is sent."""
    if kind == "chat":
        return body["messages"]
    if kind == "anthropic":
        rules = [{"role": "system", "content": block["text"]} for block in body["system"]]
        return rules + [{"role": message["role"], "content": block["text"] if block["type"] == "text" else block}
                        for message in body["messages"] for block in message["content"]]
    if kind == "gemini":
        rules = [{"role": "system", "content": part["text"]} for part in body["systemInstruction"]["parts"]]
        return rules + body["contents"]
    return [{"role": "system", "content": body["instructions"]}] + body["input"]


def _tools(kind, body):
    if kind == "gemini":
        return [{"name": f["name"], "description": f["description"],
                 "parameters": f.get("parametersJsonSchema", f.get("parameters"))}
                for tool in body["tools"] for f in tool["functionDeclarations"]]
    found = [tool["function"] if kind == "chat" else tool for tool in body["tools"]]
    return [{"name": f["name"], "description": f["description"],
             "parameters": f["input_schema" if kind == "anthropic" else "parameters"]} for f in found]


def estimate(kind, body):
    """Upstream's estimate: three ASCII characters or one other character of the serialized input to a token."""
    view = {"messages": _sequence(kind, body), "model": "fixture", "max_output_tokens": 1024,
            "tools": _tools(kind, body)}
    if isinstance(body.get("tool_choice"), str):
        view["tool_choice"] = body["tool_choice"]
    raw = json.dumps(view, ensure_ascii=False)
    ascii_count = sum(map(str.isascii, raw))
    return (ascii_count + 2) // 3 + len(raw) - ascii_count


def oracle(kind, body):
    """What a request is for, judged as the model does: by the instruction its last message begins with."""
    last = _sequence(kind, body)[-1]
    text = next(iter([text for text in strings(last) if text.startswith("[Host ")]), "")
    if text.startswith(PUBLIC):
        return "public_compact"
    return "execution_compact" if text.startswith(EXECUTION) else "main"


def calls_of(body):
    """Every tool round the request carries, raw or as portable evidence, by its original call ID."""
    found = {}

    def walk(value):
        if isinstance(value, list):
            for part in value:
                walk(part)
        if not isinstance(value, dict):
            return
        if value.get("type") == "function" and "id" in value:
            found.setdefault(value["id"], {}).update(tool=value["function"]["name"],
                                                     arguments=value["function"]["arguments"])
        if value.get("role") == "tool":
            found.setdefault(value["tool_call_id"], {})["result"] = bool(value["content"])
        for part in value.values():
            walk(part)
    walk(body)
    for text in strings(body):
        if text.startswith("{") and '"work_unobserved_tool_round"' in text:
            for call in json.loads(text)["calls"]:
                found.setdefault(call["call_id"], {}).update(
                    tool=call["tool"], arguments=call["arguments"], result=bool(call["result"]),
                    effect_key=bool(call.get("effect_key")))
    return found


def answer(kind, index, text="", call=None, usage=None, pad=""):
    """One model reply as its provider sends it. A round's opaque state is the provider's own signature, and `pad` makes
    it longer. In the chat protocol `call` may be a list of calls."""
    if kind == "chat":
        message = {"role": "assistant", "content": text or None}
        if call:
            message["tool_calls"] = [{"id": call_id, "type": "function",
                                      "function": {"name": name, "arguments": json.dumps(args)}}
                                     for name, args, call_id in (call if isinstance(call, list) else [call])]
        body = {"id": f"c-{index}",
                "choices": [{"finish_reason": "tool_calls" if call else "stop", "message": message}]}
        if usage is not None:
            body["usage"] = {"prompt_tokens": usage, "completion_tokens": 1, "total_tokens": usage + 1}
        return body
    name, args, call_id = call or (None, None, None)
    if kind == "gemini":
        part = {"functionCall": {"id": call_id, "name": name, "args": args},
                "thoughtSignature": f"signature-{call_id}{pad}"} if call else {"text": text}
        return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [part]}}]}
    if kind == "anthropic":
        blocks = [{"type": "thinking", "thinking": "synthetic private", "signature": f"signature-{call_id}"},
                  {"type": "tool_use", "id": call_id, "name": name, "input": args}] if call \
            else [{"type": "text", "text": text}]
        return {"id": f"a-{index}", "type": "message", "role": "assistant",
                "stop_reason": "tool_use" if call else "end_turn", "content": blocks}
    output = [{"id": f"r-{index}", "type": "reasoning", "summary": [], "encrypted_content": f"signature-{index}"}]
    output.append({"type": "function_call", "id": "fc-" + call_id, "call_id": call_id, "name": name,
                   "arguments": json.dumps(args), "status": "completed"} if call else
                  {"type": "message", "id": f"m-{index}", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": text, "annotations": []}]})
    body = {"id": f"resp-{index}", "status": "completed", "output": output}
    if usage is not None:
        body["usage"] = {"input_tokens": usage, "output_tokens": 1}
    return body


class Rounds:
    def __init__(self, ctx, kind, name=None):
        self.ctx, self.kind, self.calls = ctx, kind, 0
        self.group = 700
        groups = ",".join(str(self.group + n) for n in range(1, 40))
        self.d = Deployment(ctx, "compact-rounds-" + (name or kind), ENABLED_GROUPS=groups,
                            MAX_QQ_MESSAGE_CHARS="200000", MAX_INPUT_CHARACTERS="1000000",
                            PER_USER_REQUESTS_PER_MINUTE="1000000", PER_GROUP_REQUESTS_PER_MINUTE="1000000",
                            CONVERSATION_PROACTIVE_WAKEUP_ENABLED="false")
        self.config = (self.d.svc.data / "yuki.toml").read_text(encoding="utf-8")
        self.lock, self.sent = threading.Lock(), []
        self.admin, self.pad = None, ""

    @contextmanager
    def running(self, limits="", **environment):
        """The deployment with its Bot online. What the Bot is asked to send is confirmed at once."""
        protocol, path = KINDS[self.kind]
        with Recorder(path) as self.model:
            (self.d.svc.data / "yuki.toml").write_text(
                self.config + MAIN % (protocol, self.model.url, limits), encoding="utf-8")
            with self.d.running(**environment), closing(self.d.connect()) as self.peer:
                prove(self.peer, "100")
                self.d.until(lambda: self.d.state()[1]["online"])
                self.peer.socket.settimeout(None)
                threading.Thread(target=self._deliver, args=(self.peer,), daemon=True).start()
                if self.admin is None:
                    self.turn("hello", lambda body, kind: ("NO_REPLY", None))
                    self.admin, = self.d.rows("SELECT p.id FROM persons p JOIN assignments s ON s.original_person=p.id "
                                              "JOIN accounts a ON a.id=s.account_id WHERE a.native='200'")[0]
                    self.d.svc.command("operator", "person", "set-admin", self.admin, "true")
                yield self

    def _deliver(self, peer):
        try:
            while (frame := peer.receive()) is not None:
                data = {}
                if frame.get("action", "").startswith("send_"):
                    self.sent.append((frame["params"].get("group_id"), plain_text(frame["params"]["message"])))
                    data = {"message_id": 95000 + len(self.sent)}
                with self.lock:
                    ack(peer, frame, data)
        except (OSError, ValueError):
            pass  # The deployment is stopping.

    def _said(self, text, group=None):
        packet = self.d.packet(text, group, at="100" if group else None)
        with self.lock:
            self.peer.send(packet)
        return packet

    def config_command(self, line, group=None):
        """An administrator's configuration command said in chat, and what the Bot answers to it."""
        return self.command("/ai admin config " + line, group)

    def command(self, line, group=None):
        before = len(self.sent)
        packet = self.d.packet(line, group)
        with self.lock:
            self.peer.send(packet)
        self.d.until(lambda: len(self.sent) > before)
        return self.sent[before][1]

    def trigger(self, tokens):
        """An administrator sets it in chat, and it applies at once."""
        done = self.config_command(f"set context.compact_trigger_tokens {tokens}")
        if "已立即生效" not in done:
            raise AssertionError(f"the trigger was not set: {done}")

    def interject(self, text, group=None):
        """The person says this too while the model thinks, in private or to the Bot in the group. Returns once their
        running turn has it."""
        packet = self._said(text, group)
        self.d.until(lambda: self.d.rows("SELECT 1 FROM main_inputs i JOIN events e ON e.id=i.event "
                                         "WHERE e.source_key=? AND NOT i.consumed", str(packet["message_id"])))

    def turn(self, text, respond, group=None, *, usage=None, command=False, private=EXECUTION_CHECKPOINT):
        """Say it and answer the model until the turn is over. Returns what each request was. `private` is what a
        private compaction answers."""
        first = self.d.rows("SELECT coalesce(max(rowid),0) FROM model_requests")[0][0]
        if command:
            packet = self.d.packet(text, group)
            with self.lock:
                self.peer.send(packet)
        else:
            packet = self._said(text, group)
        self.said = str(packet["message_id"])
        ended = ("SELECT 1 FROM events e JOIN executions x ON x.source=e.id WHERE e.source_key=? "
                 "AND x.state IN('completed','held')")
        return self.serve(first, lambda: self.d.rows(ended, self.said), respond, usage, private)

    def wake(self, work, respond):
        """The time this Work waits for has come. Answer the model until the Work waits again."""
        first = self.d.rows("SELECT coalesce(max(rowid),0) FROM model_requests")[0][0]
        armed = "SELECT id FROM work_waits WHERE work=? AND state='armed'"
        (before,), = self.d.rows(armed, work)
        with closing(sqlite3.connect(self.d.svc.data / "core.sqlite", timeout=10)) as db, db:
            db.execute("UPDATE work_wait_terms SET due=1 WHERE wait=?", (before,))
        return self.serve(first, lambda: self.d.rows(armed, work) not in ([], [(before,)]), respond)

    def serve(self, first, over, respond, usage=None, private=EXECUTION_CHECKPOINT):
        """Answer the model until it is `over`. Returns what each request after `first` was."""
        facts, deadline = [], time.monotonic() + 60
        while True:
            try:
                raw, q = self.model.receive(timeout=0.05)
            except queue.Empty:
                if over() and self.model.wires.empty():
                    break
                if time.monotonic() > deadline:
                    raise AssertionError(f"the turn did not end after {[f['kind'] for f in facts]}") from None
                continue
            body = json.loads(raw)
            kind, size = oracle(self.kind, body), estimate(self.kind, body)
            used = usage(body) if callable(usage) else int(usage * size) if usage is not None else None
            facts.append({"kind": kind, "estimate": size, "usage": used, "body": body, "raw": raw})
            self.calls += 1
            text_, call = {"public_compact": (PUBLIC_CHECKPOINT, None),
                           "execution_compact": (private, None)}.get(kind) or respond(body, kind)
            q.put((answer(self.kind, self.calls, text_, call, used, self.pad), 0))
        rows = self.d.rows("SELECT request_kind,request_chain,id FROM model_requests WHERE rowid>? ORDER BY rowid",
                           first)
        if len(rows) != len(facts):
            raise AssertionError(f"{len(facts)} requests arrived and {len(rows)} are on record")
        for fact, (recorded, chain, logical) in zip(facts, rows, strict=True):
            fact.update(recorded=recorded, chain=chain, logical=logical)
        return facts

    def quiet(self, body, kind):
        return "NO_REPLY", None

    def play(self, entry, sends, *, history=(), offset=None, trigger=None, usage=None, private=False, seed=None,
             probe="PROBE: no reply needed."):
        """Upstream's flow: what was said before, the probe that measures the prefix, the round, and one more turn."""
        self.group += 1
        group, parts, started = self.group, 0, False
        self.trigger(FAR)
        for text in history:
            self.turn(text, self.quiet, group)

        def plant(body, kind):
            nonlocal started
            if started:
                return "NO_REPLY", None
            started = True
            return "", ("send", {"text": seed}, f"seed-{group}")
        before = self.turn(probe, plant if seed else self.quiet, group, usage=usage)
        measured = before[0]["estimate"]
        trigger = trigger or measured + offset
        self.trigger(trigger)
        accepted = False

        def respond(body, kind):
            nonlocal parts, accepted
            if entry == "work" and not accepted:
                accepted = True
                return "", ("manage_task", {"action": "start", "goal": GOAL}, f"accept-{group}")
            if parts < len(sends):
                parts += 1
                # A refused argument stays in the private tail only; a send also becomes public history.
                name, args = ("get_tasks", {"note": sends[parts - 1]}) if private \
                    else ("send", {"text": sends[parts - 1]})
                return "", (name, args, f"part-{group}-{parts}")
            if entry == "work":
                return "", ("wait", {"for": [{"seconds": 3600}]}, f"wait-{group}")
            return "NO_REPLY", None
        said = len(self.sent)
        round_ = self.turn(GOAL, respond, group, usage=usage)
        delivered = [text.split()[0] for where, text in self.sent[said:] if text.startswith("PART_")]
        execution, = self.d.rows("SELECT i.execution FROM main_inputs i JOIN events e ON e.id=i.event "
                                 "WHERE e.source_key=?", self.said)[0]
        following = self.turn("Anything else?", self.quiet, group, usage=usage)
        play = {"group": group, "trigger": trigger, "prefix": measured, "probe": before, "round": round_,
                "next": following, "delivered": delivered, "execution": execution}
        self.ctx.write(f"compact-round-{self.kind}-{group}.json", self.trace(play))
        return play

    @staticmethod
    def trace(play):
        """Kinds, sizes and chains only: the scripted text stays out of the evidence."""
        keep = ("kind", "estimate", "usage", "chain", "recorded")
        return {key: [{name: fact[name] for name in keep} for fact in value]
                if key in ("probe", "round", "next") else value for key, value in play.items()}


def kinds(facts):
    return [fact["kind"] for fact in facts]


def followed_below(facts, trigger):
    """Every compaction that was bought is followed by a Main request below the trigger."""
    return all(index + 1 < len(facts) and facts[index + 1]["kind"] == "main" and facts[index + 1]["estimate"] < trigger
               for index, fact in enumerate(facts) if fact["kind"] != "main")


def recorded(*turns):
    facts = [fact for turn in turns for fact in turn]
    return [fact["recorded"] for fact in facts] == kinds(facts)


def times(fact, text):
    """How often the conversation the request carries says this, its runtime context left out."""
    return sum(len(re.findall(re.escape(text), part)) for part in strings(fact["body"])
               if "<runtime_context>" not in part and not part.startswith("{"))
