"""Yuki writes from the App into another conversation: only where the call names a binding or a conversation, over the
real QQ gateway, as the original's own tests have it."""
import hashlib
import json
import os
import select
from contextlib import closing
from pathlib import Path

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

ENTRIES = "tests/unit/test_personal_entry_contract.py::"
RECIPIENTS = "tests/unit/test_current_person_recipients.py::"
SECRET = "app-entries-synthetic-key"


class Entries:
    """One person with an App and a QQ account whose conversation is known, and another person in QQ."""

    def __init__(self, ctx, app, peer):
        self.ctx, self.app, self.o, self.peer = ctx, app, app.o, peer
        self.who, other = app.person("Owner"), app.person("Somebody else")
        self.device, self.me = app.pair(self.who)
        self.qq, self.foreign = app.account("71001", self.who), app.account("71002", other)
        self.other = other
        self.known, self.elsewhere = (self.entry(account) for account in (self.qq, self.foreign))

    def entry(self, account):
        event = self.app.hears(account, self.o.bot, "original QQ entry", accept=False)["event"]
        return self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]

    def asks(self, name, args):
        """The model answers a message of the App with one send."""
        _, said = self.app.says(self.device, "write from the App: " + name)
        body, answer = self.o.wire(self.app.model)
        reply(answer, calls=[call(name, "send", args)])
        return said["event_id"], self.o.rows("SELECT id FROM executions WHERE source=?", said["event_id"])[0][0]

    def told(self, name):
        """What the send came to, and the held request to answer next."""
        body, answer = self.o.wire(self.app.model)
        return json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == name)), answer

    def quiet(self):
        return not select.select([self.peer.socket], [], [], 0.3)[0]

    def acknowledges(self, sent, data):
        self.peer.send({"echo": sent["echo"], "status": "ok", "retcode": 0, "data": data})

    def where(self, execution, name):
        """The conversation a send went to, how many messages it was and what became of it."""
        operation = outcome.effect(self.o, execution, name)
        return self.o.rows("SELECT p.entry,p.recipient_stage,count(s.child),o.state FROM social_plans p JOIN social_parts s"
                           " USING(namespace,operation_id) JOIN operations o USING(namespace,operation_id)"
                           " WHERE p.namespace=? AND p.operation_id=? GROUP BY p.entry", execution, operation)


def explicit(ctx, e):
    """The QQ conversation is chosen by its binding or by itself; a receipt without a message ID proves nothing."""
    o = e.o
    targets = {"binding": dict(binding_id=e.qq["assignment"]), "conversation": dict(conversation_id=e.known)}
    for entry, target in targets.items():
        for number, data in enumerate(({"message_id": "%s1" % (8100 if entry == "binding" else 8200)}, {})):
            case = "%s-receipt%d" % (entry, number)
            event, execution = e.asks(case, dict(target=target, text="explicit other entry"))
            sent = e.peer.receive()
            wire = "the text goes to the person's QQ account: " + case
            ctx.equal(wire, (sent["action"], sent["params"]["user_id"], sent["params"]["message"]),
                      ("send_private_msg", 71001, [dict(type="text", data=dict(text="explicit other entry"))]))
            e.acknowledges(sent, data)
            value, answer = e.told(case)
            state = "confirmed" if data else "unknown"
            shown = "the model is told that it arrived, or that nobody knows: " + case
            ctx.equal(shown, outcome.settled(o, case, value), state)
            operation = outcome.effect(o, execution, case)
            o.op("social", "deliver", execution, operation, e.who, name="the same send is delivered again")
            once = "the same send again sends nothing: " + case
            ctx.equal(once, (e.quiet(), e.where(execution, case)), (True, [(e.known, e.qq["assignment"], 1, state)]))
            source = "it was asked for in the App's conversation: " + case
            ctx.equal(source, o.rows("SELECT e.entry_id FROM executions x JOIN events e ON e.id=x.source WHERE x.id=?", execution),
                      [(e.me["conversation_id"],)])
            kept = "what arrived stands in the QQ conversation, and what may have not is kept as no message: " + case
            ctx.equal(kept, o.rows("SELECT entry FROM personal_live_deliveries WHERE namespace=?", execution),
                      [(e.known,)] if data else [])
            reply(answer, calls=[call("here-" + case, "send", dict(text="same entry reply"))])
            value, answer = e.told("here-" + case)
            here = "a send that names nothing is said in the App, and QQ hears nothing: " + case
            ctx.equal(here, (outcome.settled(o, "here-" + case, value), e.quiet(),
                             o.rows("SELECT entry FROM personal_live_deliveries WHERE namespace=? ORDER BY id DESC LIMIT 1", execution)),
                      ("confirmed", True, [(e.me["conversation_id"],)]))
            e.app.answered(event, answer)
            ctx.witness(ENTRIES + "test_app_to_qq_uses_explicit_entry_original_source_and_receipt[%s]" % case,
                        wire, shown, once, source, kept, here)


def unnamed(ctx, e):
    """A person alone is no destination from the App."""
    o = e.o
    cases = (("other-person", e.other, {(e.foreign["assignment"], "qq")}, "test_app_cannot_choose_other_person_route_without_binding"),
             ("own-person", e.who, {(e.qq["assignment"], "qq"), (e.me["binding_id"], "app")},
              "test_explicit_self_target_from_app_requires_binding_and_lists_candidates"))
    for name, person, bindings, test in cases:
        event, execution = e.asks(name, dict(target=dict(person_id=person), text="do not guess route"))
        value, answer = e.told(name)
        refused = "a send that names only a person is refused with that person's bindings: " + name
        ctx.equal(refused, (value.get("error"), {(b["binding_id"], b["platform"]) for b in value.get("bindings", [])}),
                  ("binding_required", bindings))
        nothing = "nothing is sent or planned: " + name
        ctx.equal(nothing, (e.quiet(), e.where(execution, name),
                            o.rows("SELECT count(*) FROM personal_live_deliveries WHERE namespace=?", execution)), (True, [], [(0,)]))
        e.app.answered(event, answer)
        ctx.witness(ENTRIES + test, refused, nothing)


def file(ctx, e):
    """A file with a caption: both go to the chosen binding."""
    o, content = e.o, b"original file"
    (o.svc.data / "media-inputs" / "result.txt").write_bytes(content)
    _, said = e.app.says(e.device, "send the file to my QQ")
    _, answer = o.wire(e.app.model)
    execution = o.rows("SELECT id FROM executions WHERE source=?", said["event_id"])[0][0]
    frozen = o.op("media", "snapshot", execution, e.who, "entry-file", "result.txt", "result.txt", "file",
                  name="the file is kept as it is")["artifact_id"]
    caption = "caption for original file"
    reply(answer, calls=[call("captioned", "send", dict(target=dict(binding_id=e.qq["assignment"]),
                                                       file=dict(artifact_id=frozen), text=caption))])
    first = e.peer.receive()
    segment = first["params"]["message"][0]
    received = hashlib.sha256(Path(segment["data"]["file"]).read_bytes()).hexdigest()
    e.acknowledges(first, {"message_id": "8301"})
    second = e.peer.receive()
    e.acknowledges(second, {"message_id": "8302"})
    value, answer = e.told("captioned")
    wire = "the file goes first and then its caption, both to the chosen QQ account"
    ctx.equal(wire, ([(s["action"], s["params"]["user_id"]) for s in (first, second)], segment["type"], received,
                     second["params"]["message"]),
              ([("send_private_msg", 71001)] * 2, "file", hashlib.sha256(content).hexdigest(),
               [dict(type="text", data=dict(text=caption))]))
    done = "the model is told that both arrived"
    ctx.equal(done, outcome.settled(o, "captioned", value), "confirmed")
    kept = "the caption is one message of the QQ conversation"
    ctx.equal(kept, (e.where(execution, "captioned"), o.rows(
        "SELECT entry FROM personal_live_deliveries WHERE namespace=? AND instr(body,?)", execution, caption)),
              ([(e.known, e.qq["assignment"], 2, "confirmed")], [(e.known,)]))
    e.app.answered(said["event_id"], answer)
    ctx.witness(ENTRIES + "test_cross_entry_file_caption_retains_selected_binding", wire, done, kept)


def groups(ctx, e):
    """A group the App's person was never heard in is written to all the same; one that is paused, not received or
    unknown is not."""
    o = e.o
    spaces, entries = {}, {}
    for native in ("801", "802", "803"):
        event = e.app.hears(e.foreign, o.bot, "said in the group " + native, accept=False,
                            space=json.dumps(["qq", "compact", native], separators=(",", ":")))["event"]
        spaces[native] = outcome.space(o, event)
        entries[native] = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
    for name, target in (("space", dict(space_id=spaces["801"])), ("group-conversation", dict(conversation_id=entries["801"]))):
        event, execution = e.asks(name, dict(target=target, text="from the App to the group"))
        sent = e.peer.receive()
        ctx.equal("a send from the App reaches a group its person was never heard in: " + name,
                  (sent["action"], sent["params"]["group_id"], sent["params"]["message"]),
                  ("send_group_msg", 801, [dict(type="text", data=dict(text="from the App to the group"))]))
        e.acknowledges(sent, {"message_id": "84" + str(len(name))})
        value, answer = e.told(name)
        ctx.equal("the model is told that it arrived in the group, and it stands there: " + name,
                  (outcome.settled(o, name, value),
                   o.rows("SELECT entry FROM personal_live_deliveries WHERE namespace=?", execution)),
                  ("confirmed", [(entries["801"],)]))
        e.app.answered(event, answer)
    nowhere = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    for name, target, error in (("paused-group", dict(space_id=spaces["802"]), "space_not_allowed"),
                                ("unreceived-group", dict(space_id=spaces["803"]), "space_not_allowed"),
                                ("unknown-group", dict(space_id=nowhere), "space_not_allowed"),
                                ("unknown-conversation", dict(conversation_id=nowhere), "target_not_found"),
                                ("unknown-binding", dict(binding_id=nowhere), "binding_unavailable"),
                                ("unknown-person", dict(person_id=nowhere), "contact_not_allowed")):
        event, execution = e.asks(name, dict(target=target, text="not to be sent"))
        value, answer = e.told(name)
        ctx.equal("a send from the App to where Yuki cannot write is refused and nothing goes out: " + name,
                  (value.get("error"), e.quiet(), e.where(execution, name)), (error, True, []))
        e.app.answered(event, answer)


def former(ctx, e):
    """Somebody who was paused and then turned out to be another person is written to as that person."""
    o, app = e.o, e.app
    old, now = app.person("Before the merge"), app.person("Since the merge")
    account = app.account("71009", old)
    entry = e.entry(account)
    app.enabled(old, False)
    app.merge(old, now)

    def written(name, person):
        event, execution = e.asks(name, dict(target=dict(conversation_id=entry), text="to whoever they are now"))
        sent = None if person is None else e.peer.receive()
        if sent is not None:
            e.acknowledges(sent, {"message_id": "8509"})
        value, answer = e.told(name)
        quiet = e.quiet()
        app.answered(event, answer)
        return sent and (sent["action"], sent["params"]["user_id"]), value, quiet, e.where(execution, name)

    route = "the current person's own place to be written to may be the paused person's conversation"
    o.op("main", "proactive-route", now, entry)
    ctx.equal(route, o.rows("SELECT entry,enabled FROM proactive_routes WHERE person IN(?,?)", old, now), [(entry, 1)])
    sent, value, quiet, where = written("former-live", now)
    reached = "a message to the paused person's conversation reaches their account, by its own binding"
    ctx.equal(reached, (sent, outcome.settled(o, "former-live", value), quiet, where),
              (("send_private_msg", 71009), "confirmed", True, [(entry, account["assignment"], 1, "confirmed")]))
    app.enabled(now, False)
    _, value, quiet, where = written("former-paused", None)
    stopped = "once the current person is paused nobody is written to there"
    ctx.equal(stopped, (value.get("error"), quiet, where), ("contact_not_allowed", True, []))
    ctx.witness(RECIPIENTS + "test_recipient_routes_use_current_person_without_reviving_original_actor", route, reached, stopped)


def run(ctx, make):
    """`make` gives the App of an owner and a model."""
    o = Owner(ctx, "app-entries", 72)
    with Recorder() as model:
        o.config(model, '\n[media]\ngateway_transfer_directory=%s\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n'
                 '[qq.groups]\n"801"="mention"\n"802"="paused"\n'
                 '[[qq.bots]]\nself_id="100"\nstage="%s"\ntoken_env="YUKI_APP_ENTRIES_QQ"\n'
                 % (json.dumps(str(o.svc.data / "media-transfer")), o.bot["assignment"]), binding=False)
        with o.svc.running(environment={**os.environ, "YUKI_APP_ENTRIES_QQ": SECRET}), \
                closing(Peer(o.svc.address, "100", SECRET)) as peer:
            e = Entries(ctx, make(ctx, o, model), peer)
            for scene in (explicit, unnamed, file, groups, former):
                scene(ctx, e)
