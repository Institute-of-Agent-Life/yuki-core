"""What upstream's conversation variables change on a deployment with an open group: when Yuki answers, whom she
ignores, how she paces a reply, and when she wakes on her own."""
import json
import queue
import time
from contextlib import closing

from tests.harness.adopted_bot import MAIN, Deployment, ack, expect, plain_text
from tests.harness.compact import call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

KEY = "conversation-synthetic-key"
ALICE, BOB, OTHER_BOT = (f"00000000-0000-4000-8000-0000000007{n}" for n in (20, 21, 22))
# One slot of a wake lasts years, so no scene crosses into the next.
WAKE, LATER_WAKE = "1000000000", "950000000"


def scenes(ctx):
    d = Deployment(ctx, "conversation-settings", CONVERSATION_KEY=KEY, ONEBOT_ACCESS_TOKEN="", AI_PREFIX="!ai",
                   MAX_QQ_MESSAGE_CHARS="5")

    def op(*args):
        return d.svc.command("operator", *map(str, args), name=f"operator {args[0]} {args[1]} succeeds")

    def connect():
        peer = Peer(d.svc.address, "100", KEY)
        d.until(lambda: op("qq", "status", "100")["online"])
        return peer

    def say(peer, text, group=None, *, user=200, quote=None):
        packet = d.packet(text, group)
        packet["user_id"] = user
        if quote:
            packet["message"].insert(0, {"type": "reply", "data": {"id": str(quote)}})
        peer.send(packet)
        return packet

    def accepted(packet):
        return d.until(lambda: d.event(packet))[0][1]

    def turn(packet):
        rows = d.rows("SELECT x.state,x.cancelled FROM main_inputs i JOIN executions x ON x.id=i.execution "
                      "JOIN events e ON e.id=i.event WHERE e.source_key=?", str(packet["message_id"]))
        return rows[0] if rows else None

    def silent():
        try:
            model.receive(timeout=0.5)
        except queue.Empty:
            return True
        return False

    def paced(peer, answer, mid):
        """Send a reply of two parts and measure the time between them."""
        reply(answer, calls=[call("two" + str(mid), "send", {"text": "一二三四五六七八"})])
        ack(peer, expect(peer, "send_private_msg"), {"message_id": mid})
        since = time.monotonic()
        second = expect(peer, "send_private_msg")
        gap = time.monotonic() - since
        ack(peer, second, {"message_id": mid + 1})
        return gap

    def page(answer):
        """How many messages read_chat returns when the model names no limit."""
        reply(answer, calls=[call("page", "read_chat", {})])
        raw, answer = model.receive(timeout=12)
        found = [json.loads(m["content"]) for m in json.loads(raw)["messages"] if m.get("tool_call_id") == "page"]
        return found[0]["returned_count"], answer

    with Recorder() as model:
        with d.running():
            bot = op("account", "open", "qq", "qq", "100", 1, "--start", 1)["assignment"]
            for person, native in ((ALICE, "200"), (BOB, "202"), (OTHER_BOT, "201")):
                op("person", "create", person)
                user = op("account", "open", "qq", "qq", native, 1, "--person", person, "--start", 1)["assignment"]
                if person == ALICE:
                    private = op("entry", "private", user, bot)["entry"]
            op("person", "set-admin", ALICE, "true")
        with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url) + '\n[qq]\nnamespace="qq"\ndesignated_ingress="100"\n'
                         '[qq.groups]\n"700"="open"\n[[qq.bots]]\nself_id="100"\n'
                         f'stage={json.dumps(bot)}\ntoken_env="CONVERSATION_KEY"\n')

        with d.running(IGNORED_BOT_USERS="201", CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS="1.5",
                       DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS="0.8", DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS="0.8",
                       RECENT_HISTORY_TOOL_LIMIT="1"), closing(connect()) as peer:
            ignored = say(peer, "the other bot speaks", user=201)
            first = say(peer, "Alice thinks aloud", 700)
            d.until(lambda: turn(first))
            since = time.monotonic()
            second = say(peer, "Bob goes on", 700, user=202)
            raw, answer = model.receive(timeout=12)
            ctx.check("an open group is answered once it has been quiet",
                      "Bob goes on" in raw and time.monotonic() - since >= 1.4)
            ctx.equal("the newest message speaks for the group", (turn(first), turn(second)[1]), (("held", 1), 0))
            ctx.equal("nothing an ignored bot says is stored", d.event(ignored), [])
            reply(answer, calls=[call("group", "send", {"text": "好的"})])
            ack(peer, expect(peer, "send_group_msg"), {"message_id": 93001})
            reply(model.receive(timeout=12)[1])
            since = time.monotonic()
            say(peer, "!ai what about now", 700)
            raw, answer = model.receive(timeout=12)
            ctx.check("a message with AI_PREFIX does not wait for a quiet group",
                      "what about now" in raw and time.monotonic() - since < 1.4)
            reply(answer)
            say(peer, "tell me in two parts")
            answer = model.receive(timeout=12)[1]
            ctx.check("the parts of a reply keep the set pause", paced(peer, answer, 93010) >= 0.8)
            count, answer = page(model.receive(timeout=12)[1])
            ctx.equal("RECENT_HISTORY_TOOL_LIMIT is read_chat's page", count, 1)
            reply(answer)

        with d.running(AI_PREFIX="", CONVERSATION_AUTO_REPLY_ENABLED="false",
                       CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS=WAKE,
                       CONVERSATION_PROACTIVE_WAKEUP_ENABLED="false"), closing(connect()) as peer:
            op("main", "proactive-route", ALICE, private)
            ctx.equal("without automatic replies an open group is only observed",
                      [accepted(say(peer, text, 700)) for text in ("nobody was asked", "!ai is no prefix now")], [0, 0])
            heard = say(peer, "the other bot is heard", user=201)
            raw, answer = model.receive(timeout=12)
            ctx.check("a bot no variable names is answered like anyone",
                      "the other bot is heard" in raw and accepted(heard) == 1)
            reply(answer)
            quoted = say(peer, "about that", 700, quote=93001)
            raw, answer = model.receive(timeout=12)
            ctx.check("a reply to the Bot is still answered", "about that" in raw and accepted(quoted) == 1)
            reply(answer)
            say(peer, "two parts again")
            answer = model.receive(timeout=12)[1]
            ctx.check("without the variables the parts follow at once", paced(peer, answer, 93020) < 0.8)
            count, answer = page(model.receive(timeout=12)[1])
            ctx.check("read_chat's own page is longer", count > 1)
            reply(answer)
            ctx.equal("CONVERSATION_PROACTIVE_WAKEUP_ENABLED=false keeps her from waking",
                      d.rows("SELECT count(*) FROM self_wakeups"), [(0,)])

        with d.running(CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS=WAKE), closing(connect()) as peer:
            raw, answer = model.receive(timeout=12)
            ctx.check("she wakes on her own in the allowed private chat", "定时自主唤醒" in raw)
            asked = say(peer, "a word during the wake")
            d.until(lambda: turn(asked))
            ctx.equal("by default a message does not end her own turn",
                      d.rows("SELECT cancelled FROM executions WHERE origin LIKE 'wakeup:%'"), [(0,)])
            reply(answer, calls=[call("wake", "send", {"text": "醒了"})])
            frame = expect(peer, "send_private_msg")
            ack(peer, frame, {"message_id": 93030})
            ctx.equal("what she says on waking goes to the owner of the route",
                      (str(frame["params"]["user_id"]), plain_text(frame["params"]["message"])), ("200", "醒了"))
            reply(model.receive(timeout=12)[1])
            raw, answer = model.receive(timeout=12)
            ctx.check("the message is answered after the wake", "a word during the wake" in raw)
            reply(answer)
            d.until(lambda: turn(asked) == ("completed", 0))
        with d.running(CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS=WAKE):
            ctx.check("a restart does not wake her twice in one slot", silent())
        with d.running(CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS=LATER_WAKE,
                       CONVERSATION_INTERRUPT_AUTONOMOUS_ON_NEW_MESSAGE="true"), closing(connect()) as peer:
            raw, answer = model.receive(timeout=12)
            ctx.check("another interval is another slot", "定时自主唤醒" in raw)
            say(peer, "a word that ends the wake")
            raw, asked = model.receive(timeout=12)
            ctx.check("the message is answered while the wake's own answer is outstanding",
                      "a word that ends the wake" in raw)
            reply(asked)
            reply(answer)
            ctx.equal("a new message ends her own turn", d.rows(
                "SELECT x.cancelled FROM self_wakeups s JOIN executions x ON x.origin=s.origin ORDER BY s.rowid"),
                      [(0,), (1,)])
            ctx.equal("a wake that said its piece completed its Work, and the one a message ended has its Work cancelled", d.rows(
                "SELECT w.status FROM self_wakeups s JOIN executions x ON x.origin=s.origin JOIN work_nodes w ON w.id=x.work_id"
                " ORDER BY s.rowid"), [("completed",), ("cancelled",)])
    return {"wakes": d.rows("SELECT person,slot FROM self_wakeups ORDER BY rowid")}
