"""Groups of a deployment with semantic participation off, as upstream starts: who is answered is decided by the group,
the automatic replies and the call alone, and an answer without words is one request and no message."""
import json
import queue
from contextlib import closing

from tests.harness.adopted_bot import MAIN, Deployment, ack, expect, plain_text
from tests.harness.compact import call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

KEY = "without-participation-synthetic-key"
OPEN, ADDRESSED = 700, 701
OFF = "tests/integration/test_participation_off_e2e.py::test_"
SILENCE = "tests/unit/test_participation_ordinary_feedback.py::test_ordinary_silence_is_one_main_request_without_send_or_work"
FLAGS = "tests/unit/test_participation_flags.py::test_four_flags_new_ordinary_admission_and_explicit_call"


def scenes(ctx):
    d = Deployment(ctx, "without-participation", WITHOUT_KEY=KEY, ONEBOT_ACCESS_TOKEN="", AI_PREFIX="!ai",
                   CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED="false")
    answered = []

    def op(*args):
        return d.svc.command("operator", *map(str, args), name=f"operator {args[0]} {args[1]} succeeds")

    def connect():
        peer = Peer(d.svc.address, "100", KEY)
        d.until(lambda: op("qq", "status", "100")["online"])
        return peer

    def say(peer, words, group, at=None):
        """A message, and whether it was accepted for an answer."""
        packet = d.packet(words, group, at=at)
        peer.send(packet)
        return d.until(lambda: d.event(packet))[0][1]

    def silent():
        try:
            model.receive(timeout=0.5)
        except queue.Empty:
            return True
        return False

    def turns():
        return d.rows("SELECT count(*) FROM main_turns")[0][0]

    def effects():
        return d.rows("SELECT (SELECT count(*) FROM social_outbound),(SELECT count(*) FROM work_nodes)")[0]

    def settled():
        d.until(lambda: not d.rows("SELECT 1 FROM executions WHERE state='running'"))

    def answer(peer, words):
        """The model is asked for this message and answers it."""
        raw, waiting = model.receive(timeout=12)
        reply(waiting, calls=[call(f"answer-{d.mid}", "send", {"text": "在"})])
        frame = expect(peer, "send_group_msg")
        answered.append(plain_text(frame["params"]["message"]))
        ack(peer, frame, {"message_id": 95000 + len(answered)})
        reply(model.receive(timeout=12)[1])
        settled()
        return words in raw

    with Recorder() as model:
        with d.running():
            bot = op("account", "open", "qq", "qq", "100", 1, "--start", 1)["assignment"]
        with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url) + '\n[qq]\nnamespace="qq"\ndesignated_ingress="100"\n'
                         f'[qq.groups]\n"{OPEN}"="open"\n"{ADDRESSED}"="mention"\n[[qq.bots]]\nself_id="100"\n'
                         f'stage={json.dumps(bot)}\ntoken_env="WITHOUT_KEY"\n')

        with d.running(), closing(connect()) as peer:
            began = turns()
            heard = [say(peer, words, ADDRESSED) for words in ("请帮我看图片，你觉得不对吗？我很难过", "What do you think?")]
            name = "a group that waits to be addressed is only recorded, whatever its words are like"
            ctx.equal(name, (heard, silent(), turns() - began), ([0, 0], True, 0))
            ctx.witness(OFF + "semantic_off_has_no_proposer_even_with_auto_reply", name)

            for number, (words, case) in enumerate((
                    ("", "-None"), ("NO_REPLY", "NO_REPLY-None"),
                    ("<yuki-state>{broken}</yuki-state>", "<yuki-state>{broken}</yuki-state>-None"))):
                before = effects()
                accepted = say(peer, f"开放群普通消息 {number}", OPEN)
                raw, waiting = model.receive(timeout=12)
                if number == 0:
                    name = "an open group's ordinary message is one request without semantic participation"
                    ctx.equal(name, (accepted, "开放群普通消息 0" in raw, silent()), (1, True, True))
                    ctx.witness("tests/unit/test_open_group_semantic_qualification.py::"
                                "test_semantic_disabled_keeps_open_group_behavior", name)
                reply(waiting, words)
                settled()
                name = "an answer without words is one request, no message and no task: " + case
                ctx.equal(name, (silent(), effects()), (True, before))
                ctx.witness(SILENCE + f"[{case}]", name)

        for auto in (True, False):
            for proactive in (True, False):
                with d.running(CONVERSATION_AUTO_REPLY_ENABLED=str(auto).lower(),
                               CONVERSATION_PROACTIVE_WAKEUP_ENABLED=str(proactive).lower()), \
                        closing(connect()) as peer:
                    which, began = f"{auto}-{proactive}", turns()
                    chatter = say(peer, "implicit ordinary " + which, OPEN)
                    asked = answer(peer, "implicit ordinary " + which) if auto else not silent()
                    implicit = "automatic replies alone decide about an open group's ordinary message: " + which
                    ctx.equal(implicit, (chatter, asked, turns() - began), (int(auto), auto, int(auto)))
                    explicit = "a message that names the Bot is answered in any case: " + which
                    ctx.equal(explicit, (say(peer, " explicit call " + which, OPEN, at="100"),
                                         answer(peer, "explicit call " + which)), (1, True))
                    ctx.witness(FLAGS + f"[{which}]", implicit, explicit)
                    if which == "False-True":
                        said = len(answered)
                        called = "without automatic replies a call by the prefix is still answered, once"
                        ctx.equal(called, (say(peer, "!ai explicit prefix", OPEN), answer(peer, "explicit prefix"),
                                           len(answered) - said, silent()), (1, True, 1, True))
                        ctx.witness(OFF + "auto_reply_off_skips_implicit_classification_and_keeps_explicit_calls"
                                    "[semantic_off]", implicit, called)
    return {"answered": len(answered)}
