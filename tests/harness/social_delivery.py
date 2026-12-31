"""Sends as the platform gets them: whom a name in them mentions, what their receipt says of it, and what a file, its
caption and its quote become. Bots are loopback OneBot peers; the database is written only where upstream's tests do."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

from tests.harness.group_recovery import Room

MENTIONS = "tests/integration/test_indexed_mention_delivery.py::"
NATIVE = "tests/integration/test_native_social_delivery.py::"
IDENTITY = "tests/unit/test_message_transport_identity.py::"
GROUPS = {name: str(840 + n) for n, name in enumerate(
    ("unknown", "time", "same", "explicit", "target", "invoking", "moved", "split", "wait", "partial", "files", "moving",
     "keys"))}
LOST = object()
FAILED = {"status": "failed", "retcode": 100}


class Talk(Room):
    def __init__(self, ctx):
        super().__init__(ctx, "social-delivery", dict.fromkeys(GROUPS.values(), "open"))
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
        identity(ctx, talk)
        merged(ctx, talk)
    return {"sends": talk.o.rows("SELECT operation_id,state,result FROM operations WHERE target='send' ORDER BY rowid")}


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


def identity(ctx, talk):
    where = GROUPS["moving"]
    original = talk.say("moving", "200", "Owner", native=777)
    talk.connect("101")
    # The group's messages come in through another Bot from now on.
    talk.edit(("DELETE FROM recovered_groups WHERE native_group=?", (where,)),
              ("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('compact',?,?,1,1)",
               (where, talk.stages["101"])))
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
