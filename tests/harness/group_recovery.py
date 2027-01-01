"""A superuser opens a paused or an unknown group from inside it: whose word counts, which Bot is proved to be there,
what a race leaves, and what the people in the group read. Bots are loopback OneBot peers; what upstream's tests write
into their database between two steps is written into this one's the same way."""
import json
import os
import sqlite3
from contextlib import ExitStack, closing

from tests.harness.adopted_bot import plain_text
from tests.harness.compact import Owner
from tests.peers.onebot.peer import Peer

UPSTREAM = "tests/unit/test_group_route_recovery.py::"
ADDRESSED = "tests/unit/test_native_mention_commands.py::test_"
BOTS = ("100", "101", "102")
KEYS = {bot: "group-recovery-synthetic-key-" + bot for bot in BOTS}
MEMBER = "00000000-0000-4000-8000-000000000724"
ENABLE = "/ai admin group current enable"
UNOPENED = "无法恢复：当前群未配置、账号不可用或群成员验证失败。"
OPENED, HANDLED, CHANGED, SEVERAL = "恢复可用路由", "已处理", "刚发生变化", "多个可用账号"
PAUSED = {"paused-%s" % name: str(820 + n) for n, name in enumerate((
    "non_admin", "bot_author", "forged_handle", "mismatched_presence", "missing_member", "disabled_presence",
    "ineligible_presence", "disabled_person"))}


class Room:
    """One service, three configured Bots, and groups that are paused by configuration or unknown to it."""

    def __init__(self, ctx, path="group-recovery", groups=dict.fromkeys(("801", *PAUSED.values()), "paused")):
        self.ctx, self.o = ctx, Owner(ctx, path, 66)
        self.mid, self.peers = 60000, {}
        o = self.o
        with o.svc.running():
            self.stages = {"100": o.bot["assignment"]}
            for bot in BOTS[1:]:
                self.stages[bot] = o.op("account", "open", "qq", "compact", bot, 1, "--start", 1)["assignment"]
            o.op("person", "create", MEMBER)
            o.op("account", "open", "qq", "compact", "201", 1, "--person", MEMBER, "--start", 1)
            o.op("person", "set-admin", o.actor, "true")
        with (o.svc.data / "yuki.toml").open("a", encoding="utf-8") as config:
            config.write('\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n'
                         + "".join('"%s"="%s"\n' % item for item in groups.items())
                         + "".join('[[qq.bots]]\nself_id="%s"\nstage=%s\ntoken_env="GROUP_RECOVERY_%s"\n'
                                   % (bot, json.dumps(stage), bot) for bot, stage in self.stages.items()))
        self.environment = {**os.environ, **{"GROUP_RECOVERY_" + bot: key for bot, key in KEYS.items()}}

    def edit(self, *statements):
        with closing(sqlite3.connect(self.o.svc.data / "core.sqlite", timeout=5)) as db:
            for statement in statements:
                db.execute(*statement) if isinstance(statement, tuple) else db.execute(statement)
            db.commit()

    def online(self, bot):
        return self.o.op("qq", "status", bot)["online"]

    def connect(self, bot):
        self.peers[bot] = Peer(self.o.svc.address, bot, KEYS[bot])
        self.o.until(lambda: self.online(bot))
        return self.peers[bot]

    def leave(self, bot):
        self.peers.pop(bot).close()
        self.o.until(lambda: not self.online(bot))

    def close(self):
        while self.peers:
            self.peers.popitem()[1].close()

    def send(self, group, text=ENABLE, *, via="100", user="200", bot=None, repeat=None, **sender):
        """A message in the group on one Bot's connection, or the same native message once more."""
        if repeat is None:
            self.mid += 1
            repeat = {"post_type": "message", "message_type": "group", "sub_type": "normal", "group_id": int(group),
                      "self_id": int(bot or via), "user_id": int(user), "message_id": self.mid,
                      "time": 1_700_000_000 + self.mid, "sender": {"nickname": "Alice", **sender},
                      "message": [{"type": "text", "data": {"text": text}}]}
        self.peers[via].send(repeat)
        return repeat

    def probe(self, bot, group):
        """The question whether the Bot is in the group, still to be answered."""
        frame = self.peers[bot].receive()
        asked = {"group_id": int(group), "user_id": int(bot), "no_cache": True}
        if (frame["action"], frame["params"]) != ("get_group_member_info", asked):
            raise AssertionError("expected a membership question, got " + json.dumps(frame, ensure_ascii=False))
        return bot, group, frame["echo"]

    def answer(self, probe, member=True):
        bot, group, echo = probe
        self.peers[bot].send({"echo": echo, "status": "ok", "retcode": 0, "data": {
            "user_id": int(bot), "group_id": int(group)}} if member else
            {"echo": echo, "status": "failed", "retcode": 100, "data": None, "message": "not a member"})

    def said(self, bot="100"):
        frame = self.peers[bot].receive()
        if frame["action"] != "send_group_msg":
            raise AssertionError("expected a reply in the group, got " + json.dumps(frame, ensure_ascii=False))
        self.peers[bot].send({"echo": frame["echo"], "status": "ok", "retcode": 0,
                              "data": {"message_id": 700000 + self.mid}})
        return plain_text(frame["params"]["message"])

    def quiet(self, seconds=0.3):
        return all([peer.idle(seconds if n == 0 else 0.1) for n, peer in enumerate(self.peers.values())])

    def route(self, group):
        """The group's pinned Bot, its switch, and how often its route has changed."""
        found = self.o.rows("SELECT stage,enabled,revision FROM recovered_groups WHERE native_group=?", group)
        return found[0] if found else None

    def receipts(self, group):
        return self.o.rows("SELECT count(*) FROM group_recovery_receipts WHERE native_group=?", group)[0][0]

    def stored(self, group):
        """Messages of the group that became events."""
        where = json.dumps(["qq", "compact", group], separators=(",", ":"))
        return self.o.rows("SELECT count(*) FROM events e JOIN entries d ON d.id=e.entry_id WHERE d.space=?", where)[0][0]

    def open(self, group, via="100"):
        packet = self.send(group, via=via)
        self.answer(self.probe(via, group))
        text = self.said(via)
        if OPENED not in text:
            raise AssertionError("the group did not open: " + text)
        return packet

    def pause(self, group):
        self.edit(("UPDATE recovered_groups SET enabled=0,revision=revision+1 WHERE native_group=?", (group,)))
        return self.route(group)


def scenes(ctx):
    room = Room(ctx)
    with room.o.svc.running(environment=room.environment), ExitStack() as stack:
        stack.callback(room.close)
        room.connect("100")
        opened(ctx, room)
        registered(ctx, room)
        addressed(ctx, room)
        repeated(ctx, room)
        unwritten(ctx, room)
        for kind, first in (("paused", None), ("new", 490100)):
            refused(ctx, room, kind, first)
        raced(ctx, room)
        rechecked(ctx, room)
        unrelated(ctx, room)
        several(ctx, room)
    return {"routes": room.o.rows("SELECT native_group,stage,enabled,revision FROM recovered_groups ORDER BY native_group"),
            "receipts": room.o.rows("SELECT count(*) FROM group_recovery_receipts")}


def opened(ctx, room):
    """A group the configuration pauses: a command there is answered with the way to open it."""
    room.send("801", "/ai status")
    ctx.check("a superuser's command in a paused group is answered with the command that opens it",
              ENABLE in room.said())
    room.send("801", "/ai status", user="201")
    room.send("801", "an ordinary line")
    ctx.check("nobody else's command and no ordinary line in a paused group is answered", room.quiet())
    room.open("801")
    ctx.equal("the superuser's enable opens the paused group, once, and is no message of the chat",
              (room.route("801")[1], room.receipts("801"), room.stored("801")), (1, 1, 0))
    room.send("801", "/ai ping")
    ctx.check("a command runs in the group that was opened", room.said().startswith("pong"))
    ctx.witness(UPSTREAM + "test_superuser_on_recovers_legacy_pauses_and_commands_without_chat_side_effects",
                "a superuser's command in a paused group is answered with the command that opens it",
                "the superuser's enable opens the paused group, once, and is no message of the chat",
                "a command runs in the group that was opened")


def registered(ctx, room):
    """A group nobody configured."""
    group = "490001"
    ctx.equal("the new group is unknown before it is opened", (room.route(group), room.stored(group)), (None, 0))
    packet = room.send(group)
    probe = room.probe("100", group)
    with closing(sqlite3.connect(room.o.svc.data / "core.sqlite", timeout=1, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("ROLLBACK")
    room.answer(probe)
    text = room.said()
    ctx.check("the Bot's membership is asked once, while the one writer is free, and the new group opens",
              OPENED in text and room.quiet())
    ctx.equal("a new group is opened for the Bot that proved it is there, with one receipt and no message",
              (room.route(group), room.receipts(group), room.stored(group)), ((room.stages["100"], 1, 1), 1, 0))
    paused = room.pause(group)
    room.send(group, repeat=packet)
    ctx.equal("the same request after a pause is answered as handled and opens nothing",
              (HANDLED in room.said(), room.route(group), room.receipts(group)), (True, paused, 1))
    room.open(group)
    room.send(group, "/ai ping")
    ctx.check("a new request opens the new group again, and a command runs there", room.said().startswith("pong"))
    ctx.witness(UPSTREAM + "test_superuser_on_registers_proven_new_group_atomically_and_replay_is_stable",
                "the new group is unknown before it is opened",
                "the Bot's membership is asked once, while the one writer is free, and the new group opens",
                "a new group is opened for the Bot that proved it is there, with one receipt and no message",
                "the same request after a pause is answered as handled and opens nothing",
                "a new request opens the new group again, and a command runs there")
    before = room.route(group)
    room.edit(("DELETE FROM recovered_groups WHERE native_group=?", (group,)),
              ("DELETE FROM group_recovery_receipts WHERE native_group=?", (group,)))
    room.open(group)
    ctx.equal("a known group whose route is missing gets the route of the Bot proved to be there",
              room.route(group)[:2], before[:2])
    ctx.witness(UPSTREAM + "test_recovery_creates_missing_routes_only_for_the_proven_existing_group",
                "a known group whose route is missing gets the route of the Bot proved to be there")


def addressed(ctx, room):
    """A mention of the Bot in front of a command is its address. Nothing else in front of one is."""
    group, unknown = "490020", "490021"

    def say(where, *parts):
        """A string is text, a number is a mention of that account."""
        room.mid += 1
        return room.send(where, repeat={
            "post_type": "message", "message_type": "group", "sub_type": "normal", "group_id": int(where), "self_id": 100,
            "user_id": 200, "message_id": room.mid, "time": 1_700_000_000 + room.mid, "sender": {"nickname": "Alice"},
            "message": [{"type": "at", "data": {"qq": str(part)}} if isinstance(part, int) else
                        {"type": "text", "data": {"text": part}} for part in parts]})

    def kept(packet):
        """The words of the message as the store has them."""
        rows = room.o.until(lambda: room.o.rows("SELECT envelope FROM events WHERE source_key=?", str(packet["message_id"])))
        return [part["text"] for part in json.loads(rows[0][0])["segments"] if part["type"] == "text"]

    say(unknown, "@Yuki " + ENABLE)
    literal = (room.quiet(), room.route(unknown))
    say(group, " \t", 100, "  " + ENABLE)
    room.answer(room.probe("100", group))
    opened_by = OPENED in room.said()
    name = "a group opens for its command after a mention of the Bot, and not after words that look like one"
    ctx.equal(name, (literal, opened_by, room.route(group)[1]), ((True, None), True, 1))
    ctx.witness(ADDRESSED + "native_bot_address_works_for_disabled_group_recovery", name)
    asked = say(group, " \t", 100, "  /ai ping")
    answer = room.said()
    whole = "a command after a mention of the Bot runs, and the message is kept as it was written"
    ctx.equal(whole, (answer.startswith("pong"), kept(asked)), (True, [" \t", "  /ai ping"]))
    ctx.witness(ADDRESSED + "native_current_bot_address_precedes_group_control_without_rewriting[yuki]", name, whole)

    before = room.route(group)
    for parts, test in ((("@Yuki " + ENABLE,), "[original0]"), ((10055, " " + ENABLE), "[original1]"),
                        (("hello ", 100, " " + ENABLE), "[original2]"), ((100, " hello, how are you?"), "[original3]"),
                        ((100, " ", 10055, " " + ENABLE), None)):
        said = say(group, *parts)
        words = [part for part in parts if isinstance(part, str)]
        name = "what only looks like a command to the Bot is a message as it was written: " + (test or "another's mention")
        ctx.equal(name, (kept(said), room.quiet(), room.route(group)), (words, True, before))
        ctx.witness(ADDRESSED + ("literal_member_and_ordinary_chat_keep_the_original_body" + test if test else
                                 "real_member_after_bot_address_is_not_removed"), name)
    room.pause(group)
    say(group, 100, " ", 100, " " + ENABLE)
    room.answer(room.probe("100", group))
    ctx.equal("a group opens for its command after two mentions of the Bot", (OPENED in room.said(), room.route(group)[1]),
              (True, 1))


def repeated(ctx, room):
    group = "490002"
    room.open(group)
    room.edit(("DELETE FROM group_recovery_receipts WHERE native_group=?", (group,)))
    room.pause(group)
    # Both copies are read before either has its answer.
    packet = room.send(group)
    room.send(group, repeat=packet)
    probes = [room.probe("100", group), room.probe("100", group)]
    for probe in probes:
        room.answer(probe)
    texts = [room.said(), room.said()]
    ctx.equal("one request heard twice at once opens the group once",
              (sorted(OPENED in text for text in texts), sorted(HANDLED in text for text in texts),
               room.route(group)[1], room.receipts(group)), ([False, True], [False, True], 1, 1))
    paused = room.pause(group)
    room.send(group, repeat=packet)
    ctx.equal("a request already handled does not open a group an operator paused since",
              (HANDLED in room.said(), room.route(group), room.receipts(group)), (True, paused, 1))
    ctx.witness(UPSTREAM + "test_recovery_replay_does_not_reapply_after_an_operator_pause",
                "one request heard twice at once opens the group once",
                "a request already handled does not open a group an operator paused since")


def unwritten(ctx, room):
    """The record of the request cannot be written."""
    known, new = "490003", "490004"
    room.open(known)
    before, receipts = room.pause(known), room.receipts(known)
    room.edit("CREATE TRIGGER refuse_recovery BEFORE INSERT ON group_recovery_receipts BEGIN "
              "SELECT RAISE(ABORT,'injected'); END")
    for group in (known, new):
        room.send(group)
        room.answer(room.probe("100", group))
        ctx.check("a request that cannot be recorded is not said to have opened a group", OPENED not in room.said())
    room.edit("DROP TRIGGER refuse_recovery")
    ctx.equal("a paused group stays paused when the record of the request fails",
              (room.route(known), room.receipts(known)), (before, receipts))
    ctx.equal("a new group stays unknown when the record of the request fails",
              (room.route(new), room.receipts(new), room.stored(new)), (None, 0, 0))
    ctx.witness(UPSTREAM + "test_recovery_audit_failure_rolls_back_routes_and_enable",
                "a paused group stays paused when the record of the request fails")
    ctx.witness(UPSTREAM + "test_new_group_registration_audit_failure_rolls_back_identity_and_routes",
                "a new group stays unknown when the record of the request fails")


def refused(ctx, room, kind, first):
    """Who asks, on whose connection, and which Bot is there: each wrong once, and nothing changes."""
    test = ("test_recovery_rejects_untrusted_or_unreachable_requests" if kind == "paused"
            else "test_new_group_registration_rejects_untrusted_or_unproven_requests")
    cases = ["non_admin", "missing_member", "disabled_presence", "ineligible_presence", "forged_handle",
             "mismatched_presence", "disabled_person", "bot_author" if kind == "paused" else "ambiguous"]
    # The Bot's and the person's own rows are put back as they were.
    broken = {"disabled_presence": ("UPDATE assignments SET status=? WHERE id=?", "disabled", "active", room.stages["100"]),
              "ineligible_presence": ("UPDATE assignments SET ingest_eligible=? WHERE id=?", 0, 1, room.stages["100"]),
              "disabled_person": ("UPDATE persons SET enabled=? WHERE id=?", 0, 1, room.o.actor)}
    for n, case in enumerate(cases):
        group = PAUSED["paused-" + case] if kind == "paused" else str(first + n)
        told = ""
        if case in broken:
            sql, wrong, right, target = broken[case]
            room.edit((sql, (wrong, target)))
            room.send(group)
            if case == "disabled_person":
                silent = room.quiet()
            else:
                told, silent = room.said(), True
                ctx.check("the superuser reads that a Bot that hears no group cannot open one: %s, %s" % (kind, case),
                          told == UNOPENED)
            room.edit((sql, (right, target)))
        elif case == "forged_handle":
            # A message that names another Bot than the one its connection belongs to.
            room.send(group, bot="101")
            silent = room.peers["100"].receive() is None
            room.leave("100")
            room.connect("100")
        elif case == "mismatched_presence":
            # The Bot's message on a connection that belongs to another account.
            room.connect("101")
            room.send(group, via="101", bot="100")
            silent = room.peers["101"].receive() is None
            room.leave("101")
        elif case == "missing_member":
            room.send(group)
            room.answer(room.probe("100", group), member=False)
            told, silent = room.said(), True
        elif case == "ambiguous":
            room.connect("101")
            room.send(group)
            for bot in ("100", "101"):
                room.answer(room.probe(bot, group))
            told, silent = room.said(), True
            room.leave("101")
        else:
            room.send(group, **({"user": "201"} if case == "non_admin" else {"is_bot": True}))
            silent = room.quiet()
        name = "a %s group stays closed: %s" % (kind, case.replace("_", " "))
        ctx.equal(name, (silent, OPENED in told, case == "ambiguous" and SEVERAL not in told, room.route(group),
                         room.receipts(group), room.stored(group)), (True, False, False, None, 0, 0))
        ctx.witness(UPSTREAM + "%s[%s]" % (test, case), name)


def raced(ctx, room):
    """Something changes between the proof and the write."""
    known = "490005"
    room.open(known)
    room.pause(known)
    receipts = room.receipts(known)
    room.send(known)
    probe = room.probe("100", known)
    room.edit(("UPDATE recovered_groups SET revision=revision+1 WHERE native_group=?", (known,)))
    before = room.route(known)
    room.answer(probe)
    ctx.equal("a route that changed while the Bot was asked is left as it is",
              (CHANGED in room.said(), room.route(known), room.receipts(known)), (True, before, receipts))
    ctx.witness(UPSTREAM + "test_recovery_race_fails_closed[route_revision]",
                "a route that changed while the Bot was asked is left as it is")
    room.send(known)
    probe = room.probe("100", known)
    old = room.peers.pop("100")
    room.connect("100")
    try:
        # The newer connection has the Bot's place once the older one is closed.
        while old.receive() is not None:
            pass
    except ConnectionResetError:
        pass
    try:
        old.send({"echo": probe[2], "status": "ok", "retcode": 0, "data": {"user_id": 100, "group_id": int(known)}})
    except OSError:
        pass
    old.close()
    ctx.equal("a Bot that connected anew while it was asked opens nothing by the older connection",
              (room.quiet(1), room.route(known), room.receipts(known)), (True, before, receipts))
    ctx.witness(UPSTREAM + "test_recovery_race_fails_closed[connection]",
                "a Bot that connected anew while it was asked opens nothing by the older connection")

    test = UPSTREAM + "test_new_group_registration_race_never_creates_or_replaces_owner[%s]"
    group = "490006"
    room.send(group)
    probe = room.probe("100", group)
    room.edit(("UPDATE assignments SET status='disabled' WHERE id=?", (room.stages["100"],)))
    room.answer(probe)
    text = room.said()
    room.edit(("UPDATE assignments SET status='active' WHERE id=?", (room.stages["100"],)))
    ctx.equal("a Bot disabled while it was asked opens no new group",
              (CHANGED in text, room.route(group), room.receipts(group), room.stored(group)), (True, None, 0, 0))
    ctx.witness(test % "presence_disabled", "a Bot disabled while it was asked opens no new group")
    group = "490007"
    room.send(group)
    probe = room.probe("100", group)
    room.edit(("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('compact',?,NULL,0,1)",
               (group,)))
    room.answer(probe)
    ctx.equal("a new group that was registered closed while the Bot was asked stays closed and without a Bot",
              (CHANGED in room.said(), room.route(group), room.receipts(group), room.stored(group)),
              (True, (None, 0, 1), 0, 0))
    ctx.witness(test % "existing_owner",
                "a new group that was registered closed while the Bot was asked stays closed and without a Bot")


def rechecked(ctx, room):
    """The Bot that was proved is read again in the write."""
    group = "490008"
    room.open(group)
    before, receipts = room.pause(group), room.receipts(group)
    stage = room.stages["100"]
    back = "UPDATE assignments SET status='active',ended_at=NULL,ingest_eligible=1 WHERE id=?"
    for change, sql in (("disabled", "UPDATE assignments SET status='disabled' WHERE id=?"),
                        ("ended", "UPDATE assignments SET status='ended',ended_at=first_observed WHERE id=?"),
                        ("ingest", "UPDATE assignments SET ingest_eligible=0 WHERE id=?")):
        room.send(group)
        probe = room.probe("100", group)
        room.edit((sql, (stage,)))
        room.answer(probe)
        text = room.said()
        room.edit((back, (stage,)))
        name = "a Bot that stopped receiving while it was asked opens no paused group: " + change
        ctx.equal(name, (CHANGED in text, room.route(group), room.receipts(group)), (True, before, receipts))
        ctx.witness(UPSTREAM + "test_group_recovery_rechecks_selected_presence_facts[%s]" % change, name)


def unrelated(ctx, room):
    """What changes about another Bot, or about nothing the proof is of, does not matter."""
    group = "490009"
    room.open(group)
    revise = "UPDATE assignments SET revision=revision+1 WHERE id=?"
    changes = {"connect": lambda: room.connect("101"), "disconnect": lambda: room.leave("101"),
               "revision": lambda: room.edit((revise, (room.stages["101"],))),
               "selected_revision": lambda: room.edit((revise, (room.stages["100"],)))}
    for change, make in changes.items():
        if change == "revision":
            room.connect("101")
        room.edit(("DELETE FROM group_recovery_receipts WHERE native_group=?", (group,)))
        room.pause(group)
        room.send(group)
        probe = room.probe("100", group)
        make()
        room.answer(probe)
        name = "the paused group opens for its Bot whatever changes beside it: " + change.replace("_", " ")
        ctx.equal(name, (OPENED in room.said(), room.route(group)[:2], room.receipts(group), room.stored(group)),
                  (True, (room.stages["100"], 1), 1, 0))
        ctx.witness(UPSTREAM + "test_group_recovery_ignores_changes_outside_selected_entry_facts[%s]" % change, name)
    room.leave("101")


def several(ctx, room):
    """Another Bot takes a group over only when it is the one Bot there, and never from a Bot that is there."""
    group = "490010"
    room.open(group)
    before = room.pause(group)
    room.connect("101")
    room.send(group, via="101")
    room.answer(room.probe("100", group))
    ctx.equal("a Bot never takes the group of a Bot that is still there", (room.quiet(), room.route(group)), (True, before))
    room.leave("100")
    room.connect("102")
    room.send(group, via="101")
    for bot in ("101", "102"):
        room.answer(room.probe(bot, group))
    ctx.equal("a group whose Bot is gone is given to neither of two others", (SEVERAL in room.said("101"), room.route(group)),
              (True, before))
    ctx.witness(UPSTREAM + "test_recovery_rejects_multiple_replacements",
                "a group whose Bot is gone is given to neither of two others")
    room.send(group, via="101")
    room.answer(room.probe("101", group))
    room.answer(room.probe("102", group), member=False)
    ctx.equal("a group whose Bot is gone goes to the one other Bot that is there",
              (OPENED in room.said("101"), room.route(group)[:2]), (True, (room.stages["101"], 1)))
    ctx.witness(UPSTREAM + "test_recovery_uses_unique_member_but_never_steals_a_healthy_pin",
                "a Bot never takes the group of a Bot that is still there",
                "a group whose Bot is gone goes to the one other Bot that is there")
