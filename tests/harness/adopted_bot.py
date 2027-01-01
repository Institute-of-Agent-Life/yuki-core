"""A deployment that never named its QQ Bot: the first SnowLuma connection that holds the token and proves its
number is adopted, and nothing else is. Upstream's group variables and reply split apply to that Bot."""
import http.client
import json
import os
import queue
import sqlite3
import time
from contextlib import closing
from urllib.request import Request, urlopen

from tests.harness.compact import call, reply
from tests.harness.service import Service
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

KEY = "adopted-bot-synthetic-key"
CLOSED = "00000000-0000-4000-8000-000000000723"
PATH = "/onebot/v11/snowluma/ws"
MAIN = """
[main]
endpoint=%s
model="fixture"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2
"""


class Deployment:
    def __init__(self, ctx, name, **settings):
        self.ctx, self.svc = ctx, Service(ctx, ctx.working / name)
        self.svc.command("init", "--memory-mode", "lexical-only")
        self.mid = 50000
        self.environment = {**os.environ, "ONEBOT_ACCESS_TOKEN": KEY,
                            "ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS": "0", **settings}

    def running(self, **changes):
        return self.svc.running(environment={**self.environment, **changes})

    def rows(self, sql, *args):
        with closing(sqlite3.connect((self.svc.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, args).fetchall()

    def bots(self):
        return self.rows("SELECT a.platform,a.namespace,a.native,s.status FROM assignments s "
                         "JOIN accounts a ON a.id=s.account_id WHERE s.kind='self' ORDER BY a.native")

    def until(self, check, limit=12):
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            found = self.ctx.poll(check)
            if found:
                return found
            time.sleep(0.02)
        raise AssertionError("the deployment did not get there in time")

    def state(self, key=KEY):
        with closing(http.client.HTTPConnection(self.svc.address, timeout=5)) as client:
            client.request("GET", "/onebot/v11/snowluma/lifecycle-state", headers={"Authorization": "Bearer " + key})
            response = client.getresponse()
            return response.status, json.loads(response.read())

    def connect(self, bot="100", key=KEY):
        return Peer(self.svc.address, bot, key, path=PATH)

    def refused(self, name, reason, *, bot="100", key=KEY, signed_in=None, path=PATH, early=None):
        """A connection that is closed for this reason, after it says which account it is signed in to. Nothing
        else is ever asked of it, and what it sends before its answer is `early`."""
        with closing(Peer(self.svc.address, bot, key, path=path)) as peer:
            if early is not None:
                peer.send(early)
            if signed_in is not None:
                ask = peer.receive()
                self.ctx.equal(name + ": it is first asked who it is", ask["action"], "get_login_info")
                ack(peer, ask, {"user_id": int(signed_in), "nickname": "Bot"})
            frame = peer.receive()
            while frame is not None:
                if frame.get("action") != "get_login_info":
                    raise AssertionError(f"a refused connection was asked for {frame.get('action')}")
                frame = peer.receive()
            self.ctx.equal(name, peer.closure, (1008, reason))

    def packet(self, text, group=None, at=None):
        self.mid += 1
        message = [{"type": "text", "data": {"text": text}}]
        if at:
            message.insert(0, {"type": "at", "data": {"qq": at}})
        frame = {"post_type": "message", "self_id": 100, "message_type": "group" if group else "private",
                 "user_id": 200, "message_id": self.mid, "time": int(time.time()),
                 "sender": {"nickname": "Alice"}, "message": message}
        if group:
            frame["group_id"] = group
        return frame

    def event(self, packet):
        """Whether a sent message is stored, and whether it was accepted for an answer."""
        return self.rows("SELECT e.id,EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=e.id) FROM events e "
                         "WHERE e.source_key=?", str(packet["message_id"]))


def ack(peer, frame, data):
    peer.send({"echo": frame.get("echo"), "status": "ok", "retcode": 0, "data": data})


def plain_text(message):
    if isinstance(message, str):
        return message
    return "".join(part["data"].get("text", "") for part in message if part["type"] == "text")


def expect(peer, action):
    while True:
        frame = peer.receive()
        if frame is None:
            raise AssertionError("connection closed before " + action)
        if frame.get("action") == action:
            return frame
        ack(peer, frame, {})


def prove(peer, native):
    ack(peer, expect(peer, "get_login_info"), {"user_id": int(native), "nickname": "Bot"})


def scenes(ctx):
    soul = ctx.working / "adopted-character" / "SOUL.md"
    soul.parent.mkdir()
    soul.write_text("The persona SOUL_FILE names.", encoding="utf-8")
    d = Deployment(ctx, "adopted-bot", ENABLED_GROUPS="700", MAX_QQ_MESSAGE_CHARS="5", SOUL_FILE=str(soul))
    with Recorder() as model:
        with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url))
        with d.running():
            code, state = d.state()
            ctx.equal("a deployment waiting for its Bot reports the gateway offline",
                      (code, state["connected"], state["online"]), (200, False, False))
            ctx.equal("a wrong token learns nothing of the waiting deployment", d.state("wrong")[0], 401)
            d.refused("no token adopts no Bot", "Missing Authorization Header", key=None)
            d.refused("a wrong token adopts no Bot", "Authorization Header is invalid", key="wrong")
            d.refused("a Bot's number must be a number", "invalid self id", bot="0100")
            d.refused("a connection signed in to another account is not adopted", "identity_mismatch", signed_in="101")
            d.refused("a connection that does not say who it is is not adopted", "identity_unverified")
            ctx.equal("no refused connection leaves a Bot or an account", (d.bots(), d.rows("SELECT * FROM accounts")),
                      ([], []))
            with closing(d.connect()) as peer, closing(d.connect()) as queued:
                prove(peer, "100")
                d.until(lambda: d.state()[1]["online"])
                prove(queued, "101")
                while queued.receive() is not None:
                    pass
                ctx.equal("a connection that waited while the Bot was adopted proves its own account",
                          queued.closure, (1008, "identity_mismatch"))
                ctx.equal("the first proven connection is the deployment's Bot", d.bots(), [("qq", "qq", "100", "active")])
                d.refused("a second Bot with the token is not adopted", "unavailable", bot="101")
                ctx.equal("the deployment still has its one Bot", [row[2] for row in d.bots()], ["100"])

                hello = d.packet("a first private message")
                peer.send(hello)
                raw, answer = model.receive(timeout=12)
                wire = json.dumps(json.loads(raw)["messages"], ensure_ascii=False)
                ctx.check("a stranger's first private message reaches the model with the named persona",
                          "a first private message" in wire and "The persona SOUL_FILE names." in wire)
                ctx.equal("the stranger became a person under the name they use",
                          d.rows("SELECT p.name,p.admin FROM persons p JOIN assignments s ON s.original_person=p.id "
                                 "JOIN accounts a ON a.id=s.account_id WHERE a.native='200'"), [("Alice", 0)])
                again = d.packet("the same account in another spelling", 700)
                again["user_id"] = "00200"
                peer.send(again)
                d.until(lambda: d.event(again))
                ctx.equal("an account number has one spelling, however the gateway writes it",
                          d.rows("SELECT a.native,count(DISTINCT e.raw_actor) FROM events e JOIN accounts a "
                                 "ON a.id=e.account_id WHERE a.native LIKE '%200' GROUP BY a.native"), [("200", 1)])
                d.svc.command("operator", "person", "create", CLOSED, name="an operator names a person")
                named = d.svc.command("operator", "account", "open", "qq", "qq", "0300", "1", "--person", CLOSED,
                                      "--start", "1", name="an operator opens an account")["assignment"]
                d.svc.command("operator", "account", "enabled", named, "false", "2",
                              name="an operator closes an account")
                closed = d.packet("the closed account speaks")
                closed["user_id"] = 300
                peer.send(closed)
                after = d.packet("after the closed account", 700)
                peer.send(after)
                d.until(lambda: d.event(after))
                ctx.equal("an account closed under another spelling stays closed",
                          (d.rows("SELECT a.native,s.status FROM accounts a JOIN assignments s ON s.account_id=a.id "
                                  "WHERE a.native LIKE '%300'"), any(row[1] for row in d.event(closed))),
                          ([("300", "disabled")], False))
                text = "一二三四五六七八九十"
                reply(answer, calls=[call("out", "send", {"text": text})])
                parts = []
                while len("".join(parts)) < len(text):
                    frame = expect(peer, "send_private_msg")
                    ack(peer, frame, {"message_id": 91000 + len(parts)})
                    parts.append(plain_text(frame["params"]["message"]))
                ctx.equal("MAX_QQ_MESSAGE_CHARS splits the reply", ("".join(parts), max(map(len, parts))), (text, 5))
                reply(model.receive(timeout=12)[1])

                elsewhere, plain = d.packet("not enabled", 701, at="100"), d.packet("nobody was asked", 700)
                peer.send(elsewhere)
                peer.send(plain)
                stored = d.until(lambda: d.event(plain))
                ctx.equal("a group ENABLED_GROUPS does not name is not stored", d.event(elsewhere), [])
                ctx.equal("a message that asks nobody is observed and not answered", stored[0][1], 0)
                asked = d.packet("the Bot was asked", 700, at="100")
                peer.send(asked)
                raw, answer = model.receive(timeout=12)
                ctx.check("an enabled group answers when the Bot is mentioned", "the Bot was asked" in raw)
                reply(answer)
                ctx.equal("the answered message is accepted", d.event(asked)[0][1], 1)
        with d.running(OBSERVE_ENABLED_GROUPS="false"):
            for name, path in (("SnowLuma's", PATH), ("the older", "/onebot/100")):
                stray = d.packet("said to another account", 700, at="100")
                d.refused(f"after a restart {name} endpoint refuses another account", "identity_mismatch",
                          signed_in="101", path=path, early=stray)
                ctx.equal(f"nothing another account sent to {name} endpoint is stored", d.event(stray), [])
            d.refused("after a restart a connection that does not say who it is is refused", "identity_unverified")
            with closing(d.connect()) as peer:
                early = d.packet("said while the Bot is asked who it is", 700, at="100")
                peer.send(early)
                prove(peer, "100")
                reply(model.receive(timeout=12)[1])
                ctx.equal("what a proven Bot heard before its answer is kept", d.event(early)[0][1], 1)
        with d.running(OBSERVE_ENABLED_GROUPS="false"), closing(d.connect()) as peer:
            prove(peer, "100")
            d.until(lambda: d.state()[1]["online"])
            ctx.equal("a restart uses the adopted Bot", d.bots(), [("qq", "qq", "100", "active")])
            plain, asked = d.packet("not kept", 700), d.packet("asked again", 700, at="100")
            peer.send(plain)
            peer.send(asked)
            reply(model.receive(timeout=12)[1])
            ctx.equal("without observation only what asks the Bot is stored", (d.event(plain), d.event(asked)[0][1]),
                      ([], 1))

    # Nobody is known here yet and the catch-up is off, so nothing but this handshake says who wrote.
    crowded = Deployment(ctx, "early-messages", ENABLED_GROUPS="700")
    with crowded.running():
        early = [crowded.packet("said before the Bot said who it is") for _ in range(1024)]
        early.append(crowded.packet("one more than is kept", 700, at="100"))
        for packet in early:
            packet["time"] -= 60
        with closing(crowded.connect()) as peer:
            for packet in early:
                peer.send(packet)
            while peer.receive() is not None:
                pass
            ctx.equal("a handshake with more messages than are kept ends with its reason", peer.closure,
                      (1008, "identity_backlog"))
        ctx.equal("nothing an unproven connection said is stored", crowded.rows("SELECT * FROM events"), [])
        with closing(crowded.connect()) as peer:
            prove(peer, "100")
            # The person nobody knows speaks before what they said earlier is fetched.
            live = crowded.packet("said when the Bot was back")
            peer.send(live)
            asked, pages = {}, 0
            peer.socket.settimeout(90)
            for action, target, said in (("get_friend_msg_history", "user_id", early[:-1] + [live]),
                                         ("get_group_msg_history", "group_id", early[-1:])):
                left = {packet["message_id"] for packet in said} - {live["message_id"]}
                while left:
                    frame = expect(peer, action)
                    params = frame["params"]
                    asked.setdefault(action, (params[target], params["count"]))
                    upto = int(params.get("message_seq", live["message_id"]))
                    page = [packet for packet in said if packet["message_id"] <= upto][-params["count"]:]
                    left -= {packet["message_id"] for packet in page}
                    pages += 1
                    ack(peer, frame, {"messages": page})
            ctx.equal("the next proven connection asks where something was missed", asked,
                      {"get_friend_msg_history": (200, 200), "get_group_msg_history": (700, 21)})
            crowded.until(lambda: crowded.event(early[-1]))
            ctx.equal("what was missed is accepted as if it had just come",
                      [crowded.event(packet)[0][1] for packet in early[-2:]], [1, 1])
            ctx.equal("every missed message is fetched, page by page, accepted once and in its order",
                      (crowded.rows("SELECT e.source_key FROM events e JOIN accepted_sources s ON s.event_id=e.id "
                                    "WHERE e.source_key<>? ORDER BY e.id", str(live["message_id"])),
                       len(crowded.event(live)), pages > 5),
                      ([(str(packet["message_id"]),) for packet in early], 1, True))
        crowded.until(lambda: not crowded.state()[1]["connected"])
        with closing(crowded.connect()) as peer:
            prove(peer, "100")
            peer.socket.settimeout(3)

            def history():
                while (frame := peer.receive()) is not None:
                    if "history" in frame.get("action", ""):
                        raise AssertionError(frame["action"])
                    ack(peer, frame, {})
            ctx.rejects("what was fetched is not asked for again", TimeoutError, history)

    pair = Deployment(ctx, "two-unnamed-bots")
    with pair.running(ONEBOT_ACCESS_TOKEN=""):
        for native in ("100", "101"):
            pair.svc.command("operator", "account", "open", "qq", "qq", native, "1", "--start", "1")
    with pair.running():
        ctx.equal("two Bots without a designated ingress start no gateway", pair.state()[0], 503)
        ctx.rejects("neither of two Bots is chosen by who connects first", ValueError, pair.connect)
    example = Deployment(ctx, "example-token", ONEBOT_ACCESS_TOKEN="replace-with-a-long-random-token")
    with example.running():
        ctx.rejects("the token of the example file adopts no Bot", ValueError,
                    lambda: example.connect(key="replace-with-a-long-random-token"))
    healths(ctx)
    return {"bot": d.bots(), "refused": ["wrong token", "mismatch", "unverified", "second Bot", "two Bots", "example"]}


def healths(ctx):
    """How QQ is, for anybody and for an administrator, through the life of one Bot's connection. The states are those of
    upstream's test_onebot_health_lifecycle_state_and_stale_reaper_e2e, but for the 75 silent seconds."""
    token, principal = "gateway-health-synthetic-admin-token", "00000000-0000-4000-8000-000000000724"
    d = Deployment(ctx, "gateway-health", ADMIN_HEALTH=token, COMPOSE_PROFILES="calendar, snowluma",
                   SNOWLUMA_VNC_HOST="snowluma")
    config = d.svc.data / "yuki.toml"
    config.write_text('operator_registry_file="operators.toml"\n' + config.read_text(encoding="utf-8"), encoding="utf-8")
    (d.svc.data / "operators.toml").write_text(
        f'[[operators]]\nprincipal_id="{principal}"\ntoken_env="ADMIN_HEALTH"\n'
        'capabilities=["control.config.file.content.read","control.health.read"]\n', encoding="utf-8")

    def read(path, key=None):
        headers = {"Authorization": "Bearer " + key} if key else {}
        with urlopen(Request("http://" + d.svc.address + path, headers=headers), timeout=5) as response:
            return json.load(response)

    def seen():
        """What anybody reads, then what an administrator reads on both of their pages."""
        public, qq = read("/healthz"), read("/admin/v1/platforms", token)["data"]["platforms"]["qq"]["health"]
        row, = [row for row in read("/admin/v1/health", token)["data"] if row["name"] == "qq"]
        return ((public["status"], public["onebot_connected"], public["gateways"]["qq"]),
                (qq["enabled"], qq["running"], qq["healthy"], qq["connected"], qq["last_error_category"]),
                (row["enabled"], row["running"], row["healthy"], row["last_error_category"]))

    def expected(status, running, healthy, error=None):
        return ((status, running and healthy is True, {"enabled": True, "running": running, "healthy": healthy}),
                (True, running, healthy, running, error), (True, running, healthy, error))

    def told(peer, kind, online, good):
        peer.send({"post_type": "notice", "notice_type": "bot_status", "sub_type": "online" if online else "offline",
                   "self_id": 100, "user_id": 100, "time": int(time.time())} if kind == "notice" else
                  {"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 100, "interval": 30000,
                   "status": {"online": online, "good": good}})

    def becomes(name, *state):
        deadline = time.monotonic() + 5
        while seen() != expected(*state) and time.monotonic() < deadline:
            time.sleep(0.02)
        ctx.equal(name, seen(), expected(*state))

    with d.running():
        ctx.equal("a deployment with its own SnowLuma is well before anybody signs in", seen(), expected("ok", False, None))
        ctx.equal("a platform nobody serves has no gateway in the public answer",
                  read("/healthz")["telegram_gateway"], {"enabled": False, "running": False, "healthy": None})
        with closing(d.connect()) as peer:
            prove(peer, "100")
            d.until(lambda: d.state()[1]["online"])
            told(peer, "heartbeat", True, True)
            becomes("a Bot that is signed in and connected is well", "ok", True, True)
            shown = read("/admin/v1/platforms", token)["data"]["platforms"]["qq"]["health"]
            ctx.equal("an administrator reads which account is connected, and since when QQ was last well",
                      ([row["external_account_id"] for row in shown["accounts"]], bool(shown["last_success_at"])),
                      (["100"], True))
            told(peer, "heartbeat", True, False)
            becomes("a Bot that hears nothing is not well", "degraded", True, False, "snowluma_receive_stalled")
            told(peer, "heartbeat", True, True)
            becomes("it is well again once it hears", "ok", True, True)
            told(peer, "notice", False, None)
            becomes("a Bot that is signed out is offline", "degraded", True, False, "qq_offline")
            told(peer, "notice", True, None)
            becomes("a Bot that signs in again is well", "ok", True, True)
        becomes("a Bot whose connection is gone is disconnected", "degraded", False, False, "disconnected")
        d.svc.command("operator", "person", "create", CLOSED, name="an operator names a person of another platform")
        d.svc.command("operator", "account", "open", "persononly", "x", "7", "1", "--person", CLOSED, "--start", "1")
        d.svc.command("operator", "account", "open", "nogateway", "x", "8", "1", "--start", "1")
    with d.running(COMPOSE_PROFILES="", SNOWLUMA_VNC_HOST=""):
        public = read("/healthz")
        ctx.equal("a Bot of somebody else's gateway is enabled and not connected, which is no fault yet",
                  (public["status"], public["onebot_connected"], public["gateways"]),
                  ("ok", False, {name: {"enabled": True, "running": False, "healthy": False}
                                 for name in ("nogateway", "qq")}))


def called(ctx):
    """Upstream's rule for a group that asks to be mentioned: a reply to the Bot and a call by its name count too.
    The inputs are those of its test_name_call_e2e.py, in the configuration that names: no automatic replies."""
    d = Deployment(ctx, "called-by-name", ENABLED_GROUPS="700,701", CONVERSATION_AUTO_REPLY_ENABLED="false")
    sent = []

    def answered(peer, packet):
        """The model answers this message, and one reply is delivered. Returns the reply's message id."""
        peer.send(packet)
        raw, answer = model.receive(timeout=12)
        ctx.check("the model is asked about: " + plain_text(packet["message"]), plain_text(packet["message"]) in raw)
        reply(answer, calls=[call("answer" + str(d.mid), "send", {"text": "在"})])
        frame = expect(peer, "send_group_msg")
        sent.append(94000 + len(sent))
        ack(peer, frame, {"message_id": sent[-1]})
        reply(model.receive(timeout=12)[1])
        return sent[-1]

    def silent():
        try:
            model.receive(timeout=0.5)
        except queue.Empty:
            return True
        return False

    def quoting(text, target, group=700):
        packet = d.packet(text, group)
        packet["message"].insert(0, {"type": "reply", "data": {"id": str(target)}})
        return packet

    with Recorder() as model:
        file = d.svc.data / "yuki.toml"
        with file.open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url))
        with d.running(), closing(d.connect()) as peer:
            prove(peer, "100")
            d.until(lambda: d.state()[1]["online"])
            first = d.packet("Yuki 今天在吗", 700)
            own = answered(peer, first)
            peer.send(first)
            for text in ("问问yuki吧", "YUKI，看这个"):
                answered(peer, d.packet(text, 700))
            ctx.check("a repeated delivery of a call is not answered again", len(sent) == 3 and silent())
            answered(peer, d.packet("在吗", 700, at="100"))
            answered(peer, quoting("那明天呢", own))

            member = d.packet("在吗", 700, at="777")
            member["message"][0]["data"]["name"] = "Yuki"
            robot = d.packet("Yuki 在吗", 700)
            robot["user_id"], robot["sender"] = 4242, {"nickname": "B", "is_bot": True}
            person = d.packet("Yuki 说得对吗，另一个人问", 700)
            person["user_id"], person["sender"] = 4243, {"nickname": "C", "is_bot": True}
            ignored = [d.packet("Yukiko 你好", 700), d.packet("ayuki 和 yukihira", 700), member, robot, person,
                       quoting("同意", person["message_id"])]
            # The Bot said something under this ID in group 700; here it is a person's.
            namesake = d.packet("另一个群里的话", 701)
            namesake["message_id"] = own
            ignored += [namesake, quoting("同意", own, 701)]
            for packet in ignored:
                peer.send(packet)
            d.until(lambda: d.event(ignored[-1]))
            ctx.equal("another word, another member's mention, a bot and a quoted name call nobody",
                      [d.event(packet)[0][1] for packet in ignored], [0] * len(ignored))
            ctx.equal("a reply in another group to a person's message with the ID of the Bot's calls nobody",
                      d.event(ignored[-1])[0][1], 0)
            ctx.check("the model is asked about none of them", silent())

            echo = {**d.packet("我在别的设备上说的", 700), "post_type": "message_sent", "user_id": 100}
            peer.send(echo)
            d.until(lambda: d.rows("SELECT 1 FROM event_locators WHERE native_id=?", str(echo["message_id"])))
            answered(peer, quoting("你刚才说的", echo["message_id"]))
            ctx.check("a reply to what the Bot said on another device is answered", True)
        named = file.read_text(encoding="utf-8")
        file.write_text(named.replace('name="Yuki"', 'name="Aria"'), encoding="utf-8")
        with d.running(BOT_ALIASES="小雪", OBSERVE_ENABLED_GROUPS="false"), closing(d.connect()) as peer:
            prove(peer, "100")
            d.until(lambda: d.state()[1]["online"])
            old = d.packet("Yuki 在吗", 700)
            peer.send(old)
            answered(peer, d.packet("Aria 在吗", 700))
            ctx.equal("a name the Bot no longer has calls nobody, and is not stored without observation",
                      d.event(old), [])
            answered(peer, d.packet("小雪在吗", 700))
            ctx.equal("each call was answered once", d.rows("SELECT count(*) FROM social_outbound"), [(len(sent),)])
    ctx.witness("tests/integration/test_name_call_e2e.py::test_role_name_is_an_explicit_group_call[semantic_off]",
                *(f"the model is asked about: {text}" for text in ("Yuki 今天在吗", "问问yuki吧", "YUKI，看这个",
                                                                   "Aria 在吗", "小雪在吗")),
                "a repeated delivery of a call is not answered again",
                "another word, another member's mention, a bot and a quoted name call nobody",
                "the model is asked about none of them",
                "a name the Bot no longer has calls nobody, and is not stored without observation",
                "each call was answered once")
    return {"answered": len(sent)}


def limits(ctx):
    """Upstream's small limits on a deployment that sets them: who is told what, and what the model never sees."""
    d = Deployment(ctx, "limited-deployment", ENABLED_GROUPS="700", MAX_INPUT_CHARACTERS="20",
                   PER_USER_REQUESTS_PER_MINUTE="3", GLOBAL_LLM_CONCURRENCY="1", AUTOMATION_ENABLED="false",
                   EXECUTION_TRACE_RETENTION_DAYS="14")
    # Requests on record as sent, and requests that are ready and were never sent.
    calls = ("SELECT (SELECT count(*) FROM model_attempts WHERE state='dispatched'),(SELECT count(*) FROM "
             "model_requests r WHERE NOT EXISTS(SELECT 1 FROM model_attempts WHERE logical=r.id))")
    late = "请求过于频繁，请稍后再试。"
    kept = "SELECT DISTINCT expires-created FROM control_trace_entries"

    def told(peer):
        frame = expect(peer, "send_private_msg")
        ack(peer, frame, {"message_id": 92000 + d.mid})
        return plain_text(frame["params"]["message"])

    def nothing_asked(name):
        try:
            model.receive(timeout=0.5)
        except queue.Empty:
            ctx.check(name, True)
        else:
            ctx.check(name, False)

    with Recorder() as model:
        with (d.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write(MAIN % json.dumps(model.url))
        with d.running(), closing(d.connect()) as peer:
            prove(peer, "100")
            d.until(lambda: d.state()[1]["online"])
            peer.send(d.packet("长" * 21))
            ctx.equal("a message over MAX_INPUT_CHARACTERS is answered by the Host", told(peer),
                      "消息过长，请控制在 20 个字符以内。")
            nothing_asked("the model never sees the overlong message")
            # As upstream counts, the overlong message was one of the sender's three.
            peer.send(d.packet("每天提醒我"))
            raw, private = model.receive(timeout=12)
            ctx.check("a message within the limit reaches the model", "每天提醒我" in raw)
            peer.send(d.packet("group question", 700, at="100"))
            nothing_asked("GLOBAL_LLM_CONCURRENCY holds a second call back")
            ctx.equal("a call that waits for its place is not recorded as sent", d.rows(calls), [(1, 1)])
            reply(private, calls=[call("plan", "manage_schedule", {
                "action": "create", "goal": "提醒", "name": "提醒", "trigger": {"type": "after", "seconds": 1}})])
            seen = []
            for _ in range(2):
                raw, answer = model.receive(timeout=12)
                seen.append(raw)
                reply(answer)
            ctx.check("the held call goes out once the first has its answer",
                      any("group question" in raw for raw in seen))
            results = [json.loads(m["content"]) for raw in seen for m in json.loads(raw)["messages"]
                       if m.get("tool_call_id") == "plan"]
            ctx.check("AUTOMATION_ENABLED=false refuses a new task", len(results) == 1 and results[0].get("ok") is not True
                      and "automation_disabled" in json.dumps(results))
            ctx.equal("a refused task is not stored", d.rows("SELECT count(*) FROM schedules"), [(0,)])
            peer.send(d.packet("third question"))
            ctx.equal("a third message within the minute is answered by the Host", told(peer), late)
            nothing_asked("the model never sees the message over the rate")
            d.until(lambda: d.rows("SELECT count(*) FROM limited_inputs WHERE reply_state='confirmed'") == [(2,)])
            ctx.equal("each refused message is answered once",
                      d.rows("SELECT count(*) FROM limited_inputs l JOIN executions x ON x.id=l.execution "
                             "WHERE x.state='completed'"), [(2,)])
            asked = [d.packet(text) for text in ("/ai memory list", "/ai memory show " + "9" * 30, "/ai memory list")]
            said = []
            for packet in asked:
                peer.send(packet)
                said.append(told(peer))
            ctx.check("commands have a minute of their own and no length", late not in said
                      and not any("消息过长" in text for text in said))
            for name, text in (("a memory command", "/ai memory list"), ("a compaction", "/ai compact")):
                peer.send(d.packet(text))
                ctx.equal(f"{name} over the rate is answered by the Host", told(peer), late)
            ctx.equal("a command over the rate does nothing",
                      d.rows("SELECT (SELECT count(*) FROM memory_command_events),(SELECT count(*) FROM compact_manual)"),
                      [(3, 0)])
            for name, text in (("a group switch", "/ai on"), ("the long form of a switch", "/ai admin group current disable")):
                control = d.packet(text, 702)
                peer.send(control)
                frame = expect(peer, "send_group_msg")
                ack(peer, frame, {"message_id": 93000 + d.mid})
                ctx.equal(f"{name} over the rate is answered by the Host, in a group it does not know",
                          (plain_text(frame["params"]["message"]), frame["params"]["group_id"]), (late, 702))
                peer.send(control)
            ctx.equal("a refused switch switches nothing", d.rows("SELECT count(*) FROM recovered_groups"), [(0,)])
            ctx.equal("trace entries are kept for EXECUTION_TRACE_RETENTION_DAYS", d.rows(kept), [(14 * 86400,)])
        with d.running(EXECUTION_TRACE_RETENTION_DAYS="30"):
            ctx.equal("entries already kept follow a changed retention", d.rows(kept), [(30 * 86400,)])
        ample = {"PER_USER_REQUESTS_PER_MINUTE": "100"}
        with d.running(**ample), closing(d.connect()) as peer:
            prove(peer, "100")
            d.until(lambda: d.state()[1]["online"])
            peer.send(d.packet(" /ai help", 700, at="100"))
            frame = expect(peer, "send_group_msg")
            ack(peer, frame, {"message_id": 94000})
            ctx.check("a command after a mention of the Bot is answered by the Host",
                      "/ai help" in plain_text(frame["params"]["message"]))
            nothing_asked("the model never sees a command after a mention of the Bot")
            peer.send(d.packet("this one is sent"))
            raw, sent = model.receive(timeout=12)
            ctx.check("no refused message is in the history of a later one",
                      "每天提醒我" in raw and "third question" not in raw and "长" * 21 not in raw)
            waiting = d.packet("this one waits", 700, at="100")
            peer.send(waiting)
            d.until(lambda: d.rows(calls) == [(1, 1)])
        sent.put(None)
        with d.running(**ample):
            raw, answer = model.receive(timeout=12)
            ctx.check("a call that was waiting when the Host stopped goes out after the restart",
                      "this one waits" in raw)
            reply(answer)
            ctx.equal("only the call that was sent is unknown",
                      d.rows("SELECT count(*) FROM model_attempts WHERE ever_unknown"), [(1,)])
    return {"limited": d.rows("SELECT notice,reply_state FROM limited_inputs ORDER BY event")}
