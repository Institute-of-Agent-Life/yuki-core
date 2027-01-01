"""Sends as the platform gets them: whom a name in them mentions, what their receipt says of it, and what a file, its
caption and its quote become. Bots are loopback OneBot peers; the database is written only where upstream's tests do."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

from tests.harness.group_recovery import Room
from tests.harness.skills import Site

MENTIONS = "tests/integration/test_indexed_mention_delivery.py::"
NATIVE = "tests/integration/test_native_social_delivery.py::"
IDENTITY = "tests/unit/test_message_transport_identity.py::"
GROUPS = {name: str(840 + n) for n, name in enumerate(
    ("unknown", "time", "same", "explicit", "target", "invoking", "moved", "split", "wait", "partial", "files", "moving",
     "keys", "longest", "nested", "none", "arrived", "outsider", "physical", "silent", "all", "acks", "twice", "slow", "calm",
     "both", "again", "namesake", "alone", "paced"))}
QUERIES = "tests/unit/test_social_content_queries.py::"
PLATFORMS = "tests/integration/test_social_mention_platforms.py::"
LONG = "tests/integration/test_long_text_split_delivery.py::"
LOST = object()
FAILED = {"status": "failed", "retcode": 100}


class Talk(Room):
    def __init__(self, ctx):
        super().__init__(ctx, "social-delivery", {**dict.fromkeys(GROUPS.values(), "open"), GROUPS["calm"]: "mention"})
        self.sent, self.epoch = 0, 1_700_000_000
        fixtures = self.o.svc.data / "media-inputs/fixtures"
        fixtures.mkdir(parents=True)
        (fixtures / "report.txt").write_bytes(b"original")
        with (self.o.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write("[qq.reply]\nmax_qq_message_chars=16\nhard_max_messages=20\n[media]\ngateway_transfer_directory="
                         + json.dumps(str(self.o.svc.data / "media-transfer")) + "\n")

    def say(self, where, user, name, *parts, at=0, native=None, bot="100"):
        """A message of a group, `at` seconds into the scene, and its event."""
        self.mid += 1
        native = self.mid if native is None else native
        self.peers[bot].send({
            "post_type": "message", "message_type": "group", "sub_type": "normal", "group_id": int(GROUPS[where]),
            "self_id": int(bot), "user_id": int(user), "message_id": native, "time": self.epoch + at,
            "sender": {"nickname": name}, "message": list(parts) or [{"type": "text", "data": {"text": "hello"}}]})
        return self.o.until(lambda: self.event(native, bot))[0][0]

    def event(self, native, bot="100"):
        return self.o.rows("SELECT id FROM events WHERE source_key=? AND bot_stage=?", str(native), self.stages[bot])

    def turn(self, where, bot="100"):
        """A turn of the owner of the group, who is called Owner, and the event it answers."""
        event = self.say(where, "200", "Owner", bot=bot)
        return self.o.op("ingress", "claim", event, name="claim the message")["execution"], event

    def pin(self, group, bot):
        """The group's messages come in through this Bot from now on."""
        self.edit(("DELETE FROM recovered_groups WHERE native_group=?", (group,)),
                  ("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('compact',?,?,1,1)",
                   (group, self.stages[bot])))

    def reassigned(self, bot, where):
        """A message that the Bot hears in a group as number 777. Its account gets a new assignment then, which the
        next start uses."""
        self.connect(bot)
        self.pin(GROUPS[where], bot)
        event = self.say(where, "200", "Owner", native=777, bot=bot)
        self.leave(bot)
        old, at = self.stages[bot], (self.epoch + 10) * 1000
        self.stages[bot] = self.o.op("account", "transfer", old, at, at, name="give the account a new assignment")["assignment"]
        self.pin(GROUPS[where], bot)
        settings = self.o.svc.data / "yuki.toml"
        settings.write_text(settings.read_text(encoding="utf-8").replace(old, self.stages[bot]), encoding="utf-8")
        return event

    def account(self, native):
        return self.o.rows("SELECT id FROM accounts WHERE platform='qq' AND native=?", native)[0][0]

    def deliver(self, execution, operation):
        return self.o.op("social", "deliver", execution, operation, self.o.actor, name="deliver the send " + operation)

    def intend(self, execution, operation, payload, **options):
        return self.o.svc.command("operator", "effect", "intent", execution, operation, self.o.actor, "external", "send",
                                  json.dumps(payload, ensure_ascii=False), name="record the send " + operation, **options)

    def send(self, execution, operation, payload, *answers, bot="100", between=None):
        """A send: the frames that left, and its receipt. Each frame is answered in turn, by default with a message ID;
        LOST loses the answer with the connection. `between` runs while the first frame waits for its answer."""
        self.intend(execution, operation, payload)
        frames, answers = [], list(answers)
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.deliver, execution, operation)
            while not pending.done():
                peer = self.peers.get(bot)
                if peer is None or peer.idle(0.05):
                    if peer is None:
                        break
                    continue
                frames.append(peer.receive())
                if between is not None:
                    between = between()
                answer = answers.pop(0) if answers else None
                if answer is LOST:
                    self.leave(bot)
                    break
                self.sent += 1
                answer = answer or {"data": {"message_id": 880000 + self.sent}}
                peer.send({"echo": frames[-1]["echo"], "status": "ok", "retcode": 0, "data": {}, **answer})
            receipt = pending.result(timeout=15)
        return [(frame["action"], frame["params"]) for frame in frames], receipt

    def result(self, execution, operation):
        """What the send's own receipt says of it."""
        return json.loads(self.o.rows("SELECT result FROM operations WHERE namespace=? AND operation_id=?",
                                      execution, operation)[0][0])

    def kept(self, execution, receipt):
        """The ledger's copy of each part that arrived, in order."""
        rows = [self.o.rows("SELECT body FROM social_outbound WHERE namespace=? AND child=?", execution, part["child"])
                for part in receipt["parts"]]
        return [json.loads(row[0][0]) for row in rows if row]

    def facts(self, execution):
        return [self.o.rows("SELECT * FROM %s WHERE namespace=? ORDER BY rowid" % table, execution)
                for table in ("operations", "social_plans", "social_parts", "social_outbound")]

    def transfer(self, native, person):
        held = self.o.rows("SELECT s.id FROM assignments s JOIN accounts a ON a.id=s.account_id"
                           " WHERE a.native=? AND s.status='active'", native)[0][0]
        # What is said from now on is said after it.
        self.epoch = 1_750_000_000
        self.o.op("account", "transfer", held, self.epoch * 1000, self.epoch * 1000, "--person", person,
                  name="hand the account %s on" % native)


def text(words):
    return {"type": "text", "data": {"text": words}}


def at(native, name=None):
    return {"type": "at", "data": {"qq": str(native), **({} if name is None else {"name": name})}}


def states(receipt):
    return [part["state"] for part in receipt["parts"]]


def targets(frames):
    return [part["data"]["qq"] for _, params in frames for part in params.get("message", ()) if part["type"] == "at"]


def named(result):
    return [item["account_id"] for item in result.get("mentioned_accounts", ())]


def scenes(ctx):
    talk = Talk(ctx)
    with talk.o.svc.running(environment=talk.environment), ExitStack() as stack:
        stack.callback(talk.close)
        talk.connect("100")
        names(ctx, talk)
        parts(ctx, talk)
        files(ctx, talk)
        choices(ctx, talk)
        receipts(ctx, talk)
        identity(ctx, talk)
        merged(ctx, talk)
        from tests.harness import own_name  # it builds on this module
        own_name.scenes(ctx, talk)
    settings = talk.o.svc.data / "yuki.toml"
    with Site() as site:
        settings.write_text(settings.read_text(encoding="utf-8").replace(
            "max_qq_message_chars=16\nhard_max_messages=20", "max_qq_message_chars=200\nhard_max_messages=2").replace(
            "[media]\n", "[media]\ndownload_origins=" + json.dumps([site.origin]) + "\n"), encoding="utf-8")
        with talk.o.svc.running(environment=talk.environment), ExitStack() as stack:
            stack.callback(talk.close)
            talk.connect("100")
            long(ctx, talk)
            from tests.harness import qq_files  # it builds on this module
            qq_files.scenes(ctx, talk, site)
            original = talk.reassigned("102", "again")
        with talk.o.svc.running(environment=talk.environment), ExitStack() as stack:
            stack.callback(talk.close)
            talk.connect("102")
            reply = talk.say("again", "200", "Owner", {"type": "reply", "data": {"id": "777"}}, text("hello"), at=11,
                             bot="102")
            name = "a reply still names its message after the Bot's account has got a new assignment"
            ctx.equal(name, talk.o.rows("SELECT l.state,l.target,q.bot_stage=o.bot_stage FROM event_reply_links l"
                                        " JOIN events q ON q.id=l.event JOIN events o ON o.id=? WHERE l.event=?", original,
                                        reply), [("linked", original, 0)])
            ctx.witness(IDENTITY + "test_native_reply_survives_a_new_assignment_of_the_same_receiving_account", name)
        settings.write_text(settings.read_text(encoding="utf-8").replace("hard_max_messages=2\n", "hard_max_messages=20\n"),
                            encoding="utf-8")
        pause = {"DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS": "1.5", "DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS": "1.5"}
        with talk.o.svc.running(environment={**talk.environment, **pause}), ExitStack() as stack:
            stack.callback(talk.close)
            talk.connect("102")
            paced(ctx, talk)
    return {"sends": talk.o.rows("SELECT operation_id,state,result FROM operations WHERE target='send' ORDER BY rowid")}


def paced(ctx, talk):
    """The pause that the settings ask for between the parts of one send."""
    talk.pin(GROUPS["paced"], "102")
    execution, _ = talk.turn("paced", bot="102")
    talk.intend(execution, "paced", {"text": "first\nsecond\nthird"})
    peer, words, early = talk.peers["102"], [], []
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(talk.deliver, execution, "paced")
        for _ in range(3):
            frame = peer.receive()
            words.append(frame["params"]["message"])
            talk.sent += 1
            peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 880000 + talk.sent}})
            if len(words) < 3:
                early.append(not peer.idle(1.2))
        receipt = pending.result(timeout=15)
    name = "each further part of a send waits for the pause that is set, after the one before has arrived"
    ctx.equal(name, (words, early, states(receipt)),
              ([[text("first")], [text("second")], [text("third")]], [False, False], ["confirmed"] * 3))
    ctx.witness("tests/unit/test_social_prepared_delivery.py::"
                "test_sequence_keeps_configured_delay_between_confirmed_parts", name)


def names(ctx, talk):
    talk.say("unknown", "200", "Owner", text("hello "), at("10055", "Ice"), at=1)
    talk.say("unknown", "10055", "Ice", at=3)
    execution, _ = talk.turn("unknown")
    frames, receipt = talk.send(execution, "both-ways", {"text": "前😀@ Ice，后@Ice！"})
    ice, result = talk.account("10055"), talk.result(execution, "both-ways")
    written = [part["mention"] for body in talk.kept(execution, receipt) for part in body["message"] if part["type"] == "at"]
    name = "somebody first mentioned and then heard is one account, whom a send mentions wherever it has the name"
    ctx.equal(name, (states(receipt), frames, result.get("mentioned_accounts"), "unresolved_mentions" in result,
                     [(item["account"], item["text"]) for item in written]),
              (["confirmed"], [("send_group_msg", {"group_id": int(GROUPS["unknown"]), "message": [
                  text("前😀"), at("10055"), text("，后"), at("10055"), text("！")]})],
               [{"account_id": ice, "display_name": "Ice", "reference": "@{account:%s}" % ice}], False,
               [(ice, "@ Ice"), (ice, "@Ice")]))
    ctx.witness(MENTIONS + "test_prior_unknown_native_mention_and_current_name_are_one_account", name)

    first = talk.say("explicit", "200", "Diana", at=1)
    talk.say("explicit", "201", "Diana", at=2)
    execution = talk.o.op("ingress", "claim", first, name="claim the message")["execution"]
    owner, other = talk.account("200"), talk.account("201")
    frames, _ = talk.send(execution, "explicit", {"text": "@{account:%s} 第一条" % owner})
    later, original = talk.send(execution, "original", {"text": "@Diana 原文"})
    before = talk.facts(execution)
    talk.say("explicit", "200", "Diana", at=10)
    again = talk.deliver(execution, "original")
    name = "an account named outright is mentioned, and a send keeps whom it first mentioned"
    ctx.equal(name, (targets(frames), named(talk.result(execution, "explicit")), targets(later),
                     named(talk.result(execution, "original")), again == original, talk.facts(execution) == before,
                     talk.peers["100"].idle(0.3)), (["200"], [owner], ["201"], [other], True, True, True))
    ctx.witness(MENTIONS + "test_explicit_account_and_original_receipt_keep_the_frozen_target", name)

    for user, second in (("200", 1), ("201", 2), ("201", 3)):
        talk.say("target", user, "Diana", at=second)
    event = talk.say("invoking", "200", "Diana", at=10)
    execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
    space, = talk.o.rows("SELECT id FROM contact_spaces WHERE space_key=?",
                         json.dumps(["qq", "compact", GROUPS["target"]], separators=(",", ":")))[0]
    frames, receipt = talk.send(execution, "elsewhere", {"text": "@ Diana 去目标群", "target": {"space_id": space}})
    name = "a name is looked up in the group the send goes to, not in the one it was asked for in"
    ctx.equal(name, (states(receipt), targets(frames), [params["group_id"] for _, params in frames],
                     named(talk.result(execution, "elsewhere"))),
              (["confirmed"], ["201"], [int(GROUPS["target"])], [other]))
    ctx.witness(MENTIONS + "test_natural_name_uses_the_destination_conversation_not_the_invoking_one", name)

    same_name(ctx, talk, "time", "False")


def same_name(ctx, talk, where, param):
    """Two members with one name, the message of one of them arriving late."""
    for user, second in (("200", 1), ("201", 4), ("200", 2)):
        talk.say(where, user, "Diana", at=second)
    asked = talk.say(where, "10055", "Ice", at=5)
    execution = talk.o.op("ingress", "claim", talk.say(where, "200", "Diana", at=3), name="claim the message")["execution"]
    frames, receipt = talk.send(execution, "same-name-" + where, {"text": "@Diana 看看，@ Diana！"})
    name = "of two members with one name the one whose message is the latest is meant, whichever came in last: " + where
    ctx.equal(name, (asked > 0, states(receipt), targets(frames), named(talk.result(execution, "same-name-" + where))),
              (True, ["confirmed"], ["201", "201"], [talk.account("201")]))
    ctx.witness(MENTIONS + "test_same_name_uses_message_time_not_last_seen_or_late_arrival[%s]" % param, name)


def parts(ctx, talk):
    ice = talk.account("201")
    talk.say("split", "201", "Ice", at=1)
    execution, _ = talk.turn("split")
    words = "前😀@ Ice 看看。\n后@Ice 再见。"
    frames, original = talk.send(execution, "split", {"text": words})
    before = talk.facts(execution)
    again = talk.deliver(execution, "split")
    name = "a name in each of two parts is one account of the receipt, and a replay sends neither part again"
    ctx.equal(name, (states(original), targets(frames), named(talk.result(execution, "split")), again == original,
                     talk.facts(execution) == before, talk.peers["100"].idle(0.3)),
              (["confirmed"] * 2, ["201"] * 2, [ice], True, True, True))
    ctx.witness(MENTIONS + "test_split_mentions_and_replay_only_report_confirmed_original_parts", name)

    talk.say("wait", "201", "Ice", at=1)
    execution, _ = talk.turn("wait")
    heard = []
    frames, receipt = talk.send(execution, "wait", {"text": "@ Ice 等待实际网关"},
                                between=lambda: heard.append(talk.say("wait", "200", "Owner", at=3)))
    name = "a message is stored while a send waits for the platform"
    ctx.equal(name, (len(heard), states(receipt), targets(frames)), (1, ["confirmed"], ["201"]))
    ctx.witness(MENTIONS + "test_preparation_releases_reader_before_network_and_other_writer_can_commit", name)

    talk.say("partial", "201", "Ice", at=1)
    execution, _ = talk.turn("partial")
    words = "@ Ice 首段已送达。\n@Owner 第二段未知。"
    frames, receipt = talk.send(execution, "partial", {"text": words}, None, LOST)
    told = talk.result(execution, "partial")
    talk.connect("100")
    again = talk.deliver(execution, "partial")
    kept = talk.kept(execution, receipt)
    name = "a send of which one part arrived names only whom that part mentions, and is not sent again"
    ctx.equal(name, (states(receipt), targets(frames), named(told), again == receipt, talk.peers["100"].idle(0.3),
                     len(kept), "首段已送达" in json.dumps(kept, ensure_ascii=False)),
              (["confirmed", "unknown"], ["201", "200"], [ice], True, True, 1, True))
    ctx.witness(MENTIONS + "test_partial_send_reports_only_the_successfully_mentioned_account", name)

    for lost, param in ((False, "False"), (True, "True")):
        execution, _ = talk.turn("split")
        operation, payload = "long-" + param.lower(), {"text": "原始消息" * 1500}
        frames, receipt = talk.send(execution, operation, payload, *([LOST] if lost else []))
        if not lost:
            talk.leave("100")
        before = talk.facts(execution)
        again = talk.deliver(execution, operation)
        talk.intend(execution, operation, {"text": "changed"}, accepted=False)
        after = talk.facts(execution)
        talk.connect("100")
        found = set(states(receipt))
        name = "a long send is answered from its receipts while the Bot is away, and its call takes no other text: " + param
        ctx.equal(name, (len(frames) > 1, "unknown" in found, found == {"confirmed"}, again == receipt, after == before,
                         talk.peers["100"].idle(0.3)), (not lost, lost, not lost, True, True, True))
        ctx.witness(NATIVE + "test_sequence_replay_reads_confirmed_or_unknown_facts_while_disconnected[%s]" % param, name)


def files(ctx, talk):
    def turn(key):
        execution, event = talk.turn("files")
        talk.o.op("social", "bind-media", execution, talk.o.actor, key, "file", "report.txt", "fixtures/report.txt",
                  name="bind the file " + key)
        return execution, event, {"file": {"artifact_id": key}}

    uploaded = {"data": {"file_id": "/social-delivery"}}

    def sent(frames):
        return [action for action, _ in frames]

    execution, _, file = turn("doc-lost")
    frames, receipt = talk.send(execution, "lost-file", {**file, "text": "caption"}, LOST)
    before = talk.facts(execution)
    talk.connect("100")
    again = talk.deliver(execution, "lost-file")
    name = "a file whose answer is lost stays unknown, and the same call sends neither it nor its caption"
    ctx.equal(name, (sent(frames), states(receipt)[0], talk.kept(execution, receipt), again == receipt,
                     talk.facts(execution) == before, talk.peers["100"].idle(0.3)),
              (["upload_group_file"], "unknown", [], True, True, True))
    ctx.witness(NATIVE + "test_native_timeout_is_unknown_and_same_call_never_retries", name)

    for outcome, answer, state in (("failed", FAILED, "failed"), ("timeout", LOST, "unknown")):
        execution, _, file = turn("doc-" + outcome)
        frames, receipt = talk.send(execution, "caption-" + outcome, {**file, "text": "附言"}, uploaded, answer)
        if answer is not LOST:
            talk.leave("100")
        again = talk.deliver(execution, "caption-" + outcome)
        talk.connect("100")
        name = "a file that arrived is not uploaded again when its caption does not: " + outcome
        ctx.equal(name, (sent(frames), states(receipt), again == receipt, talk.peers["100"].idle(0.3)),
                  (["upload_group_file", "send_group_msg"], ["confirmed", state], True, True))
        ctx.witness(NATIVE + "test_qq_confirmed_file_is_not_reuploaded_when_caption_fails[%s]" % outcome, name)

    transfer = talk.o.svc.data / "media-transfer"
    for number, (data, locator) in enumerate((({}, None), ({"file_id": "a-file"}, None), ({"message_id": 12}, "12"))):
        execution, _, file = turn("doc-receipt-%d" % number)
        lying = []
        frames, receipt = talk.send(execution, "receipt-%d" % number, file, {"data": data}, between=lambda: lying.extend(
            path.read_bytes() for path in transfer.iterdir()))
        name = "a file's receipt names only the message number it was answered with, and its copy is gone then: %d" % number
        ctx.equal(name, (sent(frames), [part["locator"] for part in receipt["parts"]], states(receipt), lying,
                         [path.name for path in transfer.iterdir()]),
                  (["upload_group_file"], [locator], ["confirmed"], [b"original"], []))
        ctx.witness(IDENTITY + "test_qq_file_ack_never_fabricates_a_message_reference[ack%d-%s]" % (number, locator), name)

    execution, _, file = turn("doc-full")
    relative, = talk.o.rows("SELECT relative FROM media_transfer_files WHERE version='doc-full' AND state='ready'")[0]
    # Something that is no file lies where the copy for the gateway has to go.
    (transfer / relative).unlink(missing_ok=True)
    (transfer / relative).mkdir()
    talk.intend(execution, "full", file)
    talk.o.svc.command("operator", "social", "deliver", execution, "full", talk.o.actor, accepted=False,
                       name="refuse the send full")
    lost = talk.o.rows("SELECT state FROM social_parts WHERE namespace=? AND operation_id='full'", execution)
    silent = talk.peers["100"].idle(0.3)
    (transfer / relative).rmdir()
    frames, receipt = talk.send(execution, "full", file, uploaded)
    name = "a file that cannot be laid down for the gateway is known to be unsent: nothing leaves, and it still can be sent"
    ctx.equal(name, (lost, silent, sent(frames), states(receipt)),
              ([("prepared",)], True, ["upload_group_file"], ["confirmed"]))
    ctx.witness(IDENTITY + "test_qq_actual_handoff_write_failure_is_known_unsent", name)

    execution, _, file = turn("doc-preflight")
    group = GROUPS["files"]
    # The group is switched off while the file is on its way, and on again before the same call is repeated.
    frames, receipt = talk.send(execution, "caption-preflight", {**file, "text": "附言"}, uploaded, between=lambda: talk.edit(
        ("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('compact',?,?,0,1)",
         (group, talk.stages["100"]))))
    talk.edit(("DELETE FROM recovered_groups WHERE native_group=?", (group,)))
    again = talk.deliver(execution, "caption-preflight")
    name = "a send that may not go on after its file ends there, and the same call sends neither the caption nor the file"
    ctx.equal(name, (sent(frames), states(receipt), receipt["state"], talk.result(execution, "caption-preflight")["error"],
                     again == receipt, talk.peers["100"].idle(0.3)),
              (["upload_group_file"], ["confirmed", "prepared"], "unknown", "delivery_uncertain", True, True))
    ctx.witness(NATIVE + "test_qq_confirmed_file_is_not_reuploaded_when_caption_fails[preflight]", name)

    for caption, param in (("", ""), ("文件附言", "\\u6587\\u4ef6\\u9644\\u8a00")):
        execution, event, file = turn("doc-quote-%d" % len(caption))
        operation = "file-quote-%d" % len(caption)
        native, = talk.o.rows("SELECT source_key FROM events WHERE id=?", event)[0]
        frames, receipt = talk.send(execution, operation, {**file, "text": caption, "reply_to": event}, uploaded)
        kept = talk.kept(execution, receipt)
        again = talk.deliver(execution, operation)
        lines = [params["message"] for action, params in frames if action == "send_group_msg"]
        name = "a file has no quote of its own, the ledger keeps what it answers, and its caption has the quote: %d" \
            % len(caption)
        ctx.equal(name, (sent(frames), set(states(receipt)), [body.get("answers") for body in kept], lines,
                         "answers" in json.dumps([params for _, params in frames]), again == receipt,
                         talk.peers["100"].idle(0.3)),
                  (["upload_group_file", "send_group_msg"][:len(kept)], {"confirmed"}, [event, None][:2 if caption else 1],
                   [[{"type": "reply", "data": {"id": native}}, text(caption)]] if caption else [], False, True, True))
        ctx.witness(NATIVE + "test_qq_file_keeps_internal_reply_on_first_part_without_fake_native_reference[%s]" % param, name)

    # Upstream hands on the account of the one who asked; here it is another member's, whose mention this is about.
    account = talk.account("201")
    execution, _, file = turn("doc-mention")
    frames, receipt = talk.send(execution, "file-mention", {**file, "text": "@{account:%s}附言" % account}, uploaded)
    caption = talk.kept(execution, receipt)[1]["message"]
    before = talk.facts(execution)
    talk.say("moved", "201", "Ice", at=1)
    mover, _ = talk.turn("moved")
    # The account goes to another person between the two parts of a send that mentions it in the second.
    moved, after = talk.send(mover, "moved", {"text": "这条正文照常送达\n@Ice 也在"},
                             between=lambda: talk.transfer("201", talk.o.actor))
    again = talk.deliver(execution, "file-mention")
    name = "a caption keeps the account it mentions, and is not sent again once the account is another person's"
    ctx.equal(name, (sent(frames), states(receipt), frames[1][1]["message"], caption[0]["mention"]["account"],
                     caption[0]["mention"]["text"][:1], caption[1:], again == receipt, talk.facts(execution) == before,
                     talk.peers["100"].idle(0.3)),
              (["upload_group_file", "send_group_msg"], ["confirmed"] * 2, [at("201"), text("附言")], account, "@",
               [text("附言")], True, True, True))
    ctx.witness(NATIVE + "test_qq_file_caption_keeps_canonical_segments_and_does_not_reupload", name)
    name = "an account that goes to another person while a send is under way is still mentioned as it was planned"
    ctx.equal(name, (states(after), targets(moved), named(talk.result(mover, "moved"))),
              (["confirmed"] * 2, ["201"], [account]))
    ctx.witness(MENTIONS + "test_recipient_transfer_after_preparation_does_not_block_the_real_source", name)


def choices(ctx, talk):
    """Which member a name in a send is."""
    def mentions(name, where, payload, expected, test, execution=None):
        """A send of these words mentions these accounts, by their numbers, and leaves as these segments."""
        execution = execution or talk.turn(where)[0]
        frames, receipt = talk.send(execution, name, {"text": payload})
        result = talk.result(execution, name)
        found = (set(states(receipt)), targets(frames), named(result))
        meant = "a send mentions who is meant: " + name
        ctx.equal(meant, found,
                  ({"confirmed"}, expected, list(dict.fromkeys(talk.account(native) for native in expected))))
        ctx.witness(test, meant)
        return frames

    talk.say("longest", "201", "Ice")
    talk.say("longest", "10055", "Iceberg")
    mentions("the longest name", "longest", "@Iceberg 看这里", ["10055"],
             QUERIES + "test_longest_name_selects_the_complete_recipient")
    talk.say("nested", "10055", "A@B")
    talk.say("nested", "201", "B")
    talk.say("nested", "10056", "B")
    mentions("a name with an @ in it", "nested", "@A@B 看这里", ["10055"],
             QUERIES + "test_at_inside_a_longest_name_selects_only_that_recipient")

    equal = QUERIES + "test_real_equal_names_choose_latest_message_then_id_then_account[%s]"
    for native in ("10061", "10062"):
        talk.say("none", "200", "Owner", at(native, "Same"))
    first = min(("10061", "10062"), key=talk.account)
    mentions("nobody of the name has spoken", "none", "@Same 和@Same，再@ Same", [first] * 3, equal % "none")
    for native in ("10061", "10062"):
        talk.say("arrived", native, "Same", at=7)
    mentions("two of the name spoke in one second", "arrived", "@Same 和@Same，再@ Same", ["10062"] * 3, equal % "id")
    talk.say("both", "10062", "Same", at=8)
    talk.say("both", "10061", "Same", at=7)
    mentions("the later of the name came in first", "both", "@Same 和@Same，再@ Same", ["10062"] * 3, equal % "time")

    talk.say("outsider", "201", "Hermit", at=9)
    talk.mid += 1
    talk.peers["100"].send({"post_type": "message", "message_type": "private", "sub_type": "friend", "self_id": 100,
                            "user_id": 200, "message_id": talk.mid, "time": talk.epoch, "sender": {"nickname": "Hermit"},
                            "message": [text("hello")]})
    event = talk.o.until(lambda: talk.event(talk.mid))[0][0]
    private = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
    mentions("the other one of a private chat", None, "@Hermit", ["200"],
             QUERIES + "test_private_names_only_come_from_original_participant_accounts", execution=private)

    person = "00000000-0000-4000-8000-000000000729"
    talk.o.op("person", "create", person)
    talk.o.op("account", "open", "qq", "compact", "10003", 1, "--person", person, "--start", 1)
    talk.say("silent", "200", "Owner", at("10003", "未发言成员"))
    talk.edit(("UPDATE persons SET enabled=0 WHERE id=?", (person,)),
              ("UPDATE assignments SET status='disabled' WHERE original_person=?", (person,)))
    frames = mentions("somebody who never spoke and is switched off", "silent", "@未发言成员你好", ["10003"],
                         PLATFORMS + "test_target_with_no_inbound_history_and_disabled_person_can_be_mentioned")
    ctx.equal("the platform is asked nothing about whom a send mentions", frames,
              [("send_group_msg", {"group_id": int(GROUPS["silent"]), "message": [at("10003"), text("你好")]})])

    execution, _ = talk.turn("all")
    for number, (words, everyone) in enumerate((
            ("thanks @allen", False), ("@all_hands 已结束", False), ("@all2 的结果", False), ("@all 今晚开会", True),
            ("@all今晚开会", True), ("今晚开会 @all", True), ("@全体成员 今晚开会", True))):
        frames, _ = talk.send(execution, "everyone-%d" % number, {"text": words})
        (_, params), = frames
        shown = "".join(part["data"]["text"] if part["type"] == "text" else "@全体成员" for part in params["message"])
        name = "only the whole word mentions everybody: " + words
        ctx.equal(name, (targets(frames), shown),
                  (["all"], words.replace("@all", "@全体成员")) if everyone else ([], words))
        ctx.witness(PLATFORMS + "test_qq_everyone_mention_needs_the_whole_word[%s-%s]"
                    % (words.encode("unicode_escape").decode(), everyone), name)


def receipts(ctx, talk):
    """One call is one send, whatever else is under way and however the platform answers."""
    execution, _ = talk.turn("acks")
    unclear = ({}, {"message_id": ""}, {"message_id": "  "}, {"message_id": False}, {"message_id": True},
               {"message_id": {}}, {"message_id": []})
    lost, again = [], []
    for number, data in enumerate(unclear):
        frames, receipt = talk.send(execution, "unclear-%d" % number, {"text": "不确定"}, {"data": data or {"note": 1}})
        lost.append((len(frames), states(receipt), talk.kept(execution, receipt)))
        again.append(talk.deliver(execution, "unclear-%d" % number) == receipt)
    name = "an answer without a message number leaves the send unknown, and it is not sent again"
    ctx.equal(name, (lost, again, talk.peers["100"].idle(0.3)), ([(1, ["unknown"], [])] * 7, [True] * 7, True))
    sure = []
    for number, data in enumerate(({"message_id": 123}, {"message_id": "456"}, {"id": "789"})):
        _, receipt = talk.send(execution, "sure-%d" % number, {"text": "#62052>真实正文"}, {"data": data})
        sure.append((receipt["parts"][0]["locator"], [body["message"] for body in talk.kept(execution, receipt)],
                     talk.deliver(execution, "sure-%d" % number) == receipt))
    kept = "a number in either field confirms the send, whose words are kept as they were"
    ctx.equal(kept, (sure, talk.peers["100"].idle(0.3)),
              ([(number, [[text("#62052>真实正文")]], True) for number in ("123", "456", "789")], True))
    talk.o.op("social", "bind-media", execution, talk.o.actor, "doc-unnumbered", "file", "report.txt",
              "fixtures/report.txt", name="bind the file doc-unnumbered")
    _, receipt = talk.send(execution, "unnumbered", {"file": {"artifact_id": "doc-unnumbered"}}, {"data": {}})
    upload = "an uploaded file is confirmed without a message number"
    ctx.equal(upload, [(part["state"], part["locator"]) for part in receipt["parts"]], [("confirmed", None)])
    ctx.witness("tests/unit/test_social_delivery_integrity.py::"
                "test_strict_social_receipt_is_uncertain_without_resend_and_upload_stays_independent", name, kept, upload)

    concurrency = "tests/unit/test_social_concurrency.py::"
    peer = talk.peers["100"]

    def acknowledge(frame):
        talk.sent += 1
        peer.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 880000 + talk.sent}})

    execution, _ = talk.turn("twice")
    talk.intend(execution, "twice", {"text": "one"})
    with ThreadPoolExecutor(2) as pool:
        both = [pool.submit(talk.deliver, execution, "twice") for _ in range(2)]
        frame = peer.receive()
        alone = peer.idle(0.4)
        acknowledge(frame)
        done = [one.result(timeout=15)["state"] for one in both]
    name = "two calls of one send at once send it once"
    ctx.equal(name, (frame["action"], alone, peer.idle(0.3), "confirmed" in done, talk.result(execution, "twice") is not None),
              ("send_group_msg", True, True, True, True))
    ctx.witness(concurrency + "test_concurrent_same_operation_dispatches_once", name)

    slow, _ = talk.turn("slow")
    current, _ = talk.turn("twice")
    talk.intend(slow, "slow", {"text": "other"})
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(talk.deliver, slow, "slow")
        held = peer.receive()
        _, receipt = talk.send(current, "current", {"text": "current"})
        waited = not waiting.done()
        acknowledge(held)
        finished = states(waiting.result(timeout=15))
    name = "a send another group's platform is slow to answer holds up no send of this group"
    ctx.equal(name, (held["params"]["group_id"], states(receipt), waited, finished),
              (int(GROUPS["slow"]), ["confirmed"], True, ["confirmed"]))
    ctx.witness(concurrency + "test_slow_cross_space_send_does_not_block_current_group_reply", name)

    event = talk.say("calm", "200", "Owner", at("100"), text(" report"))
    execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
    frames, receipt = talk.send(execution, "explicit-report", {"text": "explicit report"})
    name = "a group she only speaks in when spoken to takes a send, and the platform is asked nothing first"
    ctx.equal(name, ([action for action, _ in frames], states(receipt)), (["send_group_msg"], ["confirmed"]))
    ctx.witness(concurrency + "test_explicit_group_send_does_not_require_autonomous_participation[True]", name)
    ctx.witness("tests/unit/test_social_prepared_delivery.py::"
                "test_known_group_route_sends_without_remote_membership_preflight[True]", name)


def long(ctx, talk):
    """A long text on its own limits: 200 characters a message, lines in at most two."""
    body = "".join("%04d" % index for index in range(250))
    account = talk.account("200")

    def words(message):
        return "".join(part["data"]["text"] for part in message if part["type"] == "text")

    execution, _ = talk.turn("time")
    for mention in (False, True):
        frames, receipt = talk.send(execution, "body-%s" % mention,
                                    {"text": ("@{account:%s} " % account if mention else "") + body})
        messages = [params["message"] for _, params in frames]
        ats = [[part for part in message if part["type"] == "at"] for message in messages]
        name = "a long text takes as many messages as it needs, each within the limit: mention %s" % mention
        ctx.equal(name, (set(states(receipt)), len(messages) > 2, max(len(words(message)) for message in messages) <= 200,
                         "".join(words(message) for message in messages).strip() == body, ats[0], any(ats[1:])),
                  ({"confirmed"}, True, True, True, [at("200")] if mention else [], False))
        ctx.witness(LONG + "test_text_beyond_hard_max_still_respects_the_message_limit[%s]" % mention, name)
    lines = ["第%d行" % index for index in range(9)]
    frames, _ = talk.send(execution, "lines", {"text": "\n".join(lines)})
    messages = [params["message"] for _, params in frames]
    name = "short lines are grouped into as many messages as are allowed"
    ctx.equal(name, (len(messages), "\n".join(words(message) for message in messages).split("\n")), (2, lines))
    ctx.witness(LONG + "test_short_lines_are_still_grouped_into_hard_max_messages", name)

    talk.say("physical", "10056", "\tIce\nOld\x00 ")
    elsewhere = talk.o.op("account", "open", "telegram", "elsewhere", "71002", 1, "--start", 1)["account"]
    unknown, physical = "00000000-0000-4000-8000-0000000007ff", talk.account("10056")
    execution, _ = talk.turn("physical")
    literal = "@{account:%s} @{account:%s}" % (unknown, elsewhere)
    frames, receipt = talk.send(execution, "physical", {"text": "@{account:%s} %s" % (physical, literal)})
    result = talk.result(execution, "physical")
    said = [segment for body in talk.kept(execution, receipt) for segment in body["message"]]
    name = "an account named outright is this platform's or stays as it was written, and the receipt says which"
    ctx.equal(name, (targets(frames), said[0]["mention"]["text"], "".join(part["data"]["text"] for part in said[1:]).strip(),
                     named(result), result["unresolved_mentions"]),
              (["10056"], "@IceOld", literal, [physical],
               [{"text": part, "error": "account_unavailable"} for part in literal.split()]))
    ctx.witness(QUERIES + "test_explicit_accounts_are_physical_and_unknown_references_keep_at", name)


def identity(ctx, talk):
    where = GROUPS["moving"]
    original = talk.say("moving", "200", "Owner", native=777)
    talk.connect("101")
    talk.pin(where, "101")
    words = "the actual native quote from the new account"
    quoted = talk.say("moving", "200", "Owner", {"type": "reply", "data": {"id": "777", "text": words}}, text("hello"),
                      native=888, bot="101")
    (envelope, same), = talk.o.rows("SELECT q.envelope,q.entry_id=o.entry_id FROM events q,events o WHERE q.id=? AND o.id=?",
                                    quoted, original)
    link = talk.o.rows("SELECT state,target FROM event_reply_links WHERE event=?", quoted)
    execution = talk.o.op("ingress", "claim", quoted, name="claim the message")["execution"]
    frames, receipt = talk.send(execution, "across", {"text": "收到", "reply_to": original}, bot="101")
    name = "a message number of one Bot's account names nothing for another's, and what a send answers is known all the same"
    ctx.equal(name, (same, link, json.loads(envelope)["segments"][0]["snapshot"]["text"], states(receipt),
                     [params["message"] for _, params in frames],
                     [body.get("answers") for body in talk.kept(execution, receipt)]),
              (1, [("external", None)], words, ["confirmed"], [[text("收到")]], [original]))
    ctx.witness(IDENTITY + "test_qq_reply_does_not_cross_the_receiving_account_namespace", name)

    original = talk.say("wait", "200", "Owner", text("the quoted message"))
    asked = talk.say("wait", "200", "Owner", {"type": "reply", "data": {"id": str(talk.mid)}}, text("read the quoted message"))
    number = str(talk.mid - 1)
    execution = talk.o.op("ingress", "claim", asked, name="claim the message")["execution"]
    frames, receipt = talk.send(execution, "quoting", {"text": "reply delivered", "reply_to": original})
    quote = {"type": "reply", "data": {"id": number}}
    name = "a send may quote the message its own message quotes, once, and the ledger keeps the quote"
    ctx.equal(name, (frames, states(receipt), talk.result(execution, "quoting") is not None,
                     [quote in body["message"] for body in talk.kept(execution, receipt)]),
              ([("send_group_msg", {"group_id": int(GROUPS["wait"]), "message": [quote, text("reply delivered")]})],
               ["confirmed"], True, [True]))
    ctx.witness("tests/integration/test_social_canonical_source.py::"
                "test_ordinary_inbound_reply_reaches_social_send_and_persists_original_receipt", name)

    bots = [talk.o.op("account", "open", "telegram", "entries", bot, 1, "--start", 1)["assignment"] for bot in ("7100", "7101")]
    person = "00000000-0000-4000-8000-000000000731"
    talk.o.op("person", "create", person)
    user = talk.o.op("account", "open", "telegram", "entries", "42", 1, "--person", person, "--start", 1)["assignment"]
    first, second, again = (talk.o.op("entry", "private", user, bot, name="open the private conversation")["entry"]
                            for bot in (*bots, bots[0]))
    people = talk.o.rows("SELECT DISTINCT s.original_person FROM entries d JOIN assignments s ON s.id=d.actor_stage"
                         " WHERE d.id IN(?,?)", first, second)
    name = "one person's private conversations with two Bots are two, each of them found again"
    ctx.equal(name, (first != second, again == first, people), (True, True, [(person,)]))
    ctx.witness("tests/unit/test_platform_entries.py::test_private_entries_share_person_without_merging_bot_history", name)
    space = json.dumps(["telegram", "entries", "-10042"], separators=(",", ":"))
    first, second, again = (talk.o.op("entry", "group", space, "--topic", topic, name="open the topic")["entry"]
                            for topic in ("1", "2", "1"))
    spaces = talk.o.rows("SELECT DISTINCT space FROM entries WHERE id IN(?,?)", first, second)
    name = "two topics of one group are two conversations of one space, each of them found again"
    ctx.equal(name, (first != second, again == first, spaces), (True, True, [(space,)]))
    ctx.witness("tests/unit/test_platform_entries.py::test_topics_keep_one_space_and_distinct_conversations", name)

    long = "x" * 128
    first = talk.say("keys", "200", "Owner", native=long + "A")
    talk.say("keys", "200", "Owner", native=long + "A")
    second = talk.say("keys", "200", "Owner", native=long + "B")
    found = talk.o.rows("SELECT e.source_key FROM events e JOIN entries d ON d.id=e.entry_id WHERE d.space=? ORDER BY e.id",
                        json.dumps(["qq", "compact", GROUPS["keys"]], separators=(",", ":")))
    name = "two message numbers that differ only after 128 characters are two messages, and each is stored once"
    ctx.equal(name, (first != second, found), (True, [(long + "A",), (long + "B",)]))
    ctx.witness(IDENTITY + "test_complete_ingress_keys_do_not_collide_at_the_old_128_boundary", name)


def merged(ctx, talk):
    """Both members with one name are one person. 201 is already the owner's account since the transfer."""
    owners = talk.o.rows("SELECT DISTINCT s.original_person FROM assignments s JOIN accounts a ON a.id=s.account_id"
                         " WHERE a.native IN('200','201') AND s.status='active'")
    ctx.equal("the two accounts with one name are one person's", owners, [(talk.o.actor,)])
    same_name(ctx, talk, "same", "True")
    execution, _ = talk.turn("wait")
    for native in ("200", "201"):
        frames, _ = talk.send(execution, "exact-" + native, {"text": "前@{account:%s}后" % talk.account(native)})
        name = "of one person's two accounts the one named is mentioned, whoever is speaking: " + native
        ctx.equal(name, [params["message"] for _, params in frames], [[text("前"), at(native), text("后")]])
        ctx.witness(PLATFORMS + "test_same_person_exact_account_does_not_follow_current_speaker[%s]"
                    % {"200": "10001", "201": "10002"}[native], name)
    talk.say("both", "201", "同名", at=20)
    event = talk.say("both", "200", "同名", at=21)
    execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
    frames, _ = talk.send(execution, "recent", {"text": "@同名看看"})
    result, account = talk.result(execution, "recent"), talk.account("200")
    name = "of one person's two accounts with one name the one that spoke last is mentioned"
    ctx.equal(name, ([params["message"] for _, params in frames], result["mentioned_accounts"],
                     "unresolved_mentions" in result),
              ([[at("200"), text("看看")]],
               [{"account_id": account, "display_name": "同名", "reference": "@{account:%s}" % account}], False))
    ctx.witness(PLATFORMS + "test_same_person_two_accounts_default_to_the_recent_speaking_account", name)
