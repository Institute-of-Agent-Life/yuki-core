"""A main model that goes missing is told to the owner at once, on the real owner. The assertions follow upstream's
tests/integration/test_yuki_fallback_notice_e2e.py.

The periodic check is five minutes away, so any check but the first is one that a fallback's answer asked for."""
import json
import time
from urllib.request import urlopen

from tests.harness.authority_nodes import Bot
from tests.harness.compact import call
from tests.harness.model_fallback import chat
from tests.harness.model_switch import Scene, refusal
from tests.peers.onebot.peer import Peer

NOTICE = "tests/integration/test_yuki_fallback_notice_e2e.py::"
FACT = "model_fallback:chat_agent"
SECRET = "offline-fallback-notice"
MEMBER = "00000000-0000-4000-8000-000000000201"


def run(ctx):
    with Scene(ctx, "fallback-notice", names=("main", "second")) as s:
        with (s.studio.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[[qq.bots]]\nself_id="100"\n'
                         f'stage="{s.o.bot["assignment"]}"\ntoken_env="YUKI_FALLBACK_NOTICE_QQ"\n')
        with s.running(YUKI_FALLBACK_NOTICE_QQ=SECRET, WATCHDOG_CHECK_INTERVAL_SECONDS="300",
                       WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS="0"):
            bot = Bot(Peer(s.o.svc.address, "100", SECRET))
            bot.start()
            try:
                told(ctx, s, bot)
            finally:
                bot.stop()


def told(ctx, s, bot):
    o = s.o

    def fact():
        return o.op("profiles", "fallbacks")[FACT]

    def looked():
        """When the watchdog last looked."""
        with urlopen("http://" + o.svc.address + "/healthz", timeout=5) as answer:
            return json.load(answer)["watchdog"]["last_check_at"]

    s.owner()
    event = o.human("切换前的聊天")
    o.finished(event)
    o.op("main", "proactive-route", o.actor, o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0])
    s.admin("model use second")
    before = fact()
    first = o.until(looked)

    s.calm()
    s.models["second-model"] = lambda _: refusal(404, "Model not found")
    s.say("你好")
    alone = "a 404 that carries no code ends the turn at the new main model, and its fallback is not asked"
    ctx.equal(alone, (s.state, [body["model"] for body in s.chats]), ("held", ["second-model"]))
    time.sleep(1)
    unasked = "it asks for no check, and nobody is known to answer for the new main model"
    ctx.equal(unasked, (looked() == first, fact()["healthy"]), (True, None))
    ctx.witness(NOTICE + "test_404_message_alone_does_not_trigger_a_fallback_notice", alone, unasked)

    s.calm()
    s.say("切换后")
    kept = "what the old main model answered before the switch says nothing of the new one, whose own answer does"
    ctx.equal(kept, (before["healthy"], s.state, fact()["healthy"]), (None, "completed", True))
    ctx.witness(NOTICE + "test_prior_main_success_is_not_a_fallback_alert", kept)

    o.op("person", "create", MEMBER)
    member = o.op("account", "open", "qq", "compact", "201", 1, "--person", MEMBER, "--start", 1)
    delivered, reports = "原来的模型已经接手了", []

    def fallback(body):
        if f"component:{FACT}:main" in json.dumps(body["messages"]) and not reports:
            reports.append(body)
            return chat(calls=[call("fallback-notice", "send", {"text": delivered})])
        return chat("好了")

    def asks(text):
        o.user, own = member, o.user
        try:
            s.say(text)
        finally:
            o.user = own
        return s.state

    s.calm()
    s.models.update({"second-model": lambda _: (404, {"error": {"code": "model_not_found"}}), "main-model": fallback})
    quiet = looked()
    answered = asks("现在请回答")
    o.until(lambda: o.rows("SELECT 1 FROM proactive_turns WHERE state='finished'"))
    woken = "a member's message that the fallback answers makes the watchdog look, long before its next check"
    ctx.equal(woken, (quiet == first, answered, looked() != first, fact()["state"]), (True, "completed", True, "main"))

    def recipients():
        return [str(json.loads(sent)["user_id"]) for sent in bot.sent if delivered in sent]

    owner = "the owner alone is told, once, that the old model answers in the new one's place"
    ctx.equal(owner, recipients(), ["200"])
    time.sleep(1.2)
    settled = looked()
    asks("再回答一次")
    o.until(lambda: looked() != settled)
    time.sleep(1)
    ctx.equal("the next check, while it lasts, tells nobody again",
              (recipients(), o.rows("SELECT person,state FROM proactive_turns")), (["200"], [(o.actor, "finished")]))
    ctx.witness(NOTICE + "test_missing_head_wakes_owner_notice", woken, owner,
                "the next check, while it lasts, tells nobody again")
    ctx.write("fallback-notice.json", {"checks": [first, settled, looked()], "recipients": recipients()})
