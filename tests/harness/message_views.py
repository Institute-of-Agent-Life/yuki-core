"""What becomes of a QQ message: the words and mentions the gateway keeps of it, and the line the model reads."""
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing

from tests.harness.compact import call, reply
from tests.harness.group_names import BOT, NORMALIZER, OTHER, Groups, space
from tests.peers.chat.recorder import Recorder

LINE = re.compile(r"\[\d\d:\d\d:\d\d｜(?P<name>[^|\]]+)\|person:(?P<person>[0-9a-f-]{36})\]\n"
                  r"#(?P<id>\d+)\|提及:(?P<target>[^>]+)>(?P<words>[^\n]*)")
CHAT, VIEWS, OWN, FIRST, KEPT = "901", "902", "903", "904", "905"
RETIRED = "8001"
SNAPSHOTS = "tests/integration/test_mention_snapshots.py::"
SELF = "tests/unit/test_event_prompt_self_mentions.py::"
MENTIONS = "tests/unit/test_event_prompt_mentions.py::"
BARE = "tests/integration/test_bare_mention_e2e.py::"
PROFILE = "tests/integration/test_passive_profile_reply.py::"


def at(target, name=None):
    return {"type": "at", "data": {"qq": str(target), **({} if name is None else {"name": name})}}


def text(words):
    return {"type": "text", "data": {"text": words}}


def quoted(native, words=None):
    return {"type": "reply", "data": {"id": str(native), **({} if words is None else {"text": words})}}


def asked_for(peer):
    """The core's question what a quoted message says. What it asks of a new connection is answered on the way."""
    while (frame := peer.receive())["action"] != "get_msg":
        peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {}})
    return frame


def scenes(ctx):
    # Only what mentions the Bot is accepted, except in the group whose every line the model is to read.
    g = Groups(ctx, "message-views", {**dict.fromkeys((CHAT, OWN, FIRST, KEPT), "mention"), VIEWS: "open"}, 0)
    o = g.o
    settings = o.svc.data / "yuki.toml"
    plain = settings.read_text(encoding="utf-8")
    with g.running():
        for native in ("201", "202"):
            person = str(uuid.uuid4())
            o.op("person", "create", person)
            o.op("account", "open", "qq", "compact", native, 1, "--person", person, "--start", 1)
        retired = o.op("account", "open", "qq", "compact", RETIRED, 1, "--start", 1)["assignment"]
        with closing(sqlite3.connect(g.database, timeout=5)) as db, db:
            db.execute("UPDATE assignments SET status='disabled' WHERE id=?", (retired,))
    with Recorder() as model:
        o.config(model, binding=False)
        view = View(ctx, g, model)
        with g.running(), closing(g.connect()) as view.peer:
            bare(ctx, view)
            first_reply(ctx, view)
            named = mentions(ctx, view)
            seen_names(ctx, view)
            own_quote(ctx, view)
            own_words(ctx, view)
        settings.write_text(settings.read_text(encoding="utf-8").replace('name="Yuki"', 'name="ゆき"'), encoding="utf-8")
        with g.running(), closing(g.connect()) as view.peer:
            name = "a message quoted after the character was renamed mentions her by her new name"
            ctx.check(name, '"text":"@ゆき 笨蛋"' in view.quote(VIEWS, named))
            ctx.witness(SELF + "test_rename_shows_the_new_character_name", name)
    ctx.write("message-views.json", view.requests)
    settings.write_text(plain, encoding="utf-8")
    with g.running(), closing(g.connect()) as peer:
        normalized(ctx, g, peer)
    return {"requests": len(view.requests)}


class View:
    """The model's side of the conversation: each message that asks the Bot, and the request it leads to."""

    def __init__(self, ctx, g, model):
        self.ctx, self.g, self.model, self.peer, self.requests = ctx, g, model, None, []

    def packet(self, group, *parts, user="200", nickname="Alice"):
        return self.g.packet(group, "", user=user, sender={"nickname": nickname, "card": nickname}, message=list(parts))

    def request(self):
        """The next request, as the model reads it after its instructions, and the queue its answer goes to."""
        wire, answer = self.g.o.wire(self.model)
        shown = "\n".join(str(m.get("content") or "") for m in wire["messages"] if m["role"] != "system")
        self.requests.append(shown)
        return wire, shown, answer

    def ask(self, packet):
        """A message that asks the Bot, which says nothing to it."""
        event = self.g.deliver(self.peer, packet)[0]
        _, shown, answer = self.request()
        reply(answer, "NO_REPLY")
        self.g.o.finished(event)
        return shown

    def quote(self, group, packet):
        return self.ask(self.packet(group, quoted(packet["message_id"]), at(BOT), text(" 看这句")))

    def line(self, packet, shown):
        """The one line of a message in a request, from its number on."""
        event = self.g.stored(packet)[0][0]
        found = re.findall(r"^#%d(?:\||>).*$" % event, shown, re.M)
        if len(found) != 1:
            raise AssertionError("the message has %d lines in the request" % len(found))
        return found[0]

    def account(self, packet, position):
        raw, = self.g.o.rows("SELECT envelope FROM events WHERE id=?", self.g.stored(packet)[0][0])[0]
        return json.loads(raw)["segments"][position]["account"]


def bare(ctx, view):
    """Somebody only mentions the Bot: the model reads it like any other line."""
    asked = view.ask(view.packet(CHAT, at(BOT), text(" 帮我看看这个安装脚本"), nickname="甲"))
    called = view.ask(view.packet(CHAT, at(BOT), user="201", nickname="乙"))
    other = view.ask(view.packet(CHAT, at(BOT), user="202", nickname="丙"))
    ordinary, line, second = LINE.search(asked), list(LINE.finditer(called))[-1], list(LINE.finditer(other))[-1]
    word = ordinary["words"].split()[0]
    same = "a bare mention is a line like an ordinary one, of its own sender and with nothing added"
    ctx.equal(same, (word, ordinary["name"], ordinary["words"], line["name"], line["words"],
                     line["target"] == ordinary["target"], line["person"] != ordinary["person"],
                     called.rstrip().endswith(line[0])),
              ("@Yuki", "甲", "@Yuki 帮我看看这个安装脚本", "乙", word, True, True, True))
    kept = "the next request keeps the bare mention byte for byte beside a second caller's own"
    ctx.equal(kept, (line[0] in other, second["name"], second["words"], other.rstrip().endswith(second[0])),
              (True, "丙", word, True))
    shown = view.ask(view.packet(CHAT, quoted(999999901, "装之前要注意什么"), at(BOT), user="201", nickname="乙"))
    last = list(LINE.finditer(re.sub(r"\|回复:[^|]*\|", "|", shown)))[-1]
    quote = "a bare mention with a quote keeps the quoted words and the mention"
    ctx.equal(quote, ("装之前要注意什么" in shown, last["words"]), (True, word))
    ctx.witness(BARE + "test_a_bare_mention_is_shown_like_any_other_line", same, kept, quote)

    shown = view.ask(view.packet(CHAT, quoted(999999902, "quoted"), at(BOT), {"type": "face", "data": {"id": "14"}},
                                 text("ok")))
    face = "a quote keeps its words and a QQ face reads as its name"
    ctx.equal(face, ('"text":"quoted"' in shown, "[QQ表情：微笑]" in shown), (True, True))
    ctx.witness(NORMALIZER + "test_reply_text_and_face_placeholder_are_supported", face)

    nothing = view.packet(CHAT)
    view.peer.send(nothing)
    after = view.ask(view.packet(CHAT, at(BOT), text(" 之后")))
    empty = "a message that carries nothing is neither stored nor asked of the model"
    ctx.equal(empty, (view.g.stored(nothing), "之后" in after, view.model.wires.empty()), ([], True, True))
    ctx.witness(BARE + "test_an_event_that_carries_nothing_never_reaches_the_model", empty)


def first_reply(ctx, view):
    """The first message of a mention is answered from what it carries; nobody's profile is read for it."""
    g, o = view.g, view.g.o
    for n, sender in enumerate(({}, {"nickname": "平台昵称", "card": "群内名片"})):
        packet = view.packet(FIRST, at(BOT), text(" 请回复这条消息"))
        packet["sender"] = sender
        event = g.deliver(view.peer, packet)[0]
        _, shown, answer = view.request()
        reply(answer, calls=[call("first-reply-%d" % n, "send", {"text": "收到"})])
        actions = []
        while not actions or actions[-1]["action"] != "send_group_msg":
            actions.append(view.peer.receive())
            view.peer.send({"echo": actions[-1]["echo"], "status": "ok", "retcode": 0,
                            "data": {"message_id": 95000 + n}})
        _, _, answer = view.request()
        reply(answer, "NO_REPLY")
        o.finished(event)
        (author, raw), = o.rows("SELECT raw_actor,envelope FROM events WHERE id=?", event)
        kept = json.loads(raw).get("sender") or {}
        sent = o.rows("SELECT s.locator,s.stage FROM social_outbound s JOIN executions x ON x.id=s.namespace"
                      " WHERE x.source=?", event)
        name = "a mention is answered from the message alone, whose sender " + ("has names" if sender else "has no name")
        asked = [a["action"] for a in actions if a["action"] not in ("get_login_info", "get_status", "get_version_info")]
        ctx.equal(name, (view.line(packet, shown).endswith(">@Yuki 请回复这条消息"), asked,
                         actions[-1]["params"]["message"], author, kept.get("nickname") or "", kept.get("card") or "", sent),
                  (True, ["send_group_msg"], [text("收到")], o.actor, sender.get("nickname", ""), sender.get("card", ""),
                   [(str(95000 + n), o.bot["assignment"])]))
        ctx.witness(PROFILE + "test_native_mention_reaches_first_reply_without_remote_profile_reads[sender_fields%d]" % n,
                    name)


def mentions(ctx, view):
    """Each mention is read under the name of who it names: in the message's own request, later, and in a quote."""
    def seen(name, packet, names, words):
        """The message's line in its own request and in the next one, and the words of it that a reply quotes.
        names: what is shown for each segment that is a mention, by the segment's place."""
        shown = [view.ask(packet), view.quote(VIEWS, packet)]
        named = ",".join("%s/@{account:%s}" % (label, view.account(packet, place)) for place, label in names)
        line = "#%d%s>%s" % (view.g.stored(packet)[0][0], "|提及:" + named if named else "", words)
        ctx.equal(name, ([view.line(packet, request) for request in shown],
                         '"text":' + json.dumps(words, ensure_ascii=False) in shown[1]), ([line] * 2, True))
        return name

    called = view.packet(VIEWS, at(BOT, "Agent"), text(" 笨蛋"), nickname="查无此人")
    name = seen("Yuki's own mention is read under her name, with the name the group shows", called,
                [(0, "Yuki(显示为Agent)")], "@Yuki 笨蛋")
    ctx.equal("Yuki's own mention names her own account", view.account(called, 0), view.g.o.bot["account"])
    ctx.witness(SELF + "test_native_self_mention_reads_as_current_character_name_in_every_view", name,
                "Yuki's own mention names her own account")

    name = seen("a mention that already has Yuki's name says it once",
                view.packet(VIEWS, at(BOT, "Yuki"), text(" 在吗")), [(0, "Yuki")], "@Yuki 在吗")
    ctx.witness(SELF + "test_self_mention_already_named_after_the_character_has_no_alias_label", name)

    packet = view.packet(VIEWS, at(10023, "Agent"), text(" 和 "), at(10023, "BOT yuki"), text(" 都在，"), at(BOT, "Agent"),
                         text(" 也在"))
    name = seen("members who have a Bot's name keep it, and only Yuki's own mention is hers", packet,
                [(0, "Agent"), (2, "BOT yuki"), (4, "Yuki(显示为Agent)")], "@Agent 和 @BOT yuki 都在，@Yuki 也在")
    ctx.witness(SELF + "test_member_mentions_and_literal_text_keep_their_event_time_names", name)

    name = seen("words that only look like a mention are left as they are", view.packet(VIEWS, text("@Agent 是谁")), [],
                "@Agent 是谁")
    ctx.witness(SELF + "test_literal_at_text_without_a_native_span_is_untouched", name)

    packet = view.packet(VIEWS, at(10021, "油桃"), text(" 这句和你说，"), at(10022, "远野"), text(" 那句和你说；"),
                         at(10021, "油桃"), text(" 再确认。"), nickname="发言人")
    name = seen("members are read by their names, where and as often as they were mentioned", packet,
                [(0, "油桃"), (2, "远野"), (4, "油桃")], "@油桃 这句和你说，@远野 那句和你说；@油桃 再确认。")
    ctx.witness(MENTIONS + "test_canonical_mentions_keep_original_names_and_positions_in_every_prompt_view", name)

    # The first text is a literal look-alike of the mention that follows it; blanks around both are cleaned.
    packet = view.packet(VIEWS, text(" \r\n[提及1002]\x00 \t"), at(1002, "名字0"), text("  \r\n "), at(1003, "名字1"),
                         text(" \r\n"))
    shown = view.ask(packet)
    event, stored, _ = view.g.stored(packet)[0]
    raw = json.loads(view.g.o.rows("SELECT envelope FROM events WHERE id=?", event)[0][0])
    spans = [segment["span"] for segment in raw["segments"] if segment["type"] == "mention"]
    name = "a mention keeps its place through the cleaning of blanks, and its look-alike stays text"
    ctx.equal(name, ([stored[span["start"]:span["end"]] for span in spans],
                     ">[提及1002] \t@名字0\n @名字1" in shown), (["[提及1002]", "[提及1003]"], True))
    ctx.witness(NORMALIZER + "test_native_mention_spans_survive_whitespace_cleanup_without_replacing_literal_text", name)
    return called


def seen_names(ctx, view):
    """A mention that brings no name has the one its target went by here, and keeps it."""
    g, o = view.g, view.g.o

    def frozen(packet):
        """What is stored of a message: its envelope and whom it mentions."""
        (envelope, mentioned), = o.rows("SELECT envelope,mentions FROM events WHERE id=?", g.stored(packet)[0][0])
        return json.loads(envelope), json.loads(mentioned)

    for user in ("201", "202"):
        view.ask(view.packet(VIEWS, text("我在"), user=user, nickname="card-100" + user[-1]))
    packet = view.packet(VIEWS, text("  [提及201] "), at(201), text("请问"), at(202), at(201), at("all"))
    shown = view.line(packet, view.ask(packet))
    first = frozen(packet)
    named = "a mention without a name is read by the name its target went by in the group, in its own place"
    ctx.equal(named, (shown.endswith(">[提及201] @card-1001请问@card-1002@card-1001@全体成员"),
                      [row["label"] for row in first[1]], first[1][0]["original"] == first[1][2]["original"] is not None),
              (True, ["card-1001", "card-1002", "card-1001", "全体成员"], True))
    original = view.packet(VIEWS, at(201), text("旧问题"))
    view.ask(original)
    heir = str(uuid.uuid4())
    o.op("person", "create", heir, name="create the person the account goes to")
    held, = o.rows("SELECT s.id FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE a.native='201'"
                   " AND s.status='active'")[0]
    moment = int(time.time()) * 1000
    o.op("account", "transfer", held, moment, moment, "--person", heir, name="hand the mentioned account on")
    view.ask(view.packet(VIEWS, text("我换名片了"), user="201", nickname="新群名片"))
    view.peer.send(packet)
    g.passed(view.peer)
    kept = "a message that arrives again keeps the names it was first read with"
    ctx.equal(kept, (len(g.stored(packet)), frozen(packet) == first), (1, True))
    ctx.witness(SNAPSHOTS + "test_names_stay_in_native_positions_and_replay_keeps_original_snapshot", named, kept)

    current = view.packet(VIEWS, quoted(original["message_id"], "伪造引用@今日名字"), at(201), text("现在的问题 "),
                          at(RETIRED), text(" 以及纯文字@Yuki"))
    shown = view.ask(current)
    quote = "a quote keeps the names its message was read with, and a switched-off Bot of hers is still Yuki"
    ctx.equal(quote, ('"text":"@card-1001旧问题"' in shown, "伪造引用" in shown,
                      view.line(current, shown).endswith(">@新群名片现在的问题 @Yuki 以及纯文字@Yuki"),
                      frozen(original)[1][0]["original"] != frozen(current)[1][0]["original"],
                      frozen(current)[1][1]["original"]), (True, False, True, True, None))

    view.peer.quotes = True
    asking = view.packet(VIEWS, quoted(999999903), text("当前句子"))
    view.peer.send(asking)
    asked = asked_for(view.peer)
    view.peer.send({"echo": asked["echo"], "status": "ok", "retcode": 0, "data": {
        "message_id": 999999903, "sender": {"user_id": 202, "nickname": "丙"},
        "message": [at(201, "捕获旧群名片"), text(" 原引用")]}})
    event = o.until(lambda: g.stored(asking))[0][0]
    _, shown, answer = view.request()
    reply(answer, "NO_REPLY")
    o.finished(event)
    view.peer.quotes = False
    captured = "a quoted message the core never heard is read from the platform, under the names it was sent with"
    ctx.equal(captured, ((asked["action"], asked["params"]), '"text":"@捕获旧群名片 原引用"' in shown,
                         o.rows("SELECT state,target FROM event_reply_links WHERE event=?", event)),
              (("get_msg", {"message_id": 999999903}), True, [("external", None)]))
    ctx.witness(SNAPSHOTS + "test_captured_quote_without_keeper_keeps_its_native_name", captured)


def own_quote(ctx, view):
    """A reply to words of the Bot that only the platform still has is said to her, on arrival and in its turn."""
    g, o = view.g, view.g.o
    works = []
    for native, author, *mention in ((999999911, BOT), (999999912, "202", at(BOT)), (999999913, "202")):
        view.peer.quotes = True
        packet = view.packet(CHAT if author == BOT or mention else VIEWS, quoted(native), *mention, text("查一下这句"))
        view.peer.send(packet)
        asked = asked_for(view.peer)
        view.peer.send({"echo": asked["echo"], "status": "ok", "retcode": 0, "data": {
            "message_id": native, "sender": {"user_id": int(author)}, "message": [text("之前的话")]}})
        event = o.until(lambda: g.stored(packet))[0][0]
        view.peer.quotes = False
        reply(view.request()[2], calls=[call("look-%d" % native, "read_chat", {"limit": 1})])
        reply(view.request()[2], "NO_REPLY")
        o.finished(event)
        works.append(o.rows("SELECT count(*) FROM work_accept_sources WHERE event=?", event)[0][0])
    ctx.equal("a turn asked by a reply to the Bot's own words, or by a mention, becomes a Work when it looks something"
              " up, and one of open talk does not", works, [1, 1, 0])


def own_words(ctx, view):
    """Yuki's own message that looks like a note about a picture or a voice is still her words."""
    g, o = view.g, view.g.o
    for n, words in enumerate(("[表情：这只是普通正文]", "[语音：示例发送了一条语音，声线：名字]")):
        event = g.deliver(view.peer, view.packet(OWN, at(BOT), text(" 说一句 %d" % n)))[0]
        reply(view.request()[2], calls=[call("own-words-%d" % n, "send", {"text": words})])
        while (frame := view.peer.receive())["action"] != "send_group_msg":
            view.peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {}})
        view.peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 95100 + n}})
        reply(view.request()[2], "NO_REPLY")
        o.finished(event)
        event = g.deliver(view.peer, view.packet(OWN, at(BOT), text(" 然后呢 %d" % n)))[0]
        wire, _, answer = view.request()
        reply(answer, "NO_REPLY")
        o.finished(event)
        said = [m["content"] for m in wire["messages"] if m["role"] == "assistant" and isinstance(m.get("content"), str)]
        name = "what Yuki said is read back whole, though it looks like a note about media: %d" % n
        ctx.check(name, any(content.endswith(words) for content in said))
        ctx.witness(MENTIONS + "test_outbound_text_is_not_hidden_by_media_like_wording[%s]"
                    % words.encode("unicode_escape").decode(), name)


def normalized(ctx, g, peer):
    """What the gateway stores: the text with its markers, who was mentioned, and whether the Bot was asked."""
    o = g.o

    def store(group, *parts, sender=None, **fields):
        packet = g.packet(group, "", sender=sender or {"nickname": "tester", "card": "card"}, message=list(parts), **fields)
        event = g.deliver(peer, packet)[0]
        (raw, where, asked), = o.rows(
            "SELECT e.envelope,d.space,EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=e.id) FROM events e"
            " JOIN entries d ON d.id=e.entry_id WHERE e.id=?", event)
        frame = json.loads(raw)
        members = [s["native"] for s in frame["segments"]
                   if s["type"] == "mention" and s["native"] not in (BOT, OTHER, "all")]
        return frame, where, asked == 1, list(dict.fromkeys(members))

    def named(frame):
        return frame["sender"].get("nickname") or "", frame["sender"].get("card") or ""

    def witness(test, name):
        ctx.witness(NORMALIZER + test, name)

    private = store(None, text("hello"), sender={"nickname": "tester"})
    group = store(KEPT, at(BOT), text(" question"))
    name = "a private text and a group mention keep their words, place and sender"
    ctx.equal(name, (private[0]["text"], private[1], named(private[0]), group[0]["text"], group[1], group[2],
                     named(group[0])),
              ("hello", None, ("tester", ""), "[提及Agent] question", space("qq", KEPT), True, ("tester", "card")))
    witness("test_private_text_and_group_mention_normalize", name)

    # raw_message is the adapter's own rendering, which may have lost or rewritten what was sent.
    frame, _, asked, _ = store(KEPT, at(BOT), text(" question"), raw_message="question", to_me=True)
    name = "a mention missing from the rendered copy of a message is still the message's"
    ctx.equal(name, (frame["text"], asked), ("[提及Agent] question", True))
    witness("test_group_mention_uses_original_message_after_nonebot_strips_at", name)

    frame, _, asked, _ = store(KEPT, at(BOT))
    name = "a message that is only a mention of the Bot asks it"
    ctx.equal(name, (frame["text"], asked), ("[提及Agent]", True))
    witness("test_group_message_with_only_bot_mention_keeps_empty_text_trigger", name)

    frame, _, _, members = store(KEPT, text("原始"), at(12345678), text("内容"), raw_message="被适配器改写的内容")
    name = "the segments are the message, whatever its rendered copy says"
    ctx.equal(name, (frame["text"], members), ("原始[提及12345678]内容", ["12345678"]))
    witness("test_original_message_is_the_only_authoritative_segment_source", name)

    frame, _, asked, members = store(KEPT, at(OTHER), text("和"), at(12345678), at("all"), at(12345678), at(87654321),
                                     at(BOT))
    name = "mentions keep their targets and order, and either Bot's is Yuki's"
    ctx.equal(name, (frame["text"], asked, members),
              ("[提及Agent]和[提及12345678][提及全体成员][提及12345678][提及87654321][提及Agent]", True,
               ["12345678", "87654321"]))
    witness("test_mentions_keep_real_targets_and_order_across_yuki_presences", name)

    frame, _, _, members = store(KEPT, at(BOT), at(12345678), text("叫小明"))
    name = "another member's mention keeps their number beside the Bot's"
    ctx.equal(name, (members, "[提及12345678]叫小明" in frame["text"], frame["segments"][1]["native"]),
              (["12345678"], True, "12345678"))
    witness("test_other_member_mentions_keep_real_identity", name)

    frame, _, _, members = store(KEPT, at(BOT), at("all"), text("看看"))
    name = "a mention of everybody names nobody"
    ctx.equal(name, (members, "[提及全体成员]看看" in frame["text"]), ([], True))
    witness("test_at_all_is_not_exposed_as_a_user_target", name)

    frame, *_ = store(None, {"type": "image", "data": {"file": "https://invalid.test/a"}})
    name = "a picture alone leaves its marker in the text"
    ctx.equal(name, (frame["text"], frame["segments"][0]["type"], frame["segments"][0]["kind"]),
              ("[图片附件0]", "media", "image"))
    witness("test_image_attachment_has_stable_history_marker", name)

    link = "https://y.music.163.com/m/album?id=242154493&userid=1001"
    card = {"app": "com.tencent.tuwen.lua", "view": "news", "prompt": "[分享]分享专辑: 中国有弹舌", "meta": {"news": {
        "desc": "by MC啊显/MC赵小六", "jumpUrl": link, "tag": "网易云音乐", "title": "分享专辑: 中国有弹舌"}}}
    frame, *_ = store(None, {"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}})
    name = "a shared album becomes bounded words, its title and its link"
    ctx.equal(name, (frame["segments"][0]["kind"], frame["segments"][0]["card"]["summary"],
                     frame["segments"][0]["card"]["url"], frame["text"]),
              ("json", "分享专辑: 中国有弹舌", link,
               "[用户分享了一个网易云专辑]\n标题：分享专辑: 中国有弹舌\n说明：by MC啊显/MC赵小六\n来源：网易云音乐\n"
               "网易云专辑 ID：242154493\n链接：" + link))
    witness("test_netease_album_share_card_becomes_bounded_chat_context", name)

    g.deliver(peer, g.packet(KEPT, "hello", user=RETIRED, sender={"nickname": "Bot", "card": "退役账号群名片"}))
    frame, _, asked, _ = store(KEPT, at(RETIRED))
    name = "a mention of her switched-off Bot is said to her, under no name of the account's own"
    ctx.equal(name, (asked, frame["segments"][0]["label"]), (True, ""))
    quote = "a quote keeps the names its message was read with, and a switched-off Bot of hers is still Yuki"
    for test in ("test_retired_presence_is_member_and_quote_keeps_accepted_names",
                 "test_missing_name_uses_local_source_display_only_without_claiming_old_owner"):
        ctx.witness(SNAPSHOTS + test, name, quote)

    peer.quotes = True

    def quoting(native, author, words):
        """A message of the group that quotes one the core has nothing of, which the platform then tells it."""
        packet = g.packet(KEPT, "", message=[quoted(native), text("这句")])
        peer.send(packet)
        asked = asked_for(peer)
        peer.send({"echo": asked["echo"], "status": "ok", "retcode": 0, "data": {
            "sender": {"user_id": int(author)}, "message": [text(words)]}})
        event = o.until(lambda: g.stored(packet))[0][0]
        (raw, accepted), = o.rows("SELECT envelope,EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=e.id)"
                                  " FROM events e WHERE e.id=?", event)
        return (json.loads(raw)["segments"][0].get("snapshot") or {}).get("text"), accepted == 1

    ctx.equal("a quote of what the Bot itself once said is said to her, and one of a member's words is not",
              [quoting(999999904, BOT, "我说过"), quoting(999999905, "202", "丙说过")], [("我说过", True), ("丙说过", False)])

    kept, = o.rows("SELECT id FROM events WHERE instr(envelope,'丙说过')")[0]
    leaver = g.packet(KEPT, "", user="202", message=[{"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}}])
    event = g.deliver(peer, leaver)[0]
    (before, person), = o.rows("SELECT envelope,raw_actor FROM events WHERE id=?", event)
    o.op("privacy", "forget", "shared-card-erasure", person)
    o.until(lambda: o.rows("SELECT source FROM invalidated_sources WHERE source=?", event))
    ctx.equal("a share card's words are erased with the message that brought it",
              ("中国有弹舌" in before, o.rows("SELECT envelope FROM events WHERE id=?", event)), (True, [("{}",)]))
    left = json.loads(o.rows("SELECT envelope FROM events WHERE id=?", kept)[0][0])
    ctx.equal("what somebody forgotten said leaves the message that quoted it, which was never stored itself, and that message stays",
              (left["segments"][0].get("snapshot"), "这句" in json.dumps(left, ensure_ascii=False), "202" in json.dumps(left["segments"][0])),
              (None, True, False))
    ctx.equal("a quote brings back nothing that somebody forgotten said", quoting(999999906, "202", "忘掉的话"), (None, False))
    again = g.packet(KEPT, "", message=[quoted(leaver["message_id"]), text("这句呢")])
    peer.send(again)
    o.until(lambda: g.stored(again))
    ctx.check("a forgotten message is never asked for again",
              all(frame["action"] != "get_msg" for frame in ([] if peer.idle(0.4) else peer.held)))
