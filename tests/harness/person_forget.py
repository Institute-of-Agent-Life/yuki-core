"""One person's private conversations on four accounts, and what a forget takes when an account had two owners, as the
original's own tests have it."""
import json
import os
import time
from contextlib import closing

from tests.harness.adopted_bot import KEY, PATH, prove
from tests.harness.compact import Owner, reply
from tests.harness.person_claims import key
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

PRIVATE = "tests/unit/test_private_binding_conversations.py::"
OWNERSHIP = "tests/unit/test_binding_ownership_privacy.py::"
MARKER = "[已删除用户]"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))


def begun(app, account, text):
    """A Work this account begins in private."""
    mine, app.o.user = app.o.user, account
    try:
        return app.work(text)[0]
    finally:
        app.o.user = mine


class Four:
    """Somebody with two QQ accounts, a Telegram account and an App: a message in each, and a Work in the second."""

    def __init__(self, app, number):
        o, self.who = app.o, app.person("Four accounts")
        self.first, self.second = (app.account("74%d0%d" % (number, n), self.who) for n in range(2))
        telegram = app.account("74%d00" % number, self.who, "telegram", "telegram")
        bot = app.account("74%d99" % number, None, "telegram", "telegram")
        heard = []
        for index, account in enumerate((self.first, self.second)):
            mine, o.user = o.user, account
            event = o.human("private-%d" % index)
            o.user = mine
            heard.append((event, *self.shown(app, event)))
        event = app.hears(telegram, bot, "private-2", accept=False)["event"]
        heard.append((event, None))
        device, _ = app.pair(self.who)
        event = app.says(device, "private-3")[1]["event_id"]
        heard.append((event, *self.shown(app, event)))
        self.events = [event for event, _ in heard]
        self.prompts = [body for _, body in heard]
        self.entries = [o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0] for event in self.events]
        self.work = begun(app, self.second, "keep")

    @staticmethod
    def shown(app, event):
        body, answer = app.o.wire(app.model)
        reply(answer, "NO_REPLY")
        app.o.finished(event)
        return [json.dumps(body["messages"], ensure_ascii=False)]


def conversations(ctx, app):
    """Each account of a person has its own conversation; a new session in one touches no other."""
    o, four = app.o, Four(app, 1)
    bound = o.rows("SELECT e.raw_actor,a.native FROM events e JOIN entries d ON d.id=e.entry_id JOIN assignments s ON s.id=d.actor_stage"
                   " JOIN accounts a ON a.id=s.account_id WHERE e.id IN(%s) AND s.id=e.actor_stage ORDER BY e.id"
                   % ",".join(map(str, four.events)))
    apart = "messages from a person's four accounts are theirs, in four conversations, each its account's"
    ctx.equal(apart, (len(set(four.entries)), {who for who, _ in bound}, len({native for _, native in bound})), (4, {four.who}, 4))
    own = "a turn is shown the messages of its own conversation only"
    ctx.equal(own, [[text for text in ("private-0", "private-1", "private-2", "private-3") if text in body]
                    for body in four.prompts if body], [["private-0"], ["private-1"], ["private-3"]])
    work = o.rows("SELECT * FROM work_nodes WHERE id=?", four.work)
    mine, o.user = o.user, four.first
    reset = o.human("/ai new")
    o.user = mine
    o.until(lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", reset))
    fresh = "a new session in the first conversation starts there alone, and the Work of the second is as it was"
    ctx.equal(fresh, ([o.rows("SELECT coalesce((SELECT generation FROM main_windows WHERE conversation=?),1)", entry)[0][0]
                       for entry in four.entries], o.rows("SELECT * FROM work_nodes WHERE id=?", four.work)), ([2, 1, 1, 1], work))
    ctx.witness(PRIVATE + "test_four_bindings_keep_identity_but_separate_prompts_and_generation", apart, own, fresh)


def erased(ctx, app):
    """A forget ends every one of them, the one behind a paused account too."""
    o, four = app.o, Four(app, 2)
    o.op("account", "enabled", four.second["assignment"], "false", 1_000_000, name="the second account is paused")
    o.op("privacy", "forget", "four-accounts", four.who, name="the person is forgotten")
    work = "the Work of a paused account goes with its person"
    ctx.equal(work, o.rows("SELECT goal,note,summary,status FROM work_nodes WHERE id=?", four.work), [(None, None, None, "cancelled")])
    listed = ",".join("'%s'" % entry for entry in four.entries)
    gone = "all four conversations are closed and nothing said in them is left"
    ctx.equal(gone, (o.rows("SELECT count(*) FROM entries WHERE id IN(%s) AND closed_at IS NOT NULL" % listed),
                     o.rows("SELECT count(*) FROM events WHERE entry_id IN(%s) AND envelope<>'{}'" % listed)), ([(4,)], [(0,)]))
    ctx.witness(PRIVATE + "test_person_erasure_removes_all_private_binding_conversations", work, gone)


def exchanged(ctx, app, peer=None):
    """An account changed hands and one of its owners is forgotten: only that owner's own time with it is erased. It is
    the first owner, or with a gateway the second one, and whoever speaks from the account next is a third."""
    o, before, since = app.o, app.person("First owner"), app.person("Second owner")
    later = peer is not None
    number, case, begin = ("1011", ": the second owner goes", 100 * o.seq) if later else ("1001", "", 0)
    account, witness = app.account(number, before), app.account(number + "3", app.person("Bystander"))
    app.account(number + "2", since)

    def said(who, at, words, group=False):
        """A message naming the number, as a mention and in plain text."""
        shown = "[提及%s]" % number
        text = shown + " " + words
        frame = dict(source="F-" + key(), account=who["account"], bot_stage=o.bot["assignment"], occurred=begin + at,
                     observed=begin + at, kind="message",
                     text=text, segments=[dict(type="mention", account=account["account"], native=number, label=number,
                                               span=dict(segment=0, start=0, end=len(shown))), dict(type="text", text=" " + words)])
        if group:
            frame["space"] = GROUP
        return o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), name="a message is recorded")["event"]

    def text(event):
        return json.loads(o.rows("SELECT envelope FROM events WHERE id=?", event)[0][0]).get("text")

    def stored():
        return [o.rows("SELECT * FROM events WHERE id=?", survivor), o.rows("SELECT * FROM work_nodes WHERE id=?", work)]

    sources = [said(account, at, "old owner") for at in (100, 200)]
    old_mention = said(witness, 300, "old period mentions " + number, True)
    old_device, _ = app.pair(before)
    if later:
        o.seq = begin // 100 + 3
        work = begun(app, account, "keep original owner")
    given = o.op("account", "transfer", account["assignment"], begin + 450, begin + 450, "--person", since,
                 name="the account changes hands")
    current = said(account, 500, "current owner " + number)
    current_mention = said(witness, 600, "current period mentions " + number, True)
    device, _ = app.pair(since)
    o.seq = max(o.seq, begin // 100 + 7)
    if not later:
        work = begun(app, dict(account, assignment=given["assignment"]), "keep original owner")
    survivor = sources[0] if later else current
    kept = stored()
    kind, other = ("second", "first") if later else ("first", "second")
    o.op("privacy", "forget", kind + "-owner", since if later else before, name="the %s owner is forgotten" % kind)
    survives = "the %s owner's message and Work are as they were" % other + case
    ctx.equal(survives, stored(), kept)
    own = "of the messages from the account only the %s owner's are erased" % kind + case
    ctx.equal(own, [text(event) for event in (*sources, current)],
              ["[提及1011] old owner"] * 2 + [None] if later else [None, None, "[提及1001] current owner 1001"])
    named = ("what named the number while it was the %s owner's names nobody, and what named the %s owner stays" % (kind, other)
             + case)
    ctx.equal(named, (text(old_mention), text(current_mention)),
              ("[提及1011] old period mentions 1011", "[提及%s] current period mentions %s" % (MARKER, MARKER)) if later else
              ("[提及%s] old period mentions %s" % (MARKER, MARKER), "[提及1001] current period mentions 1001"))
    bound = "the account is nobody's" + case if later else "the account is still the second owner's"
    ctx.equal(bound, app.bound(number), [(account["assignment"], before, "ended"),
                                         (given["assignment"], since, "ended" if later else "active")])
    devices = "the %s owner's device goes on and the %s one's is refused" % (other, kind) + case
    alive, refused, who = (old_device, device, before) if later else (device, old_device, since)
    ctx.equal(devices, (app.ok("/client/v1/me", alive)["person_id"], app.http("/client/v1/me", refused)[0]), (who, 401))
    shown = [survives, own, named, bound, devices]
    if later:
        # QQ tells whole seconds: the next one is after the forget.
        time.sleep(1.1)
        peer.send({"post_type": "message", "self_id": 100, "message_type": "private", "user_id": int(number),
                   "message_id": 61001, "time": int(time.time()), "sender": {"nickname": "Third"},
                   "message": [{"type": "text", "data": {"text": "third owner"}}]})
        body, answer = o.wire(app.model)
        event, third, stage, entry = o.rows("SELECT id,raw_actor,actor_stage,entry_id FROM events WHERE source_key='61001'")[0]
        fresh = "whoever speaks from the account next is somebody new, whose binding begins with that message" + case
        ctx.equal(fresh, (third in (before, since, None), app.bound(number)[2:],
                          o.rows("SELECT s.started_at>=(SELECT max(ended_at) FROM assignments WHERE account_id=s.account_id AND id<>s.id)"
                                 " FROM assignments s WHERE s.id=?", stage)), (False, [(stage, third, "active")], [(1,)]))
        alone = "they are answered from their own conversation, which holds their message alone" + case
        ctx.equal(alone, (json.dumps(body, ensure_ascii=False).count("old owner"), "third owner" in json.dumps(body),
                          o.rows("SELECT id FROM events WHERE entry_id=?", entry)), (0, True, [(event,)]))
        reply(answer, text="ok")
        o.finished(event)
        o.op("privacy", "forget", "exchanged-third", third, name="the third owner is forgotten")
        still = "forgetting the third owner too leaves the first one's message and Work" + case
        ctx.equal(still, stored(), kept)
        shown += [fresh, alone, still]
    ctx.witness(OWNERSHIP + "test_transfer_erases_only_selected_person_and_source_period[%s]" % later, *shown)


def run(ctx, make):
    """`make` gives the App of an owner and a model."""
    o = Owner(ctx, "person-forget", 72)
    with Recorder() as model:
        o.config(model, binding=False)
        app = make(ctx, o, model)
        with o.svc.running():
            for scene in (exchanged, conversations, erased):
                scene(ctx, app)
        # Its one QQ Bot is the gateway's from here on, which meets whoever speaks.
        with o.svc.running(environment={**os.environ, "ONEBOT_ACCESS_TOKEN": KEY, "ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS": "0"}), \
                closing(Peer(o.svc.address, "100", KEY, path=PATH)) as peer:
            prove(peer, "100")
            exchanged(ctx, app, peer)
