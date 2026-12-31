"""Who answers a group, and which Bot a person is reached by first, as Bots come and go: the one Bot online and in the
group takes it over once its own is gone, and nothing else moves it. What upstream's tests write between two steps is
written into this store the same way."""
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing

from tests.harness.group_recovery import ENABLE, Room

UPSTREAM = "tests/unit/test_presence_routing.py::"
UNKNOWN = "tests/integration/test_route_membership_unknown.py::"
# Each pass asks about these in order, so the question about the last one comes when the ones before are settled.
GROUP, LAST = "811", "812"


class Post(Room):
    def __init__(self, ctx):
        super().__init__(ctx, "route-takeover", {GROUP: "open", LAST: "open"})

    def connect(self, bot):
        # These Bots answer for themselves who is in a group.
        peer = super().connect(bot)
        peer.routes = True
        return peer

    def ask(self, bot, group=GROUP):
        """The next question to this Bot, which has to be about this group."""
        return self.probe(bot, group)

    def settle(self, bot, member=False):
        """The question about the last group: the ones before it are settled."""
        self.answer(self.ask(bot, LAST), member)

    def write(self, bot, user="200"):
        """A private message to one Bot, which opens that private conversation."""
        self.mid += 1
        mid = self.mid
        self.peers[bot].send({"post_type": "message", "message_type": "private", "sub_type": "friend",
                              "self_id": int(bot), "user_id": int(user), "message_id": mid,
                              "time": 1_700_000_000 + mid, "sender": {"nickname": "Alice"},
                              "message": [{"type": "text", "data": {"text": "hello"}}]})
        self.o.until(lambda: self.o.rows("SELECT 1 FROM events WHERE source_key=? AND bot_stage=?", str(mid),
                                         self.stages[bot]))
        return mid

    def claimed(self, bot, mid):
        """The turn of a message this Bot heard."""
        event = self.o.rows("SELECT id FROM events WHERE source_key=? AND bot_stage=?", str(mid), self.stages[bot])[0][0]
        return self.o.op("ingress", "claim", event, name="claim the message")["execution"]

    def intend(self, execution, operation, text):
        self.o.op("effect", "intent", execution, operation, self.o.actor, "external", "send", json.dumps({"text": text}),
                  name="record the send " + operation)
        return "social", "deliver", execution, operation, self.o.actor

    def delivered(self, bot, send):
        """A send as it leaves on one Bot's connection, acknowledged, and what its receipt says."""
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.o.op, *send, name="deliver the send " + send[3])
            frame = self.peers[bot].receive()
            self.mid += 1
            self.peers[bot].send({"echo": frame["echo"], "status": "ok", "retcode": 0,
                                  "data": {"message_id": 700000 + self.mid}})
            parts = pending.result(timeout=15)["parts"]
        where = frame["params"].get("group_id") or frame["params"].get("user_id")
        return frame["action"], int(where), [part["state"] for part in parts]

    def person(self):
        """The person's first contact: its Bot, whether it is on, and its revision."""
        found = self.o.rows("SELECT e.bot_stage,r.enabled,r.revision FROM proactive_routes r JOIN entries e ON e.id=r.entry "
                            "WHERE r.person=?", self.o.actor)
        return found[0] if found else None

    def group(self, group=GROUP):
        """What is kept of a group's route: its Bot, its switch, its revision, and whether it waits for a person."""
        found = self.o.rows("SELECT stage,enabled,revision,paused FROM recovered_groups WHERE native_group=?", group)
        return found[0] if found else None

    def windows(self):
        return self.o.rows("SELECT d.id,d.scope,coalesce(w.generation,1),d.closed_at FROM entries d "
                           "LEFT JOIN main_windows w ON w.conversation=d.id ORDER BY d.id")

    def heard(self, bot, group=GROUP):
        """Whether a message of the group on this Bot's connection becomes one of the chat."""
        before = self.stored(group)
        self.send(group, "a line in the group", via=bot, user="201")
        # A private message after it on the same connection is stored when the one before it has been dealt with.
        self.write(bot, user="201")
        return self.stored(group) == before + 1


def scenes(ctx):
    post = Post(ctx)
    a, b, c = (post.stages[bot] for bot in ("100", "101", "102"))
    with post.o.svc.running(environment=post.environment), ExitStack() as stack:
        stack.callback(post.close)
        alone(ctx, post, a)
        taken(ctx, post, b)
        unanswered(ctx, post, b)
        refused(ctx, post)
        changed(ctx, post, b, c)
    return {"groups": post.o.rows("SELECT native_group,stage,enabled,revision,paused FROM recovered_groups"),
            "person": post.person()}


def alone(ctx, post, a):
    """One Bot: it is asked nothing, and its going and coming back moves nothing."""
    post.connect("100")
    ctx.check("the group's Bot hears the group", post.heard("100"))
    none = post.person()
    post.write("100")
    post.leave("100")
    post.connect("100")
    post.o.until(post.person)
    first = post.person()
    ctx.equal("a person nobody was online for has no first contact, and the one Bot that comes takes it",
              (none, first[:2]), (None, (a, 1)))
    asked = post.send(GROUP, "a question in the group", via="100")["message_id"]
    turns = {"private": post.claimed("100", post.write("100")), "group": post.claimed("100", asked)}
    sends = {(kind, when): post.intend(turn, "%s-%s" % (kind, when), "an answer") for kind, turn in turns.items()
             for when in ("away", "back", "ineligible")}
    before = (first, post.group(), post.windows())
    post.leave("100")
    away = (post.person(), post.group(), post.windows())
    lost = [send for (_, when), send in sends.items() if when == "away"]
    for send in lost:
        post.o.svc.command("operator", *send, accepted=False, name="refuse the send " + send[3])
    left = [post.o.rows("SELECT state,(SELECT count(*) FROM social_plans p WHERE p.namespace=o.namespace AND "
                        "p.operation_id=o.operation_id) FROM operations o WHERE namespace=? AND operation_id=?",
                        send[2], send[3]) for send in lost]
    post.connect("100")
    # Its own coming back is the one thing that could ask or move anything here.
    still = post.peers["100"].idle(0.3)
    ctx.equal("a Bot that is away for a moment keeps its people and its groups, and every conversation its window",
              (still, away, (post.person(), post.group(), post.windows())), (True, before, before))
    ctx.equal("nothing is sent for a Bot that is away",
              (left, post.peers["100"].idle(0.1)), ([[("intent", 0)]] * 2, True))
    private, group = ("send_private_msg", 200, ["confirmed"]), ("send_group_msg", int(GROUP), ["confirmed"])
    ctx.equal("the Bot that came back sends to its people and its groups as before, and hears them",
              (post.delivered("100", sends["private", "back"]), post.delivered("100", sends["group", "back"]),
               post.heard("100")), (private, group, True))
    ctx.witness(UPSTREAM + "test_transient_disconnect_preserves_routes_until_same_presence_reconnects",
                "a Bot that is away for a moment keeps its people and its groups, and every conversation its window",
                "nothing is sent for a Bot that is away",
                "the Bot that came back sends to its people and its groups as before, and hears them")
    eligible = "UPDATE assignments SET ingest_eligible=? WHERE id=?"
    post.edit((eligible, (0, a)))
    sent = [post.delivered("100", sends[kind, "ineligible"]) for kind in ("private", "group")]
    post.edit((eligible, (1, a)))
    ctx.equal("a Bot that may not hear groups still sends to its people and its groups", sent, [private, group])
    ctx.witness(UPSTREAM + "test_ingest_eligible_does_not_block_person_or_space_send",
                "a Bot that may not hear groups still sends to its people and its groups")


def taken(ctx, post, b):
    """A second Bot takes nothing while the first is there, and everything it can once the first is gone."""
    first = post.person()
    post.connect("101")
    for group in (GROUP, LAST):
        post.answer(post.ask("100", group))
    ctx.equal("a second Bot asks for nothing while the group's own Bot is in the group",
              (post.group(), post.peers["101"].idle(0.3)), (None, True))
    ctx.equal("the second Bot's copy of a group's message is not heard, and the first one's is",
              (post.heard("101"), post.heard("100"), post.group()), (False, True, None))
    post.write("101")
    ctx.equal("a person two Bots can reach stays with the first", post.person(), first)
    post.leave("100")
    probe = post.ask("101")
    moved = post.person()
    ctx.equal("a person goes to the other Bot once the first is gone, under a new revision",
              (moved[:2], moved[2] != first[2]), ((b, 1), True))
    post.answer(probe)
    post.settle("101")
    ctx.equal("a group goes to the one other Bot in it once its own is gone", post.group(), (b, 1, 1, 0))
    ctx.check("the group's new Bot hears it", post.heard("101"))
    # A message of a group whose Bot is away has the question asked once more.
    stored = post.stored(LAST)
    post.send(LAST, "a line nobody hears", via="101", user="201")
    post.settle("101")
    post.write("101", user="201")
    ctx.equal("a group the other Bot is not in stays where it was",
              (post.group(LAST), post.stored(LAST) - stored, post.peers["101"].idle(0.3)), (None, 0, True))
    ctx.witness(UPSTREAM + "test_takeover_zero_one_many_and_route_pause",
                "a person nobody was online for has no first contact, and the one Bot that comes takes it",
                "a person two Bots can reach stays with the first",
                "a person goes to the other Bot once the first is gone, under a new revision")
    ctx.witness("tests/integration/test_main_connection_lifespan.py::"
                "test_normal_disconnect_reconciles_while_application_is_live",
                "a person nobody was online for has no first contact, and the one Bot that comes takes it",
                "a second Bot asks for nothing while the group's own Bot is in the group",
                "a person two Bots can reach stays with the first",
                "a person goes to the other Bot once the first is gone, under a new revision",
                "the group's new Bot hears it")
    ctx.witness(UPSTREAM + "test_space_takeover_zero_one_many_and_membership_probe",
                "a second Bot asks for nothing while the group's own Bot is in the group",
                "a group goes to the one other Bot in it once its own is gone",
                "a group the other Bot is not in stays where it was")
    ctx.witness(UPSTREAM + "test_authoritative_ingest_survives_second_presence",
                "the group's Bot hears the group",
                "the second Bot's copy of a group's message is not heard, and the first one's is",
                "the group's new Bot hears it")


def unanswered(ctx, post, b):
    """A Bot that does not say whether it is in the group is not read as one that is not."""
    post.connect("100")
    post.answer(post.ask("101"))
    post.answer(post.ask("100", LAST))
    before = post.group()
    # The first Bot back, the group stays with the one that has it now.
    ctx.equal("a group stays with the Bot that took it when its first one comes back", before, (b, 1, 1, 0))
    post.connect("102")
    post.ask("101")
    ctx.equal("a group whose Bot does not answer in time stays with it, and no other Bot is asked",
              (post.peers["100"].idle(3.6), post.peers["102"].idle(0.1), post.group()), (True, True, before))
    ctx.witness(UNKNOWN + "test_probe_without_an_answer_keeps_the_route[U1_U2_timeout-failure0]",
                "a group whose Bot does not answer in time stays with it, and no other Bot is asked")
    post.leave("102")
    post.ask("101")
    post.leave("101")
    # Asked because the group's Bot is gone now, and once: its lost answer had nobody else asked.
    probe = post.ask("100")
    kept = post.group()
    post.answer(probe, False)
    ctx.equal("a group whose Bot goes while it is asked stays with it, and its lost answer has no other Bot asked",
              (kept, post.peers["100"].idle(0.5), post.group()), (before, True, before))
    ctx.witness(UNKNOWN + "test_probe_without_an_answer_keeps_the_route[U3_disconnected-failure1]",
                "a group whose Bot goes while it is asked stays with it, and its lost answer has no other Bot asked")
    post.connect("101")
    post.answer(post.ask("101"))
    post.answer(post.ask("100", LAST))
    post.leave("101")
    probe = post.ask("100")
    post.connect("101")
    post.answer(probe)
    # What was asked while it was away is asked again, and once more for its coming back.
    for _ in range(2):
        post.answer(post.ask("101"))
        post.answer(post.ask("100", LAST))
    ctx.equal("a group whose Bot is back before the other one's answer is not taken from it",
              (post.group(), post.heard("101")), (before, True))


def refused(ctx, post):
    """The platform says that a group's Bot is not in it."""
    revision = post.group()[2]
    post.connect("102")
    post.answer(post.ask("101"), False)
    post.answer(post.ask("100"))
    post.answer(post.ask("102"), False)
    post.answer(post.ask("100", LAST))
    # Bot 100 is the one the configuration names, which needs no pin.
    ctx.equal("a group whose Bot is no longer in it goes to the one that is",
              (post.group(), post.heard("100"), post.heard("101")), ((None, 1, revision + 1, 0), True, False))
    ctx.witness(UNKNOWN + "test_platform_refusal_is_not_a_member_and_the_member_account_takes_over",
                "a group whose Bot is no longer in it goes to the one that is")
    post.write("102")
    post.leave("102")
    post.answer(post.ask("100"))
    post.answer(post.ask("100", LAST))
    post.connect("102")
    post.answer(post.ask("100"), False)
    for bot in ("101", "102"):
        post.answer(post.ask(bot))
    post.answer(post.ask("100", LAST))
    ctx.equal("a group two other Bots are in waits for a person, and none of them hears it",
              (post.group(), [post.heard(bot) for bot in post.stages]), ((None, 1, revision + 2, 1), [False] * 3))
    post.leave("100")
    for probe in [post.ask(bot, LAST) for bot in ("101", "102")]:
        post.answer(probe, False)
    command = post.send(GROUP, "/ai status", via="101")
    told = ENABLE in post.said("101")
    # Each Bot has a group's message under a number of its own.
    post.send(GROUP, via="102", repeat={**command, "self_id": 102, "message_id": command["message_id"] + 500000})
    ctx.equal("a command two Bots hear in a group that waits is answered by one of them",
              (told, post.quiet(0.5)), (True, True))
    post.connect("100")
    post.answer(post.ask("100", LAST))
    post.leave("102")
    post.answer(post.ask("100", LAST))
    post.open(GROUP)
    ctx.equal("the superuser's enable ends the wait", (post.group()[1], post.group()[3], post.heard("100")), (1, 0, True))


def changed(ctx, post, b, c):
    """A route written while its takeover is under way is kept, and so is what it says from then on."""
    post.edit(("UPDATE recovered_groups SET stage=?,revision=revision+1 WHERE native_group=?", (b, GROUP)))
    revision, stored = post.group()[2], post.stored(GROUP)
    ctx.equal("the person's and the group's Bot is the one that goes", (post.person()[0], post.group()[0]), (b, b))
    with closing(sqlite3.connect(post.o.svc.data / "core.sqlite", timeout=5, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        post.peers.pop("101").close()
        time.sleep(0.5)  # the takeover has read the route by now and waits to write
        db.execute("UPDATE proactive_routes SET enabled=0,revision='written-between',entry=(SELECT id FROM entries "
                   "WHERE scope='private' AND actor_stage=? AND bot_stage=?) WHERE person=?",
                   (post.o.user["assignment"], c, post.o.actor))
        db.execute("COMMIT")
    probe = post.ask("100")
    person = (c, 0, "written-between")
    ctx.equal("a person's route written during a takeover is kept", post.person(), person)
    post.send(GROUP, "a line while the question is out", via="100", user="201")
    post.edit(("UPDATE recovered_groups SET stage=?,paused=1,revision=revision+1 WHERE native_group=?", (c, GROUP)))
    post.answer(probe)
    route = (c, 1, revision + 1, 1)
    ctx.equal("a group's route written during a takeover is kept", (post.peers["100"].idle(0.5), post.group()), (True, route))
    ctx.equal("a message that came during it is not heard, and neither is a later one",
              (post.stored(GROUP) - stored, post.heard("100"), post.group()), (0, False, route))
    post.leave("100")
    post.connect("100")
    ctx.equal("the next takeover leaves both as they were written",
              (post.peers["100"].idle(0.5), post.person(), post.group()), (True, person, route))
    later = "the next takeover leaves both as they were written"
    ctx.witness(UPSTREAM + "test_person_takeover_cas_does_not_overwrite_concurrent_write",
                "a person's route written during a takeover is kept", later)
    ctx.witness(UPSTREAM + "test_space_takeover_cas_does_not_overwrite_concurrent_write",
                "a group's route written during a takeover is kept", later)
    ctx.witness(UPSTREAM + "test_ingest_provision_cas_does_not_overwrite_concurrent_write",
                "a message that came during it is not heard, and neither is a later one", later)

    def chosen(bot, revision):
        return ("UPDATE proactive_routes SET enabled=1,revision=?,entry=(SELECT id FROM entries WHERE scope='private' "
                "AND actor_stage=? AND bot_stage=?) WHERE person=?", (revision, post.o.user["assignment"], bot, post.o.actor))

    post.connect("101")
    post.answer(post.ask("100", LAST))
    post.edit(chosen(b, "before"))
    database = post.o.svc.data / "core.sqlite"
    with closing(sqlite3.connect(database, timeout=5, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        post.peers.pop("101").close()
        time.sleep(0.5)  # as above
        db.execute(*chosen(c, "chosen-between"))
        db.execute("COMMIT")
    post.answer(post.ask("100", LAST))
    ctx.equal("a person's contact chosen during a takeover is kept, though its Bot is away too",
              post.person(), (c, 1, "chosen-between"))
    stored = post.stored(LAST)
    with closing(sqlite3.connect(database, timeout=5, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        post.send(LAST, "a line of a group that changes hands", via="100", user="201")
        time.sleep(0.5)  # the message has read its group's route by now and waits to be written
        db.execute("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision,paused,switched) "
                   "VALUES('compact',?,?,1,1,0,0)", (LAST, c))
        db.execute("COMMIT")
    post.answer(post.ask("100", LAST), False)
    post.write("100", user="201")
    ctx.equal("a message whose group went to another Bot before it was written is not taken in",
              (post.stored(LAST) - stored, post.group(LAST)), (0, (c, 1, 1, 0)))
