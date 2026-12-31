"""Who a message is from, through the QQ gateway of a deployment that meets its people by itself: names, accounts that
change hands, are paused, end or are forgotten, and messages that come late or twice."""
import json
import sqlite3
import time
import uuid
from contextlib import closing

from tests.harness.adopted_bot import Deployment, ack, expect, plain_text, prove
from tests.harness.person_claims import MERGED, ROUTES, UNUSABLE

OBSERVED = "tests/integration/test_ingress_person_observation.py::"
IDENTITY = "tests/unit/test_person_identity.py::"
AUTHORITY = "tests/unit/test_person_authority.py::"
LIFECYCLE = "tests/unit/test_assignment_admin_lifecycle.py::"
HISTORY = "tests/unit/test_account_author_history.py::"
NAMES = "tests/unit/test_account_name_observations.py::"
GROUP = json.dumps(["qq", "qq", "700"], separators=(",", ":"))
MINUTE = 60_000


class Ingress:
    def __init__(self, ctx, deployment):
        self.ctx, self.d, self.rows, self.peer = ctx, deployment, deployment.rows, None
        # The accounts of these scenes began an hour ago, on a whole second as QQ tells time.
        self.began = (int(time.time()) - 3600) * 1000

    def op(self, *args, name=None):
        return self.d.svc.command("operator", *map(str, args), name=name)

    def person(self, name=""):
        who = str(uuid.uuid4())
        self.op("person", "create", who, "--name", name, name="a person is created")
        return who

    def account(self, native, person=None, platform="qq", namespace="qq"):
        of = ["--person", person] if person else []
        return self.op("account", "open", platform, namespace, native, self.began, *of, "--start", self.began,
                       name="an account is opened")

    def twice(self, native):
        """An account that was one person's for ten minutes and is another's since."""
        source, target = self.person("Before"), self.person("Since")
        old = self.account(native, source)["assignment"]
        at = self.began + 10 * MINUTE
        new = self.op("account", "transfer", old, at, at, "--person", target, name="the account changes hands")["assignment"]
        return source, target, old, new

    def packet(self, user, text, *, at=None, group=None, **changes):
        frame = self.d.packet(text, group)
        frame["user_id"] = int(user)
        if at is not None:
            frame["time"] = at // 1000
        frame.update(changes)
        return frame

    def heard(self, packet):
        """Send it and something behind it: the first is dealt with once the second is stored."""
        self.peer.send(packet)
        behind = self.packet("555", "behind it")
        self.peer.send(behind)
        self.d.until(lambda: self.d.event(behind))
        return self.event(packet)

    def event(self, packet):
        """The one stored event of a packet: its ID, person, binding, conversation and account."""
        found = self.rows("SELECT id,raw_actor,actor_stage,entry_id,account_id FROM events WHERE source_key=?", str(packet["message_id"]))
        if len(found) > 1:
            raise AssertionError("one message became several events")
        return found[0] if found else None

    def stages(self, native, platform="qq"):
        return self.rows("SELECT s.id,s.original_person,s.status FROM assignments s JOIN accounts a ON a.id=s.account_id"
                         " WHERE a.native=? AND a.platform=? ORDER BY s.rowid", native, platform)

    def people(self):
        return self.rows("SELECT id FROM persons ORDER BY id")


def names(ctx, i):
    """The first name anybody is heard under stays the person's; the account goes by its latest one."""
    who = i.person()
    account = i.account("61073", who)

    def said(text, nickname):
        packet = i.packet("61073", text, group=700, group_name="Event group title", sender={"nickname": nickname, "card": "Event card"})
        return packet, i.heard(packet)

    first, original = said("first", "First name")
    said("second", "Renamed account")
    kept = "a person without a name gets the one their first message carries, and a later one renames only the account"
    ctx.equal(kept, (i.rows("SELECT name FROM persons WHERE id=?", who), i.rows("SELECT display_name,revision FROM assignments WHERE id=?",
                                                                              account["assignment"]),
                     i.rows("SELECT name FROM person_names WHERE person=?", who)), ([("First name",)], [("Renamed account", 1)], []))
    known = "every name the account was heard under is on record, and the person is a member of the group it names"
    ctx.equal(known, ({name for name, in i.rows("SELECT name FROM qq_social_names WHERE account=? AND name<>''", account["account"])},
                      i.rows("SELECT count(*) FROM memory_group_relations WHERE person=?", who),
                      i.rows("SELECT name FROM contact_spaces WHERE space_key=?", GROUP)),
              ({"First name", "Renamed account", "Event card"}, [(1,)], [("Event group title",)]))
    message = "the first message keeps its person and the names it came with"
    ctx.equal(message, (original[1], i.rows("SELECT json_extract(envelope,'$.sender.nickname'),json_extract(envelope,'$.sender.card')"
                                            " FROM events WHERE id=?", original[0])), (who, [("First name", "Event card")]))
    ctx.witness(OBSERVED + "test_first_message_fills_empty_person_name_without_following_platform_renames", kept, known, message)

    def stored():
        return [i.rows(sql) for sql in (
            "SELECT * FROM persons ORDER BY id", "SELECT * FROM assignments ORDER BY id", "SELECT * FROM person_names ORDER BY person,name",
            "SELECT * FROM contact_spaces ORDER BY id", "SELECT * FROM qq_social_names WHERE entry='%s'" % original[3],
            "SELECT * FROM events WHERE entry_id='%s' ORDER BY id" % original[3])]

    before = stored()
    again = i.heard({**first, "group_name": "Late title", "sender": {"nickname": "Late nickname", "card": ""}})
    same = "a redelivery under other names is the same event and changes no name of anybody or anything"
    ctx.equal(same, (again, stored()), (original, before))
    ctx.witness(OBSERVED + "test_duplicate_metadata_is_readonly_and_does_not_touch_observation", same)

    people = i.people()
    i.heard(i.packet("555", "who is this", group=700, message=[{"type": "at", "data": {"qq": "90002", "name": "Unknown"}}]))
    seen = "an account that is only named is on record under that name, as nobody's"
    ctx.equal(seen, (i.people(), i.rows("SELECT count(*) FROM accounts WHERE native='90002'"), i.stages("90002"),
                     i.rows("SELECT json_extract(m.value,'$.label'),json_extract(m.value,'$.assignment'),json_extract(m.value,'$.account')"
                            "=(SELECT id FROM accounts WHERE native='90002') FROM events e,json_each(e.mentions) m ORDER BY e.id DESC LIMIT 1")),
              (people, [(1,)], [], [("Unknown", None, 1)]))
    ctx.witness(NAMES + "test_unknown_native_mention_records_account_without_creating_person", seen)


def strangers(ctx, i):
    """What another Bot says in a group names the group, and makes nobody a person or a member."""
    people, members = i.people(), i.rows("SELECT * FROM memory_group_relations ORDER BY 1,2")
    space = json.dumps(["qq", "qq", "704"], separators=(",", ":"))

    def said(text, title):
        return i.heard(i.packet("7777", text, group=704, group_name=title, sender={"nickname": "Another Bot", "is_bot": True}))

    said("first", "Observed title")
    said("second", "")
    titled = "another Bot's message gives its group the title, which a message without one leaves alone"
    ctx.equal(titled, i.rows("SELECT name FROM contact_spaces WHERE space_key=?", space), [("Observed title",)])
    nobody = "another Bot is nobody: no person, no binding and no membership"
    ctx.equal(nobody, (i.people(), i.stages("7777"), i.rows("SELECT * FROM memory_group_relations ORDER BY 1,2"),
                       i.rows("SELECT DISTINCT e.raw_actor FROM events e JOIN accounts a ON a.id=e.account_id WHERE a.native='7777'")),
              (people, [], members, [(None,)]))
    aside = i.packet("555", "said to nobody", group=704)
    i.heard(aside)
    listens = "the group is open, and Yuki answers there only when she is addressed"
    ctx.equal(listens, [accepted for _, accepted in i.d.event(aside)], [0])
    ctx.witness(OBSERVED + "test_external_bot_title_is_local_metadata_without_a_person_or_membership", titled, nobody, listens)


def renamed(ctx, i):
    """Yuki's former account becomes a person's; a chosen name outlasts what platforms call them."""
    own = i.account("8001")["assignment"]
    i.op("account", "enabled", own, "false", i.began + MINUTE, name="Yuki's other account is paused")
    people = i.people()
    i.heard(i.packet("8001", "while it is Yuki's"))
    nobody = "a paused account of Yuki's is met as nobody"
    ctx.equal(nobody, (i.people(), i.stages("8001")), (people, [(own, None, "disabled")]))
    who, at = i.person(), i.began + 2 * MINUTE
    binding = i.op("account", "transfer", own, at, at, "--person", who, name="it is given to a person")["assignment"]
    i.heard(i.packet("8001", "as somebody", sender={"nickname": "Ordinary account"}))
    called = "once it is a person's, the person is called what the account is called, and Yuki's time with it is over"
    ctx.equal(called, (i.rows("SELECT name FROM persons WHERE id=?", who), i.stages("8001")),
              ([("Ordinary account",)], [(own, None, "ended"), (binding, who, "active")]))
    ctx.witness(IDENTITY + "test_profile_observation_of_retired_presence_requires_and_uses_person_binding", nobody, called)

    who = i.person()
    account, bot = i.account("name-test", who, "telegram", "telegram"), i.account("name-bot", None, "telegram", "telegram")

    def said(nickname):
        now = int(time.time() * 1000)
        i.op("ingress", "record", json.dumps(dict(
            source=str(uuid.uuid4()), account=account["account"], bot_stage=bot["assignment"], occurred=now, observed=now, kind="message",
            sender=dict(nickname=nickname), segments=[dict(type="text", text="hello")])), name="a Telegram message is recorded")

    said("First")
    said("Platform rename")
    first = "the first name stays the person's while Telegram renames the account"
    ctx.equal(first, i.rows("SELECT name FROM persons WHERE id=?", who), [("First",)])
    i.op("control", "write", "person.rename", json.dumps(dict(id=who, display_name="Chosen", request_id=str(uuid.uuid4()))),
         name="the person is renamed")
    i.op("account", "enabled", account["assignment"], "false", int(time.time() * 1000) + 1, name="the binding is paused")
    chosen = "a chosen name stays with the person, the name before it still finds them, and the account keeps its own"
    ctx.equal(chosen, (i.rows("SELECT name FROM persons WHERE id=?", who), i.rows("SELECT name FROM person_names WHERE person=?", who),
                       i.rows("SELECT display_name FROM assignments WHERE id=?", account["assignment"])),
              ([("Chosen",)], [("First",)], [("Platform rename",)]))
    ctx.witness(IDENTITY + "test_initial_name_is_person_owned_and_rename_survives_platform_observation", first, chosen)


def hands(ctx, i):
    """An account that changed hands: late messages are whoever's it was, unproven ones nobody's."""
    source, target, old, new = i.twice("92001")
    late = i.packet("92001", "said in the first person's time", at=i.began + 5 * MINUTE)
    event = i.heard(late)
    theirs = "a message from the first person's time is theirs, under their binding, though it is the first ever heard of them"
    ctx.equal(theirs, (event[1:3], i.rows("SELECT actor_stage,scope FROM entries WHERE id=?", event[3])),
              ((source, old), [(old, "private")]))
    apart = "it opens no conversation of the account's present owner, who stays who they are"
    ctx.equal(apart, (i.rows("SELECT count(*) FROM entries WHERE actor_stage=?", new), i.stages("92001")),
              ([(0,)], [(old, source, "ended"), (new, target, "active")]))
    once = "the same message again is the same event"
    ctx.equal(once, i.heard(late), event)
    ctx.witness(HISTORY + "test_first_late_event_uses_original_person_and_stage_without_new_owner_entry", theirs, apart, once)


def unproven(ctx, i):
    """What nobody is proven to have said is the account's own: before anybody is known to have had it, or in a time
    whose end or whose successor's beginning was never written down."""
    unknown_end = "UPDATE assignments SET end_unproven=1 WHERE id=?"
    for native, case, at, unknown in (
            ("92002", "before_first_seen", i.began - MINUTE, ()),
            ("92006", "unknown_end", i.began + 5 * MINUTE, ((unknown_end, 0),)),
            ("92007", "unknown_current_start", i.began + 5 * MINUTE,
             ((unknown_end, 0), ("UPDATE assignments SET started_at=NULL WHERE id=?", 1)))):
        also = "" if case == "before_first_seen" else ": " + case
        source, target, old, new = i.twice(native)
        with closing(sqlite3.connect(i.d.svc.data / "core.sqlite", timeout=10)) as db:
            for sql, stage in unknown:
                db.execute(sql, ((old, new)[stage],))
            db.commit()
        early = i.packet(native, "original account fact", at=at)
        event = i.heard(early)
        account = i.rows("SELECT id FROM accounts WHERE native=?", native)[0][0]
        fact = "a message from before anybody is known to have had the account is the account's and in no conversation" + also
        ctx.equal(fact, event[1:], (None, None, None, account))
        stored = i.rows("SELECT envelope FROM events WHERE id=?", event[0])[0][0]
        other = "different payload under the old native ID"
        forged = {**json.loads(stored), "text": other, "segments": [dict(type="text", text=other)]}
        i.d.svc.command("operator", "ingress", "record", json.dumps(forged), accepted=False,
                        name="another text under its ID is refused" + also)
        stays = "the same message again is the same event, and another text under its ID changes nothing" + also
        ctx.equal(stays, (i.heard(early), i.rows("SELECT envelope FROM events WHERE id=?", event[0])), (event, [(stored,)]))
        none = "neither of the two people got a conversation from it" + also
        ctx.equal(none, (i.rows("SELECT count(*) FROM entries WHERE actor_stage IN(?,?)", old, new), i.stages(native)[1][1]),
                  ([(0,)], target))
        ctx.witness(HISTORY + "test_unproved_private_author_is_one_account_fact_and_payload_conflict_stays_conflict[%s]" % case,
                    fact, stays, none)


def ends(ctx, i):
    """After an account's last person ended or was forgotten, whoever speaks from it is somebody new."""
    source, target, old, new = i.twice("92003")
    i.op("account", "end", new, i.began + 20 * MINUTE, name="the account is nobody's")
    event = i.heard(i.packet("92003", "after every known end"))
    stages = i.stages("92003")
    fresh = "a message after an account's last known end is somebody new's, under a binding of their own"
    ctx.equal(fresh, (event[1] in (source, target, None), event[2] in (old, new, None), stages[:2], stages[2]),
              (False, False, [(old, source, "ended"), (new, target, "ended")], (event[2], event[1], "active")))
    ctx.witness(HISTORY + "test_known_ended_stage_does_not_permanently_block_a_new_normal_person", fresh)

    source, target, old, new = i.twice("92004")
    i.op("account", "enabled", new, "false", i.began + 20 * MINUTE, name="the binding is paused")
    people = i.people()
    dropped = "a message of a paused account is dropped, and the account stays its person's"
    ctx.equal(dropped, (i.heard(i.packet("92004", "while it is paused")), i.people(), i.stages("92004")[1]),
              (None, people, (new, target, "disabled")))
    ctx.witness(HISTORY + "test_current_disabled_stage_does_not_create_another_owner", dropped)

    hello = i.packet("92005", "before the forget", sender={"nickname": "Leaving"})
    before = i.heard(hello)
    i.op("person", "set-admin", before[1], "true", name="the person is made a superuser")
    i.op("privacy", "forget", "met-again", before[1], name="the person is forgotten")
    left = i.packet("92005", "sent before the forget, heard after it", at=hello["time"] * 1000)
    lost = i.heard(left)
    # QQ tells whole seconds: the next one is after the forget.
    time.sleep(1.1)
    after = i.heard(i.packet("92005", "after the forget", sender={"nickname": "Newcomer"}))
    new = "an account of somebody forgotten is met again as a new person who is no superuser"
    ctx.equal(new, (after[1] in (before[1], None), i.rows("SELECT name,admin,enabled,current_root FROM persons WHERE id=?", after[1])),
              (False, [("Newcomer", 0, 1, None)]))
    ctx.witness(AUTHORITY + "test_forget_then_same_account_is_new_unprivileged_person", new)
    ctx.equal("nothing the forgotten person sent is stored, and nothing new is tied to them",
              (lost, after[2] == before[2], after[3] == before[3], i.rows("SELECT name,admin,enabled FROM persons WHERE id=?", before[1])),
              (None, False, False, [("", 0, 0)]))


def bot_again(ctx, i):
    """Yuki's own number was a person's for a moment; what it heard before is not heard again."""
    d, sent = i.d, i.packet("555", "heard before the Bot changed")
    d.until(lambda: not d.state()[1]["connected"])
    with closing(d.connect()) as i.peer:
        prove(i.peer, "100")
        event = i.heard(sent)
    before = i.stages("100")
    now = int(time.time() * 1000)
    lent = i.op("account", "transfer", before[0][0], now, now, "--person", i.person("Borrower"), name="Yuki's number is a person's")
    back = i.op("account", "transfer", lent["assignment"], now + 1, now + 1, name="it is Yuki's again")["assignment"]
    return sent, event, back


def heard_again(ctx, i, sent, event, back):
    with closing(i.d.connect()) as i.peer:
        prove(i.peer, "100")
        same = "a message heard before Yuki's number changed hands is the same event when it comes again"
        ctx.equal(same, (i.heard(sent), i.stages("100")[-1]), (event, (back, None, "active")))
        kept = "it keeps the binding of Yuki's that heard it, and only the account is the same"
        ctx.equal(kept, i.rows("SELECT e.bot_stage=?,h.account_id=n.account_id FROM events e JOIN assignments h ON h.id=e.bot_stage"
                               " JOIN assignments n ON n.id=? WHERE e.id=?", back, back, event[0]), [(0, 1)])
        ctx.witness(HISTORY + "test_yuki_role_replacement_deduplicates_by_stable_receiver_account", same, kept)


def places(ctx, i):
    """Where a merged person is written to of Yuki's own accord, by whether her account is connected and who is paused."""
    d = i.d

    def somebody(native, name):
        """A person with a private conversation: who they are, their binding and the conversation."""
        who = i.person(name)
        binding = i.account(native, who)["assignment"]
        return who, binding, i.heard(i.packet(native, "hello"))[3]

    def written_to(person):
        return i.rows("SELECT r.entry,r.enabled,v.revision FROM proactive_routes r JOIN proactive_versions v"
                      " ON v.person=r.person WHERE r.person=?", person)

    def route(person, *entry):
        i.op("main", "proactive-route", person, *entry, name="where a person is written to is set")

    def merge(source, target):
        i.op("person", "merge", source, target, name="two people are merged")

    def types(native, line):
        """What a paused person's typed command is answered."""
        i.peer.send(i.packet(native, line))
        while True:
            frame = expect(i.peer, "send_private_msg")
            ack(i.peer, frame, {"message_id": 1})
            said = plain_text(frame["params"]["message"])
            # Yuki may still be answering what somebody said before: that there is no model here.
            if str(frame["params"]["user_id"]) == native and said in (MERGED, UNUSABLE):
                return said

    d.until(lambda: not d.state()[1]["connected"])
    with closing(d.connect()) as i.peer:
        prove(i.peer, "100")
        d.until(lambda: d.state()[1]["online"])
        (a, _, at_a), (b, _, at_b) = (somebody(native, name) for native, name in (("93001", "Has a place"), ("93002", "Has none")))
        route(a, at_a)
        for number, state in enumerate(("paused", "missing", "disabled_binding")):
            case = "claim-%s-False" % state
            mine, theirs = str(93011 + 10 * number), str(93012 + 10 * number)
            source, _, source_entry = somebody(mine, "Paused, " + state)
            target, binding, target_entry = somebody(theirs, "Of the code, " + state)
            route(source, source_entry)
            if state != "missing":
                route(target, target_entry)
            if state == "paused":
                route(target)
            if state == "disabled_binding":
                i.op("account", "enabled", binding, "false", int(time.time() * 1000), name="a binding is paused")
            i.op("person", "set-enabled", source, "false", name="a person is paused")
            before = written_to(target)
            code = i.op("personal", "issue", target, str(uuid.uuid4()), "chat", name="a code is issued")["code"]
            said = types(mine, "/ai link " + code)
            root = i.op("person", "get", source, name="a person is read")["root"]
            whole = "the two people are one: " + case
            ctx.equal(whole, (said, root), (MERGED, target))
            expected = before if state == "paused" else []
            place = "the person is written to at their own place, else at the one that works, else nowhere: " + case
            ctx.equal(place, (written_to(target), written_to(source)), (expected, []))
            again = types(mine, "/ai link " + code)
            once = "the same request again changes nothing: " + case
            ctx.equal(once, (again, written_to(target)), (UNUSABLE, expected))
            ctx.witness(ROUTES + "test_merge_keeps_live_target_or_inherits_only_available_source[%s]" % case, whole, place, once)
    d.until(lambda: not i.rows("SELECT stage FROM qq_connections"))
    merge(a, b)
    nowhere = "without a connection of Yuki's the merged person's place is not taken over"
    ctx.equal(nowhere, (written_to(a), written_to(b)), ([], []))
    with closing(d.connect()) as i.peer:
        prove(i.peer, "100")
        d.until(lambda: i.rows("SELECT stage FROM qq_connections"))
        route(b, at_a)
        original = [row[:2] for row in written_to(b)]
        route(b, at_b)
        own = written_to(b)
        merge(i.person("Without an account"), b)
        accepted = "the current person may be written to at the merged person's own binding, and be moved to theirs"
        ctx.equal(accepted, (original, [row[:2] for row in own]), ([(at_a, 1)], [(at_b, 1)]))
        stays = "another merge leaves the place they have"
        ctx.equal(stays, written_to(b), own)
    ctx.witness(IDENTITY + "test_route_trigger_accepts_root_to_original_binding_and_keeps_target_route", nowhere, accepted, stays)


def registered(ctx, i):
    """Yuki's number is taken off the books and registered anew while its connection stays."""
    d = i.d

    def control(kind, method, **body):
        if kind == "write":
            body.setdefault("request_id", str(uuid.uuid4()))
        return i.op("control", kind, method, json.dumps(body), name="control " + method)

    def view(stage):
        return control("read", "presence.get", id=stage)

    def passed():
        """Everything sent before this is dealt with: the gateway reads in order."""
        for online in (False, True):
            i.peer.send({"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 100,
                         "status": {"online": online, "good": online}, "interval": 30000})
            d.until(lambda: d.state()[1]["online"] == online)

    def register():
        request = dict(platform="qq", external_account_id="100", expected_revision=0, request_id=str(uuid.uuid4()))
        return request, control("write", "presence.register", **request)

    def off(stage):
        ended = control("write", "presence.unregister", id=stage, expected_revision=view(stage)["revision"])
        lost = i.packet("555", "nobody of Yuki's hears this")
        i.peer.send(lost)
        passed()
        return ended["effective_state"]["status"], i.event(lost)

    def speaks():
        """The binding of Yuki's that hears the next message."""
        # The gateway learns of a registration right after it: what comes sooner is not heard.
        def heard():
            packet = i.packet("555", "who hears this")
            i.peer.send(packet)
            passed()
            return i.rows("SELECT bot_stage FROM events WHERE source_key=?", str(packet["message_id"]))
        return d.until(heard)[0][0]

    original = i.stages("100")[-1][0]
    with closing(d.connect()) as i.peer:
        prove(i.peer, "100")
        d.until(lambda: d.state()[1]["online"])
        gone = off(original)
        request, first = register()
        first_heard = speaks()
        paused = control("write", "presence.state", id=first["resource_id"], enabled=False, expected_revision=first["revision"])
        lost = i.packet("555", "said while Yuki's number is paused")
        i.peer.send(lost)
        passed()
        stopped = (view(first["resource_id"])["status"], i.event(lost), i.stages("100")[-1][0] == first["resource_id"])
        control("write", "presence.state", id=first["resource_id"], enabled=True, expected_revision=paused["revision"])
        again = off(first["resource_id"])
        _, second = register()
        second_heard = speaks()
        replay = control("write", "presence.register", **request)
        after = speaks()
        live = "registered anew, Yuki's number hears over the connection it already has, as the new binding"
        ctx.equal(live, (first_heard, second_heard, d.state()[1]["connected"], len({original, first_heard, second_heard})),
                  (first["resource_id"], second["resource_id"], True, 3))
        silent = "taken off the books it hears nothing, and stays connected"
        ctx.equal(silent, (gone, again), (("ended", None),) * 2)
        kept = "the first registration sent again gets its old answer and moves nothing"
        ctx.equal(kept, (replay, after), (first, second["resource_id"]))
        ctx.witness(LIFECYCLE + "test_explicit_register_refreshes_live_pin_and_old_replay_does_not_repin", live, silent, kept)
        pause = "a paused number of Yuki's hears nothing and is not registered anew by its connection"
        ctx.equal(pause, stopped, ("disabled", None, True))
        old, new = view(first["resource_id"]), view(second["resource_id"])
        books = "the ended binding keeps its dates beside the new one of the same account"
        ctx.equal(books, (old["status"], old["ended_at"] is not None, new["status"], new["ended_at"], old["account_id"] == new["account_id"]),
                  ("ended", True, "active", None, True))
    control("write", "presence.state", id=second["resource_id"], enabled=False, expected_revision=second["revision"])
    clash = i.d.svc.command("operator", "control", "write", "binding.attach", json.dumps(dict(
        id=i.person("Claims Yuki's number"), platform="qq", external_account_id="100", expected_revision=1,
        request_id=str(uuid.uuid4()))), accepted=False, name="a person cannot be given Yuki's paused number")
    taken = "a paused number is still Yuki's: nobody can be given it as theirs"
    ctx.equal(taken, ("binding_ambiguous" in clash, i.stages("100")[-1]), (True, (second["resource_id"], None, "disabled")))
    control("write", "presence.unregister", id=second["resource_id"], expected_revision=view(second["resource_id"])["revision"])
    d.until(lambda: not d.state()[1]["connected"])
    before = i.stages("100")
    with closing(d.connect()) as i.peer:
        prove(i.peer, "100")
        d.until(lambda: d.state()[1]["connected"])
        lost = i.packet("555", "said to a number that was taken off the books")
        i.peer.send(lost)
        passed()
        refused = "a new connection does not register a number that was taken off the books, and hears nothing as it"
        ctx.equal(refused, (i.event(lost), i.stages("100"), before[-1][2]), (None, before, "ended"))
    ctx.witness(LIFECYCLE + "test_pause_unbind_reuse_and_explicit_registration_are_distinct", pause, kept, books, taken, refused)


def run(ctx):
    d = Deployment(ctx, "person-ingress", ENABLED_GROUPS="700,704")
    i = Ingress(ctx, d)
    with d.running():
        with closing(d.connect()) as i.peer:
            prove(i.peer, "100")
            d.until(lambda: d.state()[1]["online"])
            i.heard(i.packet("555", "somebody is here"))
            for scene in (names, strangers, renamed, hands, unproven, ends):
                scene(ctx, i)
        places(ctx, i)
        sent, event, back = bot_again(ctx, i)
    with d.running():
        heard_again(ctx, i, sent, event, back)
        registered(ctx, i)
