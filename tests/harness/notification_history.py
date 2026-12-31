"""What Main reads of a conversation while a plugin's notice asks it for a turn, and how its own proactive messages
read afterwards."""

import json
import uuid
import os
import re

from tests.harness.compact import call, reply
from tests.harness.history_ledger import ids
from tests.harness.permanent_history import fixture
from tests.peers.chat.recorder import Recorder

EXTERNAL = "tests/unit/test_external_event_prompt_isolation.py::"
IDENTITY = "tests/unit/test_event_prompt_canonical_identity.py::"
CLOCK = r"\[\d\d:\d\d:\d\d｜"


def exercise(ctx, sdk, aux, private_owner, connected, receive):
    with Recorder() as http:
        owner, folder, entry, _, params = private_owner(ctx, sdk, "history-news", http)
        peer = aux.Peer(owner, folder)
        environment = {**os.environ, "YUKI_NOTIFICATION_QQ": "offline-history"}
        with owner.svc.running(environment=environment):
            owner.until((folder / "ready.json").exists)
            qq = connected(owner, environment["YUKI_NOTIFICATION_QQ"])
            try:
                return scene(Told(ctx, owner, http, peer, qq, params, receive), entry)
            finally:
                qq.close()


class Told:
    def __init__(self, ctx, owner, http, peer, qq, params, receive):
        self.ctx, self.o, self.http, self.peer, self.qq = ctx, owner, http, peer, qq
        self.params, self.receive, self.sent = params, receive, 0

    def notice(self, key, summary, body):
        """A notice that asks for a turn: its event, its execution, and Main's request for it."""
        made = self.peer.call("notification.publish", {**self.params, "event_key": key, "text": "", "summary": summary,
                                                       "agent_intent": "comment briefly", "ask_agent": True,
                                                       "payload": {"body": body}})
        wire, q = self.o.wire(self.http)
        return made["source_event_id"], made["agent_execution"], wire, q

    def send(self, q, *texts):
        """Main sends each text and ends its turn. Returns the messages' events."""
        events = []
        for text in texts:
            self.sent += 1
            name = "say-%d" % self.sent
            reply(q, calls=[call(name, "send", {"text": text})])
            self.receive(self.ctx, self.qq, "send_private_msg", 6700 + self.sent)
            _, q = self.o.wire(self.http)
            events.append(self.o.rows("SELECT p.event FROM personal_deliveries p JOIN social_outbound o ON o.id=p.outbound"
                                      " WHERE o.locator=?", str(6700 + self.sent))[0][0])
        reply(q, "NO_REPLY")
        return events

    def ended(self, execution):
        self.o.until(lambda: self.o.rows("SELECT id FROM executions WHERE id=? AND state='completed'", execution))


def said(wire):
    """The conversation before the turn's own two messages, its state and its text; then those two."""
    spoken = [m for m in wire["messages"] if m["role"] != "system"]
    return spoken[:-2], spoken[-2]["content"], spoken[-1]


def wakeup(wire):
    """What a notice's turn is told of its conversation beside the state of its Work, and the notice itself."""
    _, told, current = said(wire)
    materials = json.loads(told.split("<runtime_context>")[1].split("</runtime_context>")[0])["materials"]
    lead, _, body = current["content"].partition("\n")
    return [m for m in materials if "state_scope" not in m], lead, json.loads(body)


def elsewhere(told):
    """A plugin's notice speaks only to the person it was published to (upstream `require_notification_recipient`)."""
    ctx, o = told.ctx, told.o
    other = str(uuid.uuid4())
    o.op("person", "create", other)
    account = o.op("account", "open", "qq", "compact", "2888", 1, "--person", other, "--start", 1)
    o.op("ingress", "record", json.dumps({"source": "notice-other", "account": account["account"], "bot_stage": o.bot["assignment"],
                                          "kind": "message", "occurred": 10, "observed": 10,
                                          "segments": [{"type": "text", "text": "known to her"}]}))
    reply(told.q, calls=[call("notice-other", "send", {"text": "not for them", "target": {"person_id": other}})])
    wire, told.q = o.wire(told.http)
    result = next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == "notice-other")
    ctx.equal("a notice's turn may not write to another person", (result.get("ok"), result.get("error")), (False, "permission_denied"))


def scene(told, entry):
    ctx, o = told.ctx, told.o
    hello = o.human("hello")
    _, q = o.wire(told.http)
    ordinary, = told.send(q, "ordinary yuki reply")
    o.finished(hello)

    first, execution, wire, q = told.notice("first", "first source", "secret-1")
    history, _, current = said(wire)
    name = "a notice's turn reads the conversation so far, each side in its own role"
    ctx.equal(name, ([(m["role"], m["content"].rsplit(">", 1)[-1]) for m in history], current["role"]),
              ([("user", "hello"), ("assistant", "ordinary yuki reply")], "user"))
    facts, lead, body = wakeup(wire)
    name = "a notice's private turn is told that it is a private chat and on which platform, and of no person"
    ctx.equal(name, facts, [{"scene": "私聊", "platform": "qq"}])
    ctx.witness(EXTERNAL + "test_private_wakeup_targets_the_person_without_an_actor", name)
    ctx.equal("a notice's turn is given the notice as what woke it", (lead, body), ("External event wakeup", {
        "kind": "external_event_wakeup", "source": told.params["external_source"], "event_type": told.params["event_type"],
        "occurred_at": told.params["occurred_at"], "summary": "first source", "agent_intent": "comment briefly"}))
    reads(told, entry, q)
    elsewhere(told)
    parts = told.send(told.q, "first proactive part", "second proactive part")
    told.ended(execution)

    other, execution, wire, q = told.notice("second", "second source", "secret-2")
    history, state, current = said(wire)
    text = "\n".join(m["content"] for m in history)
    name = "an earlier notice is no message of the conversation, and its data is in no part of a later turn"
    ctx.equal(name, ([word for word in ("first source", "secret-", '"body"', "recent_external_events")
                      if word in text + state + current["content"]], ">hello" in text), ([], True))
    once = "the notice that asks is said once, by the user's side of the turn"
    ctx.equal(once, (current["role"], current["content"].count("second source"), "second source" in text + state,
                     {m["role"] for m in history}), ("user", 1, False, {"user", "assistant"}))
    for node in ("test_wakeup_never_attaches_external_digest_or_payload",
                 "test_incremental_history_keeps_current_external_out_of_main_history"):
        ctx.witness(EXTERNAL + node, name, once)
    tools = {tool["function"]["name"] for tool in wire["tools"]}
    name = "a notice's turn may send, and is offered no way to decline a reply nobody asked for"
    ctx.equal(name, ("send" in tools, "decline_reply" in tools), (True, False))
    ctx.witness(EXTERNAL + "test_plugin_wakeup_can_end_without_creating_a_fake_reply", name)
    episode = told.send(q, "other proactive episode")
    told.ended(execution)

    _, execution, _, q = told.notice("third", "third source", "secret-3")
    legacy = told.send(q, "legacy proactive body")
    told.ended(execution)
    # An older record, whose notice is not known.
    fixture(o, ("INSERT INTO main_origins(ref,kind,conversation) VALUES('legacy-notice','plugin',?)", (entry,)),
            ("UPDATE executions SET origin='legacy-notice' WHERE id=?", (execution,)))

    thanks = o.human("thanks")
    wire, q = o.wire(told.http)
    history, _, _ = said(wire)
    ctx.write("notification-history.json", {"messages": wire["messages"]})
    reply(q, "NO_REPLY")
    o.finished(thanks)
    grouped = [(m["role"], [int(n) for n in re.findall(r"^#(\d+)", m["content"], re.MULTILINE)]) for m in history]
    name = "what she sent for one notice is one message, and apart from her replies and from any other notice"
    ctx.equal(name, grouped, [("user", [hello]), ("assistant", [ordinary]), ("user", [told.clip]), ("assistant", parts),
                              ("assistant", episode), ("assistant", legacy)])
    named = "a proactive message says which notice made it, or that this is not known, by nothing but its ID"
    ctx.equal(named, [bool(re.fullmatch(pattern, m["content"])) for m, pattern in zip(history[3:], (
        CLOCK + r"主动消息｜由外部事件 #%d 触发\]\n#%d>first proactive part\n#%d>second proactive part" % (first, *parts),
        CLOCK + r"主动消息｜由外部事件 #%d 触发\]\n#%d>other proactive episode" % (other, *episode),
        CLOCK + r"主动消息｜历史来源未知\]\n#%d>legacy proactive body" % legacy[0]), strict=True)], [True] * 3)
    ctx.witness(EXTERNAL + "test_proactive_history_groups_by_origin_and_cause_without_changing_body", name, named)
    ctx.witness(EXTERNAL + "test_public_source_projection_preserves_proactive_cause_label", named)
    text = "\n".join(m["content"] for m in history)
    name = "notices between two messages of a conversation are left out of it, and nothing there is the system's"
    ctx.equal(name, ([word for word in ("first source", "second source", "third source") if word in text],
                     {m["role"] for m in history}), ([], {"user", "assistant"}))
    ctx.witness(EXTERNAL + "test_main_history_omits_external_source_rows_and_does_not_use_system_role", name)
    same_number(told, history[1]["content"])
    return {"events": [first, other], "groups": grouped}


def reads(told, entry, q):
    """The read tools in a notice's turn, which no person stands behind."""
    ctx, o = told.ctx, told.o
    clip = o.op("ingress", "record", json.dumps({
        "source": "notice-clip", "account": o.user["account"], "bot_stage": o.bot["assignment"], "kind": "message",
        "occurred": 900, "observed": 900, "segments": [
            {"type": "opaque", "kind": "unknown"}, {"type": "media", "kind": "video", "reference": "clip"},
            {"type": "text", "text": "release clip"}]}))["event"]
    told.clip = clip
    before = o.rows("SELECT count(*) FROM social_outbound")
    queries = ({"limit": 1}, {"around": clip}, {"query": "release"}, {"has": ["video"]})
    reply(q, calls=[call("read-%d" % n, "read_chat", query) for n, query in enumerate(queries)])
    wire, told.q = o.wire(told.http)
    read = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
    newest, around, searched, videos = (read["read-%d" % n] for n in range(4))
    ctx.equal("a notice's turn reads its conversation with no person behind it, and reading sends nothing",
              (ids(newest), ids(searched), videos["events"][0]["event_id"],
               o.rows("SELECT count(*) FROM social_outbound")), ([clip], [clip], clip, before))
    middle, = [row for row in around["events"] if row["event_id"] == clip]
    ctx.equal("an attachment's number counts the parts before it that cannot be shown", middle["attachments"],
              [{"attachment": 1, "segment_index": 1, "kind": "video"}])
    declared = next(t["function"]["parameters"]["properties"] for t in wire["tools"] if t["function"]["name"] == "read_chat")
    named = o.op("ingress", "record", json.dumps({
        "source": "notice-named", "account": o.user["account"], "bot_stage": o.bot["assignment"], "kind": "message",
        "occurred": 901, "observed": 901, "segments": [
            {"type": "opaque", "kind": "unknown"}, {"type": "media", "kind": "video", "reference": "native", "name": "clip.mp4"},
            {"type": "text", "text": "named clip"}]}))["event"]
    queries = ({"limit": 1}, {"platform_message_id": "history-attachment"}, {"around": named}, {"query": "named"}, {"has": ["video"]})
    reply(told.q, calls=[call("named-%d" % n, "read_chat", query) for n, query in enumerate(queries)])
    wire, told.q = o.wire(told.http)
    read = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
    newest, invalid, around, searched, videos = (read["named-%d" % n] for n in range(5))
    middle, = [row for row in around["events"] if row["event_id"] == named]
    name = "a notice's turn reads a file's number, place, kind and name, and may not name a message by its platform ID"
    ctx.equal(name, ("ok" in newest, ids(newest), (invalid["ok"], invalid["error"]), middle["attachments"], ids(searched),
                     videos["events"][0]["event_id"], o.rows("SELECT count(*) FROM social_outbound")),
              (False, [named], (False, "invalid_arguments"),
               [{"attachment": 1, "segment_index": 1, "kind": "video", "name": "clip.mp4"}], [named], named, before))
    shape = "read_chat is declared with around, and with neither a view nor a platform's message ID"
    ctx.equal(shape, [key in declared for key in ("around", "view", "platform_message_id")], [True, False, False])
    ctx.witness(EXTERNAL + "test_plugin_wakeup_read_tools_use_canonical_target_without_a_fake_actor", name, shape)


def same_number(told, own):
    """A person whose Telegram number is the number of Yuki's QQ account, and who gives no name."""
    ctx, o = told.ctx, told.o
    person = "00000000-0000-4000-8000-000000067100"
    o.op("person", "create", person)
    theirs = o.op("account", "open", "telegram", "compact", "100", 1, "--person", person, "--start", 1)
    bot = o.op("account", "open", "telegram", "compact", "9000", 1, "--start", 1)
    for n in range(2):
        event = o.op("ingress", "record", json.dumps({
            "source": "same-number-%d" % n, "account": theirs["account"], "bot_stage": bot["assignment"],
            "kind": "message", "occurred": 1000 * (n + 1), "observed": 1000 * (n + 1),
            "segments": [{"type": "text", "text": "message %d" % n}]}), "--accept")["event"]
        wire, q = o.wire(told.http)
        reply(q, "NO_REPLY")
        o.finished(event)
    history, _, _ = said(wire)
    name = "a person and Yuki with one number are each named as who they are"
    ctx.equal(name, [bool(re.match(CLOCK + pattern, text)) for pattern, text in (
        (r"成员\|person:%s\]\n" % person, history[0]["content"]),
        (r"Yuki\|presence:%s\]\n" % o.bot["assignment"], own))], [True, True])
    ctx.witness(IDENTITY + "test_human_and_yuki_with_same_native_number_keep_their_original_authors", name)
