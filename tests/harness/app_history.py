"""An App turn and a QQ turn that name another person's binding read one history, by the one path Main's tools have."""

import json
import uuid

from tests.harness.compact import Owner, call, reply
from tests.harness.history_ledger import ids
from tests.harness.permanent_history import Asked
from tests.harness.person_nodes import App
from tests.peers.chat.recorder import Recorder

SOURCES = "tests/integration/test_platform_execution_sources.py::"
ENTRIES = "tests/unit/test_personal_entry_contract.py::"


class Turn(Asked):
    """The read_chat calls of a turn whose request has already come."""

    def __init__(self, app, event):
        self.ctx, self.o, self.model, self.event = app.ctx, app.o, app.model, event
        _, self.q = self.o.wire(self.model)


def exercise(ctx):
    o = Owner(ctx, "app-history", 72)
    with Recorder() as model:
        o.config(model, binding=False)
        with o.svc.running():
            app = App(ctx, o, model)
            other = str(uuid.uuid4())
            o.op("person", "create", other)
            theirs = app.account("1002", other)

            def stored(account, text, **fields):
                return o.op("ingress", "record", json.dumps({
                    "source": "stored-" + text, "account": account["account"], "bot_stage": o.bot["assignment"],
                    "kind": "message", "occurred": 10, "observed": 10, "segments": [{"type": "text", "text": text}],
                    **fields}))["event"]

            stored(o.user, "own")
            event = stored(theirs, "theirs")
            stored(theirs, "in a group", space="700")
            conversation, = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0]
            device, me = app.pair(o.actor)
            by_binding = {"target": {"binding_id": theirs["assignment"]}}

            qq = Turn(app, o.human("read it"))
            empty, from_qq = qq({"target": {"conversation_id": me["conversation_id"]}}, by_binding)
            qq.end()
            _, sent = app.says(device, "read it")
            turn = Turn(app, sent["event_id"])
            from_app, = turn(by_binding)
            sends = o.rows("SELECT count(*) FROM social_outbound")
            reply(turn.q, "ok")
            o.finished(turn.event)
            reminded(app, device, me)
    unused = "an App entry where nothing was said yet has neither messages nor a source"
    ctx.equal(unused, (empty["events"], empty["sources"]), ([], []))
    found = "an App turn that names another person's binding reads that person's chat, and nothing else"
    ctx.equal(found, (from_app["sources"][0]["conversation_id"], ids(from_app)), (conversation, [event]))
    same = "a QQ turn that names it reads the same"
    ctx.equal(same, from_qq, from_app)
    silent = "neither reading sends anything"
    ctx.equal(silent, sends, [(0,)])
    ctx.witness(ENTRIES + "test_app_and_qq_sources_select_the_same_stored_binding_history", unused, found, same, silent)
    return {"event": event}


def reminded(app, device, me):
    """A reminder made in the App belongs to its person and to the App's own conversation."""
    ctx, o = app.ctx, app.o
    _, sent = app.says(device, "remind me of tea in an hour")
    _, q = o.wire(app.model)
    reply(q, calls=[call("app-reminder", "manage_schedule", {
        "action": "create", "name": "App reminder", "goal": "remind me of tea", "trigger": {"type": "after", "seconds": 3600}})])
    wire, q = o.wire(app.model)
    made = json.loads(next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == "app-reminder"))
    reply(q, "ok")
    o.finished(sent["event_id"])
    rows = o.rows("SELECT s.owner,s.entry,x.source,a.platform FROM schedules s JOIN executions x ON x.id=s.creator_execution"
                  " JOIN entries d ON d.id=s.entry JOIN assignments b ON b.id=d.bot_stage JOIN accounts a ON a.id=b.account_id")
    name = "a reminder made in the App is its person's, in the App's conversation, by the message that asked"
    ctx.equal(name, (made.get("confirmation"), rows),
              ("persisted", [(o.actor, me["conversation_id"], sent["event_id"], "app")]))
    ctx.witness(SOURCES + "test_app_automation_create_keeps_canonical_owner_and_original_scene", name)
