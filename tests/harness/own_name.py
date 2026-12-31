"""Somebody who is called what the sending Bot is called (upstream test_self_mention_e2e.py): a name in a send never
selects the Bot itself, and does select the other one."""
from tests.harness.social_delivery import GROUPS, at, named, states, targets, text

NODES = "tests/integration/test_self_mention_e2e.py::"


def scenes(ctx, talk):
    bot = "100"

    def called(where):
        """The Bot is Ice here: a member mentions it by that name."""
        talk.say(where, "200", "Owner", text("hello "), at(bot, "Ice"), at=1)

    called("namesake")
    talk.say("namesake", "10077", "Ice", at=3)
    execution, _ = talk.turn("namesake")
    other = talk.account("10077")
    # The Bot speaks last, so recency alone would choose it.
    talk.send(execution, "warm-namesake", {"text": "先说一句"})
    frames, receipt = talk.send(execution, "natural-namesake", {"text": "@Ice 你好"})
    natural = "a name the Bot shares with a member mentions the member"
    ctx.equal(natural, (states(receipt), targets(frames), named(talk.result(execution, "natural-namesake"))),
              (["confirmed"], ["10077"], [other]))
    frames, _ = talk.send(execution, "explicit-namesake", {"text": "@{account:%s} 指定" % other})
    explicit = "an account that is named outright is mentioned, whatever the Bot is called"
    ctx.equal(explicit, targets(frames), ["10077"])
    ctx.witness(NODES + "test_s1_s3_same_name_never_selects_the_sending_account", natural, explicit)

    called("alone")
    execution, _ = talk.turn("alone")
    talk.send(execution, "warm-alone", {"text": "先说一句"})
    frames, receipt = talk.send(execution, "self-alone", {"text": "@Ice 自言自语"})
    name = "a name only the Bot has stays text"
    ctx.equal(name, (states(receipt), frames, named(talk.result(execution, "self-alone"))),
              (["confirmed"], [("send_group_msg", {"group_id": int(GROUPS["alone"]), "message": [text("@Ice 自言自语")]})],
               []))
    ctx.witness(NODES + "test_s2_only_the_sender_has_the_name_keeps_plain_text", name)

    def private(*parts):
        talk.mid += 1
        native = talk.mid
        talk.peers[bot].send({
            "post_type": "message", "message_type": "private", "sub_type": "friend", "self_id": int(bot), "user_id": 200,
            "message_id": native, "time": talk.epoch, "sender": {"nickname": "Ice"}, "message": list(parts)})
        return talk.o.until(lambda: talk.event(native))[0][0]

    peer = talk.account("200")
    for last in ("peer", "yuki"):
        event = private(text("hello "), at(bot, "Ice"))
        execution = talk.o.op("ingress", "claim", event, name="claim the message")["execution"]
        talk.send(execution, "history-" + last, {"text": "先前的私聊回复"})
        if last == "peer":
            private(text("hello"))
        frames, receipt = talk.send(execution, "private-" + last, {"text": "@ Ice 私聊里的称呼"})
        name = "in a private chat the shared name is the other one's, who spoke last: " + last
        ctx.equal(name, (states(receipt), [(action, params["user_id"], params["message"][0]) for action, params in frames],
                         named(talk.result(execution, "private-" + last))),
                  (["confirmed"], [("send_private_msg", 200, at("200"))], [peer]))
        ctx.witness(NODES + "test_s4_private_same_name_targets_the_peer[%s]" % last, name)
