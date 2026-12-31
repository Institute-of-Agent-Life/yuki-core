"""A plugin's notification to a person: told once in their App whatever stops in between, and to nobody who may not have it."""
import base64
import hashlib
import importlib.util
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.harness.crash import kill_writer
from tests.harness.permanent_history import fixture
from tests.harness.person_claims import key
from tests.harness.person_plugin import Plugin
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

LOCAL = "tests/unit/test_notification_local_delivery.py::"
RECEIPTS = "tests/integration/test_person_execution_receipts.py::"
SOURCES = "tests/unit/test_notification_preparation_sources.py::"
RECIPIENTS = "tests/unit/test_current_person_recipients.py::"
SECRET = "fixture-person-notices"
ROOM = json.dumps(["telegram", "letters.fixture", "-10076"], separators=(",", ":"))
STATE = "SELECT state FROM notification_deliveries WHERE publication=? ORDER BY ordinal"
SAID = "SELECT count(*) FROM social_outbound o JOIN notification_deliveries d ON d.execution=o.namespace AND d.operation=o.child WHERE d.publication=?"


def sent(peer):
    """The next private message on its way to QQ; whatever else is asked of QQ meanwhile is answered with nothing."""
    while True:
        frame = peer.receive()
        if frame["action"] == "send_private_msg":
            return frame
        peer.send(dict(echo=frame.get("echo"), status="ok", retcode=0, data={}))


class Notices(Plugin):
    """The plugin, and the people it may write to: one in their App, the others in QQ."""

    def __init__(self, ctx, app, picture):
        super().__init__(ctx, app.o, "notices.fixture")
        self.app, self.picture = app, picture
        self.reader = app.person("Reader")
        self.device, me = app.pair(self.reader)
        event = app.says(self.device, "hello")[1]["event_id"]
        app.answered(event)
        self.home, = (entry for entry, in self.o.rows("SELECT entry_id FROM events WHERE id=?", event))
        self.known = {name: self.person(name, 76001 + number) for number, name in enumerate(("Leaving", "Pausing", "Joining"))}
        self.other = app.person("Next owner")
        targets = [self.home, *(entry for _, _, entry in self.known.values())]
        self.declare(
            grants=["notification.publish", "forget.owner", "tool.call", "media.publish"],
            tools=[dict(name="make_notice", description="Create a picture to send", cacheable=False, parallel_read=False,
                        code_direct=False, schema=dict(type="object", properties={}, additionalProperties=False))],
            notifications=dict(agent=False, targets={entry: self.o.rows("SELECT bot_stage FROM entries WHERE id=?", entry)[0][0]
                                                     for entry in targets}))

        self.letters = Plugin(ctx, app.o, "letters.fixture")
        bot = app.account("76100", None, "telegram", "letters.fixture")
        self.far = {}
        for number, (name, space) in enumerate((("in private", None), ("only in a group", ROOM))):
            who = app.person("Heard " + name)
            account = app.account("7611%d" % number, who, "telegram", "letters.fixture")
            event = app.hears(account, bot, "hello", accept=False, **(dict(space=space) if space else {}))["event"]
            self.far[name] = account, None if space else self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
        self.carrier = bot["assignment"]
        self.letters.declare(peer="host", platform="telegram", bot_stage=self.carrier, grants=["gateway.send"])

    def person(self, name, native):
        who = self.app.person(name)
        account = self.app.account(str(native), who)
        event = self.app.hears(account, self.o.bot, "hello", accept=False)["event"]
        return who, account, self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]

    def drawn(self, say):
        """A picture the plugin makes in the conversation in which `say` asks for it."""
        self.calls()
        event = say()
        reply(self.o.wire(self.app.model)[1], calls=[call("make", "make_notice", {})])
        handle = self.called()
        made = self.ask("media.publish", handle=handle, key="picture", filename="red.png", kind="image", mime="image/png",
                        digest=hashlib.sha256(self.picture).hexdigest(), size=len(self.picture), offset=0,
                        bytes=base64.b64encode(self.picture).decode())["artifact_id"]
        self.finish(handle, artifact=made)
        self.app.answered(event)
        return made

    def notice(self, who, entry, **more):
        return dict(event_key=key(), event_type="fixture", external_source="fixture", summary="notification",
                    occurred_at="2026-11-05T09:00:00Z", target=dict(target_type="private", target_id=who, conversation_id=entry), **more)

    def states(self, publication):
        return [state for state, in self.o.rows(STATE, publication)]

    def refusals(self, publication):
        return self.o.rows("SELECT error_category,attempts FROM notification_outbox_control WHERE publication=? ORDER BY ordinal",
                           publication)

    def shown(self, publication):
        """What the App shows of it."""
        events = {event for event, in self.o.rows(
            "SELECT p.event FROM personal_live_deliveries p JOIN notification_deliveries d ON d.execution=p.namespace AND d.operation=p.child"
            " WHERE d.publication=?", publication)}
        items = self.app.ok("/client/v1/conversations/%s/events?limit=100" % self.home, self.device)["items"]
        return [item for item in items if item["event_id"] in events]


def told(ctx, n, picture):
    """In the App it is there at once, as text or as a file of the conversation, and once."""
    app, o, digest = n.app, n.o, hashlib.sha256(n.picture).hexdigest()
    for media, more in ((False, dict(text="hello")), (True, dict(media_handles=[picture]))):
        notice, case = n.notice(n.reader, n.home, **more), "a picture" if media else "text"
        publication = n.ask("notification.publish", **notice)["notification_id"]
        o.until(lambda: n.states(publication) == ["confirmed"])
        again = n.ask("notification.publish", **notice)
        item, = n.shown(publication)
        once = "a notification is told in the App once, by Yuki and with no message ID of a platform: " + case
        ctx.equal(once, (again["deduplicated"], o.rows(SAID, publication), item["direction"], item["conversation_id"],
                         o.rows("SELECT count(*) FROM event_locators WHERE event_id=?", item["event_id"]), o.rows(
                             "SELECT count(*) FROM social_plans p JOIN notification_deliveries d ON d.execution=p.namespace WHERE d.publication=?",
                             publication)), (True, [(1,)], "outbound", n.home, [(0,)], [(0,)]))
        shown = "the App shows what it is: " + case
        if media:
            part, = item["attachments"]
            files = app.ok("/client/v1/artifacts", n.device)["items"]
            path = "/client/v1/artifacts/%s?version=" % part["artifact_id"]
            ctx.equal(shown, (part["mime_type"], part["size"], part["version"], files[0]["artifact_id"], app.http(path + digest, n.device),
                              app.http(path + "0" * 64, n.device)[0]),
                      ("image/png", len(n.picture), digest, part["artifact_id"], (200, n.picture), 404))
        else:
            ctx.equal(shown, (item["text"], item["attachments"]), ("hello", []))
        ctx.witness(LOCAL + "test_local_notification_is_visible_in_client_history_and_files[%s]" % media, once, shown)


def letters(ctx, n):
    """From the App Yuki writes to somebody on a platform that a plugin carries, whether or not they have a private conversation with
    her there: it stands in their conversation, by that platform's Bot, with whose turn it was."""
    app, o = n.app, n.o
    o.until(lambda: o.rows("SELECT 1 FROM host_installations WHERE plugin=? AND online", n.letters.name))
    for case, (account, entry) in n.far.items():
        event = app.says(n.device, "write to somebody heard " + case)[1]["event_id"]
        reply(o.wire(app.model)[1], calls=[call("write", "send", dict(target=dict(binding_id=account["assignment"]), text="a letter"))])
        body, answer = o.wire(app.model)
        value = json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == "write"))
        there, = o.rows("SELECT id FROM entries WHERE actor_stage=? AND scope='private' AND closed_at IS NULL", account["assignment"])
        wire = json.loads((n.letters.folder / "deliveries.jsonl").read_text(encoding="utf-8").splitlines()[-1])["arguments"]
        ctx.equal("a letter from the App goes to the conversation the binding means: " + case,
                  (outcome.settled(o, "write", value), entry in (None, there[0]), wire["route"]["entry"], wire["part"]["text"]),
                  ("confirmed", True, there[0], "a letter"))
        kept = o.rows("SELECT p.entry,p.stage,p.original_actor,p.locator LIKE 'native-%' FROM personal_live_deliveries p"
                      " JOIN executions x ON x.id=p.namespace WHERE x.source=?", event)
        ctx.equal("the letter is kept once, in that conversation and with who it was written for: " + case, kept,
                  [(there[0], n.carrier, n.reader, 1)])
        app.answered(event, answer)


def ended(ctx, n, peer):
    """While the picture of a notification is on its way to QQ, its reader changes: whether the text follows is judged by who they are now."""
    app, o = n.app, n.o

    def leaves(name):
        moved = int(time.time() * 1000)
        o.op("account", "transfer", n.known[name][1]["assignment"], moved, moved, "--person", n.other)

    def pauses(name):
        app.enabled(n.known[name][0], False)

    def joins(name):
        app.enabled(n.known[name][0], False)
        app.merge(n.known[name][0], n.reader)

    for name, change, node, category in (
            ("Leaving", leaves, "ended_private_entry", "canonical_owner_mismatch"),
            ("Pausing", pauses, "revoked_source", "canonical_owner_disabled"), ("Joining", joins, None, None)):
        who, account, entry = n.known[name]

        def asks():
            mine, o.user = o.user, account
            event = o.human("draw me something")
            o.user = mine
            return event

        picture = n.drawn(asks)
        publication = n.ask("notification.publish", **n.notice(who, entry, media_handles=[picture], text="the text after it"))["notification_id"]
        first = sent(peer)
        change(name)
        peer.send(dict(echo=first["echo"], status="ok", retcode=0, data=dict(message_id="%d" % (9100 + len(name)))))
        if node is None:
            second = sent(peer)
            peer.send(dict(echo=second["echo"], status="ok", retcode=0, data=dict(message_id="9200")))
            o.until(lambda: n.states(publication) == ["confirmed"] * 2)
            ctx.equal("a person who was paused and merged is still written to, at the account the notification names",
                      (second["action"], second["params"]["user_id"], second["params"]["message"]),
                      ("send_private_msg", 76003,
                       [dict(type="text", data=dict(text="the text after it"))]))
            continue
        o.until(lambda: n.states(publication) == ["confirmed", "failed"])
        closed = "a part not yet begun is closed for good, with why and without an attempt: " + node
        ctx.equal(closed, (n.refusals(publication)[1], o.rows(
            "SELECT count(*) FROM social_plans p JOIN notification_deliveries d ON d.execution=p.namespace AND d.operation=p.operation_id"
            " WHERE d.publication=? AND d.ordinal=1", publication)), ((category, 0), [(0,)]))
        ctx.witness(SOURCES + "test_unprepared_notification_closes_only_its_real_unusable_source[%s]" % node, closed)


def renamed(ctx, n, peer):
    """Somebody the reader has Yuki write to turns out to be the reader, and is paused and merged, between two messages:
    the second one's receipt says who they are now, and the first can still be taken back."""
    app, o = n.app, n.o
    who, _, entry = n.person("Written to", 76011)
    there = dict(conversation_id=entry)

    def carried(name, answer, text, number):
        reply(answer, calls=[call(name, "send", dict(target=there, text=text))])
        frame = sent(peer)
        peer.send(dict(echo=frame["echo"], status="ok", retcode=0, data=dict(message_id=number)))
        body, answer = o.wire(app.model)
        return frame["params"]["user_id"], (result(body, name), whose(name), frame["params"]["message"]), answer

    def result(body, name):
        return json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == name))

    def whose(name):
        """Who the person of that conversation is now."""
        return o.rows("SELECT coalesce(w.current_root,w.id) FROM model_tool_intents i JOIN social_plans p ON p.namespace=i.execution"
                      " AND p.operation_id=i.operation_id JOIN assignments a ON a.id=p.recipient_stage JOIN persons w"
                      " ON w.id=a.original_person WHERE i.call_id=?", name)[0][0]

    event = app.says(n.device, "write to them")[1]["event_id"]
    one, first, answer = carried("before-merge", o.wire(app.model)[1], "original private text", "9401")
    app.enabled(who, False)
    app.merge(who, n.reader)
    two, second, answer = carried("after-merge", answer, "same human", "9402")
    current = "a private message to somebody merged meanwhile names in its receipt who they are now, and what they were told"
    ctx.equal(current, (one, two, first[1], second[1], second[0]["status"], sorted(second[0]), second[2]),
              (76011, 76011, who, n.reader, "succeeded", ["event_id", "operation_id", "status"],
               [dict(type="text", data=dict(text="same human"))]))
    reply(answer, calls=[call("take-back", "recall_message", dict(event_id=first[0]["event_id"]))])
    while (frame := peer.receive())["action"] != "delete_msg":
        peer.send(dict(echo=frame.get("echo"), status="ok", retcode=0, data={}))
    peer.send(dict(echo=frame["echo"], status="ok", retcode=0, data={}))
    body, answer = o.wire(app.model)
    back = "what they were told before the merge can still be taken back"
    ctx.equal(back, (result(body, "take-back")["status"], frame["params"]["message_id"]), ("succeeded", 9401))
    app.answered(event, answer)
    ctx.witness(RECIPIENTS + "test_private_send_receipt_and_recall_preserve_original_entry_after_merge", current, back)


def offline(ctx, n):
    """While QQ is away a notification waits, and that is no attempt."""
    who, _, entry = n.known["Joining"]
    publication = n.ask("notification.publish", **n.notice(who, entry, text="said while QQ was away"))["notification_id"]
    time.sleep(1.5)
    waits = "a notification waits for the Bot, with no attempt, no reason and nothing prepared"
    ctx.equal(waits, (n.states(publication), n.refusals(publication), n.o.rows(
        "SELECT count(*) FROM social_plans p JOIN notification_deliveries d ON d.execution=p.namespace WHERE d.publication=?", publication)),
              (["pending"], [(None, 0)], [(0,)]))
    ctx.witness(SOURCES + "test_offline_original_notification_stays_pending_without_a_physical_claim", waits)
    return publication


def back(ctx, n, peer, publication):
    """Once the Bot is there it is said, once."""
    first = sent(peer)
    peer.send(dict(echo=first["echo"], status="ok", retcode=0, data=dict(message_id="9001")))
    n.o.until(lambda: n.states(publication) == ["confirmed"])
    ctx.equal("what waited for the Bot is said when it is back, and only once",
              (first["params"]["message"], [frame for frame in ([] if peer.idle(1.5) else peer.held) if frame["action"] == "send_private_msg"], n.o.rows(SAID, publication), n.refusals(publication)),
              ([dict(type="text", data=dict(text="said while QQ was away"))], [], [(1,)], [(None, 1)]))


def forgotten(ctx, n, peer):
    """Somebody is forgotten while an answer to them is on its way: that it was sent, or may have been, is all that is left."""
    app, o, text = n.app, n.o, "private content of an answer"
    for number, confirmed in enumerate((True, False)):
        who = app.person("Forgotten")
        mine, o.user = o.user, app.account("7620%d" % number, who)
        event = o.human("answer me")
        o.user = mine
        entry, = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0]
        reply(o.wire(app.model)[1], calls=[call("late", "send", dict(text=text))])
        way = sent(peer)
        execution, = o.rows("SELECT id FROM executions WHERE source=?", event)[0]
        o.op("privacy", "forget", key(), who, name="a person is forgotten")
        if confirmed:
            peer.send(dict(echo=way["echo"], status="ok", retcode=0, data=dict(message_id="9301")))
        else:
            peer.close()
        state, case = "confirmed" if confirmed else "unknown", "it arrived" if confirmed else "nobody knows"
        o.until(lambda: o.rows("SELECT state FROM operations WHERE namespace=? AND target='send'", execution) == [(state,)])
        fact = "of an answer to somebody forgotten meanwhile stays what became of it: " + case
        ctx.equal(fact, (way["action"], way["params"]["user_id"], o.rows(
            "SELECT count(*) FROM social_parts WHERE namespace=?", execution)), ("send_private_msg", 76200 + number, [(1,)]))
        gone = "nothing of it is said anywhere, and its conversation is over: " + case
        ctx.equal(gone, (o.rows("SELECT count(*) FROM personal_live_deliveries WHERE entry=?", entry),
                         o.rows("SELECT count(*) FROM events WHERE instr(envelope,?)", text),
                         o.rows("SELECT count(*) FROM social_outbound WHERE instr(body,?)", text),
                         o.rows("SELECT closed_at IS NOT NULL FROM entries WHERE id=?", entry)), ([(0,)], [(0,)], [(0,)], [(1,)]))
        ctx.witness(RECEIPTS + "test_forget_during_dispatch_keeps_only_the_original_transport_fact[%s-False]" % confirmed, fact, gone)


def run(ctx, make):
    """`make` gives the App of an owner and a model."""
    spec = importlib.util.spec_from_file_location("notices_png", ctx.root / "tests/cases/CORE-038.py")
    media = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(media)
    o, environment = Owner(ctx, "person-notices", 72), {"YUKI_PERSON_NOTICES_QQ": SECRET}
    with Recorder() as model:
        o.config(model, '\n[media]\ngateway_transfer_directory=%s\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n'
                 '[[qq.bots]]\nself_id="100"\nstage="%s"\ntoken_env="YUKI_PERSON_NOTICES_QQ"\n'
                 % (json.dumps(str(o.svc.data / "media-transfer")), o.bot["assignment"]), binding=False)
        with o.svc.running(environment={**os.environ, **environment}):
            n = Notices(ctx, make(ctx, o, model), media.png(b"\xff\x00\x00"))
        with o.svc.running(environment={**os.environ, **environment}):
            n.ready()
            publication = offline(ctx, n)
        with o.svc.running(environment={**os.environ, **environment}), closing(Peer(o.svc.address, "100", SECRET)) as peer:
            n.ready()
            back(ctx, n, peer, publication)
            picture = n.drawn(lambda: n.app.says(n.device, "draw me something")[1]["event_id"])
            told(ctx, n, picture)
            letters(ctx, n)
            ended(ctx, n, peer)
            renamed(ctx, n, peer)
            forgotten(ctx, n, peer)

        def killed(phase, before=None):
            """The whole Yuki stops dead at this point of telling a notification."""
            with ThreadPoolExecutor(max_workers=1) as pool:
                done = pool.submit(kill_writer, ctx, o.svc.data, "work_delivery_crash_child", phase, environment)
                if before:
                    before()
                done.result()

        publications = "SELECT id FROM notification_publications ORDER BY event DESC LIMIT 1"
        killed("notification-before-local", lambda: n.submit(
            "notification.publish", **n.notice(n.reader, n.home, media_handles=[picture])))
        publication, = o.rows(publications)[0]
        absent = "a stop before anything is told leaves the notification to be told, and nothing said"
        ctx.equal(absent, (n.states(publication), o.rows(SAID, publication)), (["pending"], [(0,)]))

        def later(publication):
            """It is due only once Yuki is up and what it needs has changed."""
            due = int(time.time() * 1000) + 5000
            fixture(o, ("UPDATE notification_outbox_control SET next_attempt=? WHERE publication=?", (due, publication)))
            return due

        carrier, = o.rows("SELECT bot_stage FROM entries WHERE id=?", n.home)[0]
        due = later(publication)
        with o.svc.running(environment={**os.environ, **environment}):
            fixture(o, ("UPDATE assignments SET status='disabled' WHERE id=?", (carrier,)))
            early = time.time() * 1000 < due
            time.sleep(max(0, due / 1000 - time.time()) + 1.5)
            unsaid = "a notification whose Bot is put away before it is told in the App waits, with no attempt, and nothing is said"
            ctx.equal(unsaid, (early, n.states(publication), n.refusals(publication), o.rows(SAID, publication)),
                      (True, ["pending"], [(None, 0)], [(0,)]))
        fixture(o, ("UPDATE assignments SET status='active' WHERE id=?", (carrier,)))
        ctx.witness(LOCAL + "test_local_route_change_after_media_preparation_never_publishes[presence_disabled]", absent, unsaid)
        killed("notification-told-before-recorded")
        ctx.equal("a stop after it is told leaves it said", (o.rows(publications)[0][0], o.rows(SAID, publication)),
                  (publication, [(1,)]))
        with o.svc.running(environment={**os.environ, **environment}):
            o.until(lambda: n.states(publication) == ["confirmed"])
            settled = "after the stops the notification is told, once, and there is no other"
            ctx.equal(settled, (o.rows(SAID, publication), len(n.shown(publication)), o.rows(
                "SELECT count(*) FROM notification_deliveries WHERE state='pending'")), ([(1,)], 1, [(0,)]))
        ctx.witness(LOCAL + "test_cancel_before_local_commit_proves_absence_before_retry", absent, settled)
        ctx.witness(LOCAL + "test_local_commit_loss_reconciles_original_outbox[ack]", settled)
        ctx.witness(LOCAL + "test_local_commit_loss_reconciles_original_outbox[cancel]", settled)

        killed("notification-before-local", lambda: n.submit(
            "notification.publish", **n.notice(n.reader, n.home, media_handles=[picture], text="nobody may read this now")))
        publication, = o.rows(publications)[0]
        waits = "a notification of a picture and its text waits to be told, and nothing of it is said"
        ctx.equal(waits, (n.states(publication), o.rows(SAID, publication)), (["pending"] * 2, [(0,)]))
        due = later(publication)
        with o.svc.running(environment={**os.environ, **environment}):
            # What `notification.revoke_target` leaves of an installed target, without its sweep of what waits.
            fixture(o, ("INSERT INTO notification_target_grants(plugin,namespace,entry,receiver,created_by,source_call,enabled)"
                        " SELECT i.plugin,i.namespace,?,?,?,(SELECT handle FROM host_calls WHERE plugin=i.plugin LIMIT 1),0"
                        " FROM host_installations i WHERE i.plugin=?", (n.home, carrier, n.reader, n.name)))
            early = time.time() * 1000 < due
            o.until(lambda: n.states(publication) == ["cancelled"] * 2)
            revoked = "once its target is revoked it is cancelled, with why and without an attempt, and nothing of it is ever said"
            ctx.equal(revoked, (early, n.refusals(publication), o.rows(SAID, publication), n.shown(publication)),
                      (True, [("target_grant_revoked", 0)] * 2, [(0,)], []))
        ctx.witness(LOCAL + "test_grant_revoked_after_media_preparation_rolls_back_local_effect", waits, revoked)
