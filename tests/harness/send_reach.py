"""Whom Yuki may write to (upstream `social/service.py`, `send_target`, `check_target` and `route`): anybody enabled who
has written to her and any group open to her, whoever's turn it is, and nobody else."""

import json
import os
import select
import uuid
from contextlib import closing

from tests.harness import turn_material
from tests.harness.compact import Owner, call, reply
from tests.harness.history_ledger import ids
from tests.harness.own_lines import GROUPS, RELAY, Lines
from tests.harness.permanent_history import fixture
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

DIRECTORY = "tests/integration/test_history_directory.py::"
ROUND = "tests/integration/test_history_query_roundtrip.py::"


def exercise(ctx):
    o = Owner(ctx, "send-reach", 66)
    with Recorder() as model:
        o.config(model, "root_tool_calls=80\nresult_page_budget=32000\n", binding=False)
        path = o.svc.data / "yuki.toml"
        path.write_text(path.read_text(encoding="utf-8").replace("root_slots=8\n", "root_slots=60\n")
                        + '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n"701"="open"\n'
                        + '[[qq.bots]]\nself_id="100"\nstage=%s\ntoken_env="SEND_REACH_QQ"\n' % json.dumps(o.bot["assignment"]),
                        encoding="utf-8")
        with o.svc.running(environment={**os.environ, "SEND_REACH_QQ": "send-reach-fixture"}), \
                closing(Peer(o.svc.address, "100", "send-reach-fixture")) as qq:
            o.until(lambda: o.op("qq", "status", "100")["online"])
            reach = Reach(ctx, o, model, qq)
            allowed(reach)
            others(reach)
            refused(reach)
            radar(reach)
            commands(reach)
            threads(reach)
            once(reach)
            quoted(reach)
            forgotten(reach)
            underway(reach)
            turn_material.exercise(reach)
    return {"sent": reach.sent}


class Reach(Lines):
    def person(self, native, *more):
        """A person with these QQ accounts."""
        who = str(uuid.uuid4())
        self.o.op("person", "create", who)
        return who, [self.o.op("account", "open", "qq", "compact", n, 1, "--person", who, "--start", 1) for n in (native, *more)]

    def hears(self, account, text, *flags, space=None, bot=None, **fields):
        self.o.seq += 1
        frame = {"source": "reach-%d" % self.o.seq, "account": account["account"], "bot_stage": (bot or self.o.bot)["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": 100 * self.o.seq, "observed": 100 * self.o.seq,
                 "segments": [{"type": "text", "text": text}], **fields}
        if space:
            frame["space"] = space
        return self.o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *flags)["event"]

    def entry(self, event):
        return self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]

    def space(self, group):
        return self.o.rows("SELECT id FROM contact_spaces WHERE space_key=?", group)[0][0]

    def tries(self, q, *targets):
        """Sends that may be refused, and what the model is told of each."""
        calls = [call(str(uuid.uuid4()), "send", {"text": "不该送到", "target": target}) for target in targets]
        reply(q, calls=calls)
        wire, q = self.o.wire(self.model)
        told = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
        return [told[c["id"]] for c in calls], q

    def goes(self, q, text, target):
        """One send to a target, and where QQ was asked to put it."""
        self.wanted = None
        receive = self.qq.receive

        class Watched:
            @staticmethod
            def receive():
                self.wanted = receive()
                return self.wanted

            send = self.qq.send

        original, self.qq = self.qq, Watched
        try:
            (event,), q = self.send(q, text, target=target)
        finally:
            self.qq = original
        params = self.wanted["params"]
        return event, (self.wanted["action"], params.get("user_id") or params.get("group_id")), q

    def turn_wire(self, text, group):
        """A turn that says nothing, and the request it began with."""
        event = self.o.human(text, GROUPS[group])
        wire, q = self.o.wire(self.model)
        self.end(q, event)
        return wire

    def quiet(self):
        return not select.select([self.qq.socket], [], [], 0.3)[0]


def allowed(reach):
    ctx, o = reach.ctx, reach.o
    bea, (hers,) = reach.person("71002")
    private = reach.entry(reach.hears(hers, "只在私聊里说过话"))
    cal, (his,) = reach.person("71003")
    reach.hears(his, "只在群里说过话", space=GROUPS["701"])
    # Bea has begun a new window since: what Yuki sends her now belongs to that one.
    fixture(o, ("INSERT INTO main_windows(conversation,generation) VALUES(?,2)"
                " ON CONFLICT(conversation) DO UPDATE SET generation=2", (private,)))
    asked, _, q = reach.turn("替我转告", "700")

    def tool(name, args):
        nonlocal q
        key = str(uuid.uuid4())
        reply(q, calls=[call(key, name, args)])
        wire, q = o.wire(reach.model)
        return json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == key))

    for name, target in (("person", {"person_id": bea}), ("account", {"binding_id": hers["assignment"]}),
                         ("conversation", {"conversation_id": private})):
        event, went, q = reach.goes(q, "转告 " + name, target)
        ctx.equal("a group turn writes to another person who has written to her, named by " + name,
                  (went, reach.entry(event)), (("send_private_msg", 71002), private))
    event, went, q = reach.goes(q, "转告另一位", {"person_id": cal})
    opened = reach.entry(event)
    ctx.equal("somebody she knows only from a group is written to in private, in a conversation of their own",
              (went, o.rows("SELECT scope,actor_stage,bot_stage FROM entries WHERE id=?", opened)),
              (("send_private_msg", 71003), [("private", his["assignment"], o.bot["assignment"])]))
    page = tool("read_chat", {"target": {"conversation_id": private}})
    ctx.equal("what was just sent elsewhere can be read there, and the turn goes on",
              sorted(row["content"] for row in page["events"] if row["content"].startswith("转告")),
              ["转告 account", "转告 conversation", "转告 person"])
    event, went, q = reach.goes(q, "转告那个群", {"space_id": reach.space(GROUPS["701"])})
    ctx.equal("a group the asking person never spoke in is written to", went, ("send_group_msg", 701))
    reach.end(q, asked)
    answer = reach.hears(hers, "收到", "--accept")
    wire, q = o.wire(reach.model)
    reach.end(q, answer)
    ctx.equal("what she sent stands in that person's history, in the window it was sent to, and names what asked for it",
              [(fields, text) for role, _, fields, text in reach.history(wire) if role == "assistant"],
              [("|转达:#%d" % asked, "转告 " + name) for name in ("person", "account", "conversation")])
    reach.bea, reach.hers, reach.private = bea, hers, private


def others(reach):
    """A Work of the turn, and a turn of Yuki's own."""
    ctx, o = reach.ctx, reach.o
    asked, _, q = reach.turn("开个任务去转告", "700")
    reply(q, calls=[call("reach-work", "manage_task", {"action": "start", "goal": "转告"})])
    _, q = o.wire(reach.model)
    _, went, q = reach.goes(q, "任务转告", {"person_id": reach.bea})
    ctx.equal("a Work writes where its turn may", went, ("send_private_msg", 71002))
    reply(q, calls=[call("reach-rest", "wait", {"for": [{"seconds": 3600}]})])
    o.finished(asked)

    o.op("main", "register", "self", "reach-self", reach.entry(asked))
    execution = o.op("main", "trigger", "reach-self", "once", json.dumps({"text": "想起一件事"}))["execution"]
    _, q = o.wire(reach.model)
    own, went, q = reach.goes(q, "没有请求事件", {"person_id": reach.bea})
    reply(q, "NO_REPLY")
    o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
    answer = reach.hears(reach.hers, "嗯", "--accept")
    wire, q = o.wire(reach.model)
    reach.end(q, answer)
    name = "a turn of her own writes to a person, and what nobody asked for names no message"
    ctx.equal(name, (went, [(fields, text) for _, event, fields, text in reach.history(wire) if event == own]),
              (("send_private_msg", 71002), [("", "没有请求事件")]))
    ctx.witness(RELAY + "test_r7_send_without_request_event_keeps_no_cause", name)


def refused(reach):
    ctx, o = reach.ctx, reach.o
    paused, (account,) = reach.person("71004")
    paused_entry = reach.entry(reach.hears(account, "以后停用"))
    o.op("person", "set-enabled", paused, "false")
    silent, _ = reach.person("71005")
    erased, (account,) = reach.person("71006")
    o.op("privacy", "erase", "reach-erased", erased, json.dumps([reach.hears(account, "会被删除")]))
    gone, (account,) = reach.person("71007")
    gone_entry = reach.entry(reach.hears(account, "以后被忘记"))
    o.op("privacy", "forget", "reach-forgotten", gone)
    twice, (first, _) = reach.person("71008", "71009")
    reach.hears(first, "有两个号")
    shut = json.dumps(["qq", "compact", "702"], separators=(",", ":"))
    reach.hears(o.user, "没有开放的群", space=shut)
    group_binding, = o.rows("SELECT b.id FROM contact_space_bindings b WHERE b.native='701'")[0]
    asked, _, q = reach.turn("都试一遍", "700")
    sent = o.rows("SELECT count(*) FROM social_outbound")
    cases = (("a disabled person", {"person_id": paused}, "contact_not_allowed"),
             ("a disabled person's conversation", {"conversation_id": paused_entry}, "contact_not_allowed"),
             ("a person who never wrote to her", {"person_id": silent}, "contact_not_allowed"),
             ("a person whose only message was erased", {"person_id": erased}, "contact_not_allowed"),
             ("a forgotten person", {"person_id": gone}, "contact_not_allowed"),
             ("a forgotten person's conversation", {"conversation_id": gone_entry}, "contact_not_allowed"),
             ("a person nobody knows", {"person_id": str(uuid.uuid4())}, "contact_not_allowed"),
             ("a group that is not open to her", {"space_id": reach.space(shut)}, "space_not_allowed"),
             ("a conversation that does not exist", {"conversation_id": str(uuid.uuid4())}, "target_not_found"),
             ("a group's binding", {"binding_id": group_binding}, "binding_unavailable"),
             ("a binding that does not exist", {"binding_id": str(uuid.uuid4())}, "binding_unavailable"),
             ("a person with two accounts", {"person_id": twice}, "binding_required"))
    told, q = reach.tries(q, *(target for _, target, _ in cases))
    for (who, _, code), result in zip(cases, told):
        ctx.equal("a send to %s is refused" % who, (result.get("ok"), result.get("error")), (False, code))
    ctx.equal("a person with two accounts is refused with both to choose from", len(told[-1].get("bindings", [])), 2)
    ctx.equal("none of the refused sends reaches QQ or is kept", (reach.quiet(), o.rows("SELECT count(*) FROM social_outbound")),
              (True, sent))
    reach.end(q, asked)


def radar(reach):
    """A group turn finds a Telegram group by the name it shares with its own, reads it, and answers where it was asked."""
    ctx, o, name = reach.ctx, reach.o, "雷达讨论"
    group = json.dumps(["telegram", "compact", "-10088001"], separators=(",", ":"))
    bot = o.op("account", "open", "telegram", "compact", "88001", 1, "--start", 1)
    said, people = [], []
    for n in range(2):
        who = str(uuid.uuid4())
        o.op("person", "create", who)
        author = o.op("account", "open", "telegram", "compact", "9100%d" % n, 1, "--person", who, "--start", 1)
        people.append(who)
        said.append(reach.hears(author, "雷达站方案%d" % n, space=group, bot=bot, topic="17", group_name=name, reply_bot="88001"))
    entry = reach.entry(said[0])
    decoy = reach.hears(o.user, "雷达站在QQ说过的另一件事", space=GROUPS["700"], group_name=name)
    asked, _, q = reach.turn("查看TG同名群的雷达站记录", "700")
    home = reach.entry(asked)

    def read(tool, query):
        nonlocal q
        key = str(uuid.uuid4())
        reply(q, calls=[call(key, tool, query)])
        wire, q = o.wire(reach.model)
        return next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == key)

    directory = read("find_contacts", {"type": "group", "platform": "telegram", "name": name})
    found = "a group turn finds the Telegram group that has its own group's name"
    ctx.equal(found, (len(directory["items"]), [c["conversation_id"] for i in directory["items"] for c in i["conversations"]],
                      entry != home), (1, [entry], True))
    history = read("read_chat", {"target": {"conversation_id": entry}, "platform": "telegram", "scope": "group", "query": "雷达站"})
    whole = "it reads every author there, in the topic it was said in, and not its own group's message"
    ctx.equal(whole, (sorted((row["event_id"], row["person_id"]) for row in history["events"]), decoy in ids(history),
                      [(s["platform"], s["scope"], s["thread_id"], s["name"]) for s in history["sources"]],
                      any("conversation_id" in row for row in history["events"])),
              (sorted(zip(said, people)), False, [("telegram", "group", "17", name)], False))
    silent = "finding and reading it asks no platform for anything"
    ctx.equal(silent, (reach.quiet(), o.rows("SELECT count(*) FROM social_outbound WHERE entry=?", entry)), (True, [(0,)]))
    text = "TG记录：" + "；".join(row["content"] for row in history["events"])
    (event,), q = reach.send(q, text)
    reach.end(q, asked)
    answered = "the answer goes to the QQ group it was asked in, as it was written, and nothing goes to Telegram"
    ctx.equal(answered, (reach.sent[-1], reach.entry(event), o.rows(
        "SELECT stage,json_extract(body,'$.message[0].data.text') FROM personal_live_deliveries WHERE event=?", event),
        o.rows("SELECT count(*) FROM social_outbound WHERE entry=?", entry)),
              (("send_group_msg", text), home, [(o.bot["assignment"], text)], [(0,)]))
    ctx.witness(ROUND + "test_qq_discovers_telegram_group_reads_all_authors_and_replies_to_original_entry",
                found, whole, silent, answered)


def commands(reach):
    """A command is a message of its conversation, for the next turn and for read_chat."""
    ctx, o = reach.ctx, reach.o
    command = o.human("/ai help", GROUPS["700"])
    o.until(lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", command))
    o.until(lambda: select.select([reach.qq.socket], [], [], 0.05)[0])
    packet = reach.qq.receive()
    reach.qq.send({"status": "ok", "retcode": 0, "data": {"message_id": 9999}, "echo": packet["echo"]})
    asked, history, q = reach.turn("刚才的命令", "700")
    reply(q, calls=[call("reach-command", "read_chat", {"limit": 5})])
    wire, q = o.wire(reach.model)
    page = json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == "reach-command"))
    ctx.equal("a command stands in the history a turn reads and in what read_chat finds",
              ([text for _, event, _, text in history if event == command], command in ids(page)), (["/ai help"], True))
    reach.end(q, asked)


def threads(reach):
    """A group's topics are conversations of the one group, and so is one stored before its platform was known."""
    ctx, o = reach.ctx, reach.o
    space = reach.space(GROUPS["701"])
    home = o.rows("SELECT id FROM entries WHERE space=?", GROUPS["701"])[0][0]
    legacy, topics = str(uuid.uuid4()), {str(uuid.uuid4()): str(index) for index in range(23)}
    fixture(o, ("UPDATE contact_spaces SET name='原群' WHERE id=?", (space,)),
            ("INSERT INTO entries(id,scope,space) VALUES(?,'group',?)", (legacy, space)),
            *(("INSERT INTO entries(id,scope,space,topic) VALUES(?,'group',?,?)", (entry, GROUPS["701"], topic))
              for entry, topic in topics.items()))
    asked, _, q = reach.turn("那个群有哪些话题", "700")
    queries = [{"target": {"space_id": space}}, {"target": {"space_id": space}, "platform": "qq"}]
    reply(q, calls=[call("threads-%d" % n, "find_contacts", query) for n, query in enumerate(queries)])
    wire, q = o.wire(reach.model)
    told = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
    (item,), (qq,) = (told["threads-%d" % n]["items"] for n in range(2))
    name = "a group is one contact with all its topics, and a conversation of an unknown platform names none"
    ctx.equal(name, (item["type"], item["name"], {row["conversation_id"]: (row.get("platform"), row.get("thread_id"))
                                                  for row in item["conversations"]}),
              ("group", "原群", {legacy: (None, None), home: ("qq", None),
                               **{entry: ("qq", topic) for entry, topic in topics.items()}}))
    absent = "it says nothing of a platform rather than an empty one, and is not among the group's conversations on QQ"
    ctx.equal(absent, ([key for row in item["conversations"] if row["conversation_id"] == legacy
                        for key in ("platform", "thread_id") if key in row],
                       legacy in {row["conversation_id"] for row in qq["conversations"]}, len(qq["conversations"])), ([], False, 24))
    ctx.witness(DIRECTORY + "test_group_conversations_flatten_threads_and_keep_legacy_unknown_platform", name, absent)
    reach.end(q, asked)


def once(reach):
    """What many turns showed alike is stored once, and each turn only names it."""
    rows = reach.o.rows("SELECT item,revision,source_key,source_hash,message FROM compact_view_items")
    reach.ctx.equal("a message that several turns showed alike is stored once",
                    (reach.o.rows("SELECT count(*) FROM compact_view_texts"), len(rows) > 3 * len(set(rows))), ([(len(set(rows)),)], True))


def forgotten(reach):
    """What stays of Yuki's words when the person who had her write them is forgotten (upstream
    `people_repository.py:1349-1361`): what she said to others, without its cause and without the reply."""
    ctx, o = reach.ctx, reach.o
    secret, rin_native = "只告诉Yuki的那句话", "71010"
    _, (rin,) = reach.person(rin_native)
    who, = o.rows("SELECT original_person FROM assignments WHERE id=?", rin["assignment"])[0]
    mika, (hers,) = reach.person("71011")
    reach.hears(hers, "以前说过一句")

    def heard(account, text, **fields):
        event = reach.hears(account, text, "--accept", **fields)
        wire, q = o.wire(reach.model)
        return event, wire, q

    def yuki(wire):
        return [(event, fields, text) for role, event, fields, text in reach.history(wire) if role == "assistant"]

    asked, _, q = heard(rin, secret)
    relay, _, q = reach.goes(q, "有人让我转告你", {"person_id": mika})
    (private,), q = reach.send(q, "好，我去说")
    reach.end(q, asked)
    spoken, _, q = heard(rin, "群里问一句", space=GROUPS["701"], native_id="88010")
    (answer,), q = reach.send(q, "群里答一句", reply_to_event_id=spoken)
    reach.end(q, spoken)
    event, wire, q = heard(hers, "知道了")
    reach.end(q, event)
    named = "a relay to another person names the message that asked for it, and carries nothing of it"
    ctx.equal(named, (yuki(wire), secret in json.dumps(wire, ensure_ascii=False)),
              ([(relay, "|转达:#%d" % asked, "有人让我转告你")], False))

    def stored(event):
        """The sent message and its planned part: their segments, or none."""
        (body, params), = o.rows("SELECT s.body,p.params FROM personal_deliveries d JOIN social_outbound s ON s.id=d.outbound"
                                 " JOIN social_parts p ON p.namespace=s.namespace AND p.child=s.child WHERE d.event=?", event)
        return [[part["type"] for part in json.loads(one).get("message", [])] for one in (body, params)]

    before = stored(answer)
    o.op("privacy", "forget", "reach-relay", who)
    ctx.equal("her answer in the group stays without the reply it was, and what she told the person in private is gone",
              (before, stored(answer), stored(private), stored(relay)),
              ([["reply", "text"]] * 2, [["text"]] * 2, [[], []], [["text"]] * 2))
    event, wire, q = heard(hers, "后来呢")
    kept = "once the asker is forgotten the relay is still there, and names nothing"
    ctx.equal(kept, (yuki(wire), o.rows("SELECT count(*) FROM events WHERE id=? AND envelope='{}'", asked)),
              ([(relay, "", "有人让我转告你")], [(1,)]))
    ctx.witness(RELAY + "test_r4_r8_private_to_another_private_and_forget", named, kept)
    reply(q, calls=[call("take-back", "recall_message", {"event_id": relay})])
    packet = reach.qq.receive()
    reach.qq.send({"status": "ok", "retcode": 0, "data": {}, "echo": packet["echo"]})
    wire, q = o.wire(reach.model)
    reach.end(q, event)
    ctx.equal("and it can still be taken back", packet["action"], "delete_msg")

    event, wire, q = heard(hers, "群里说了什么", space=GROUPS["701"])
    reply(q, calls=[call("kept-answer", "read_chat", {"limit": 30})])
    shown = yuki(wire)
    wire, q = o.wire(reach.model)
    reach.end(q, event)
    page = json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == "kept-answer"))
    ctx.equal("in the group, whose window upstream starts anew, only read_chat still finds her answer",
              (answer in [event for event, _, _ in shown], [row["content"] for row in page["events"] if row["event_id"] == answer]),
              (False, ["群里答一句"]))


def quoted(reach):
    """Somebody answers a message of hers that no platform echoed: its number names it all the same."""
    ctx, o = reach.ctx, reach.o
    _, (account,) = reach.person("71030")
    asked = reach.hears(account, "说点什么", "--accept")
    _, q = o.wire(reach.model)
    (said,), q = reach.send(q, "这是我说的")
    reach.end(q, asked)
    number, = o.rows("SELECT s.locator FROM social_outbound s JOIN personal_deliveries d ON d.outbound=s.id WHERE d.event=?", said)[0]
    answer = reach.hears(account, "", "--accept", segments=[{"type": "reply", "native_id": number}, {"type": "text", "text": "真的吗"}])
    wire, q = o.wire(reach.model)
    shown = next(m["content"] for m in reversed(wire["messages"]) if isinstance(m.get("content"), str) and "真的吗" in m["content"])
    ctx.equal("a reply to a message of hers names it and brings its words, though no platform echoed it",
              ("#%d|回复:#%d" % (answer, said) in shown, "这是我说的" in shown, "账本外" in shown), (True, True, False))
    reach.end(q, answer)


def underway(reach):
    """Somebody is forgotten while two messages are on their way (upstream `social/confirmed_content.py`): the one they
    asked for leaves no words, the one that only read them is kept. What is kept says neither who they were, wherever
    their ID stands (`people_repository.py:758-800`), nor a number they held when it was written."""
    ctx, o, marker = reach.ctx, reach.o, "[已删除用户]"
    sen, (his, lent) = reach.person("71020", "71023")
    nao, (nao_account,) = reach.person("71021")
    mei, (mei_account,) = reach.person("71024")
    _, (asker,) = reach.person("71022")
    private = reach.entry(reach.hears(his, "只在私聊里说过话"))
    for account in (nao_account, mei_account):
        reach.hears(account, "以前说过一句")

    def text(event):
        frame = json.loads(o.rows("SELECT envelope FROM events WHERE id=?", event)[0][0])
        return "".join(part["text"] for part in frame["segments"])

    typed = "%s 有 71020 和 71023，不是 710201、x71020" % sen
    before = reach.hears(asker, typed)
    o.seq += 1
    o.op("account", "transfer", lent["assignment"], 100 * o.seq, 100 * o.seq, "--person", nao)
    after = reach.hears(asker, typed)
    plain = reach.hears(asker, "一共 71020 元")

    def way(account, target, words, reads=None):
        """A turn whose message QQ has been asked to send and has not answered."""
        event = reach.hears(account, "帮我说一声", "--accept")
        _, q = o.wire(reach.model)
        if reads:
            reply(q, calls=[call("way-read-%d" % event, "read_chat", {"target": {"conversation_id": reads}})])
            wire, q = o.wire(reach.model)
            ctx.check("the turn read what the person had said", "只在私聊里说过话" in json.dumps(wire, ensure_ascii=False))
        reply(q, calls=[call("way-%d" % event, "send", {"text": words, "target": {"person_id": target}})])
        return event, reach.qq.receive()

    his_turn, first = way(his, mei, "他托我说的话")
    asked, second = way(asker, nao, "%s（71020）说好，71023 与 710201 不变" % sen, private)
    o.op("privacy", "forget", "reach-underway", sen)
    for number, packet in ((9701, first), (9702, second)):
        reach.qq.send({"status": "ok", "retcode": 0, "data": {"message_id": number}, "echo": packet["echo"]})
    sent = "SELECT json_extract(s.body,'$.message[0].data.text') FROM social_outbound s WHERE s.locator=?"
    ctx.equal("a message on its way when somebody is forgotten is kept without them, and one they had asked for is not",
              [o.until(lambda: o.rows(sent, locator)) for locator in ("9701", "9702")],
              [[(None,)], [("%s（%s）说好，71023 与 710201 不变" % (marker, marker),)]])
    ctx.equal("both turns end there, and the message they had asked for is nowhere",
              (o.until(lambda: o.rows("SELECT state FROM executions WHERE source IN(?,?) AND state='held'", his_turn, asked)[1:]),
               o.rows("SELECT count(*) FROM social_parts WHERE instr(params,'他托我说的话')")), ([("held",)], [(0,)]))
    ctx.equal("a person's ID typed in a message goes with the numbers they held when it was sent, and no other number",
              [text(event) for event in (before, after, plain)],
              ["%s 有 %s 和 %s，不是 710201、x71020" % (marker, marker, marker),
               "%s 有 %s 和 71023，不是 710201、x71020" % (marker, marker), "一共 71020 元"])
    event, wire, q = (lambda e: (e, *o.wire(reach.model)))(reach.hears(nao_account, "收到", "--accept"))
    ctx.equal("whom it went to reads it in their next turn", [row[2:] for row in reach.history(wire) if row[0] == "assistant"],
              [("|转达:#%d" % asked, "%s（%s）说好，71023 与 710201 不变" % (marker, marker))])
    reach.end(q, event)
