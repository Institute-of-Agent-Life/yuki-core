"""Who Main's directory names when a turn gives it an ID, what a Work and the runs under it read of her history, and
that a person who was disabled reads nothing (upstream `social/contacts.py`, `services/subagent_execution.py`)."""

import json
import uuid

from tests.harness.compact import Owner, call, reply
from tests.harness.history_ledger import ids
from tests.harness.permanent_history import Asked, fixture, roomy
from tests.peers.chat.recorder import Recorder

DIRECTORY = "tests/integration/test_history_directory.py::"


class Turn(Asked):
    """The reads of a request of Main that has already come."""

    def __init__(self, ctx, o, model, event, q):
        self.ctx, self.o, self.model, self.event, self.q = ctx, o, model, event, q


def exercise(ctx):
    o = Owner(ctx, "contact-targets", 66)
    with Recorder() as model:
        o.config(model, "root_tool_calls=80\nresult_page_budget=32000\n", binding=False)
        roomy(o)
        with o.svc.running():
            ended(ctx, o, model)
            delegated(ctx, o, model)
            disabled(ctx, o, model)
    return {"delivered": model.deliveries}


def person(o, name, native, bot, platform="qq"):
    """A person with one private message to this Bot: who, their account, the conversation and the message."""
    who = str(uuid.uuid4())
    o.op("person", "create", who, "--name", name)
    account = o.op("account", "open", platform, "compact", native, 1, "--person", who, "--start", 1)
    event = o.op("ingress", "record", json.dumps({
        "source": "said-" + native, "account": account["account"], "bot_stage": bot["assignment"], "kind": "message",
        "occurred": 10, "observed": 10, "segments": [{"type": "text", "text": "之前讨论过雷达站"}]}, ensure_ascii=False))["event"]
    return who, account, o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0], event


def ended(ctx, o, model):
    bot = o.op("account", "open", "telegram", "compact", "9700", 1, "--start", 1)
    who, account, entry, _ = person(o, "Known archive", "9701", bot, "telegram")
    fixture(o, ("UPDATE assignments SET display_name='telegram friend' WHERE id=?", (account["assignment"],)))
    o.op("account", "end", account["assignment"], 20)
    o.op("account", "enabled", bot["assignment"], "false", 20)
    o.op("person", "set-enabled", who, "false")
    ask = Asked(ctx, type("G", (), {"o": o}), model)
    found = ask(*({"target": target, "platform": "telegram"} for target in (
        {"binding_id": account["assignment"]}, {"conversation_id": entry}, {"person_id": who})), tool="find_contacts")
    ask.end()
    name = "an ID finds its person with the original conversation, whatever has since ended or been disabled"
    ctx.equal(name, [[(item["type"], item["id"], item["conversations"]) for item in page["items"]] for page in found],
              [[("person", who, [{"conversation_id": entry, "platform": "telegram", "scope": "private", "name": "telegram friend",
                                  "binding_status": "ended", "presence_status": "disabled"}])]] * 3)
    silent = "looking a person up sends nothing"
    ctx.equal(silent, (model.deliveries, o.rows("SELECT count(*) FROM social_outbound")), ([], [(0,)]))
    ctx.witness(DIRECTORY + "test_explicit_target_keeps_ended_binding_disabled_presence_and_disabled_person", name, silent)


def delegated(ctx, o, model):
    """A Work of Main, and a run she delegated from it, read what she reads."""
    _, _, theirs, event = person(o, "Another", "9702", o.bot)
    gone, _, lost, _ = person(o, "Forgotten", "9703", o.bot)
    o.op("privacy", "forget", "contact-forgotten", gone)
    queries = [{"target": {"conversation_id": entry}} for entry in (theirs, lost)]

    def kind(exec):
        return o.rows("SELECT o.kind FROM executions x LEFT JOIN main_origins o ON o.ref=x.origin WHERE x.id=?", exec)[0][0]

    source = o.human("开个子任务去查")
    _, q = o.wire(model)
    main = Turn(ctx, o, model, source, q)
    own = main(*queries)
    reply(main.q, calls=[call("start", "manage_task", {"action": "start", "goal": "查记录"}),
                         call("child", "start_subtask", {"goal": "查别人的记录"})])
    asked = [o.wire(model) for _ in range(2)]
    parent, child = sorted(asked, key=lambda pair: not any(m.get("tool_call_id") == "child" for m in pair[0]["messages"]))
    run, = o.rows("SELECT r.execution FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE w.parent IS NOT NULL")[0]
    # The parent's request stays open while its child reads, so the next request is the child's.
    under = Turn(ctx, o, model, source, child[1])
    from_child = under(*queries)
    reply(parent[1], calls=[call("again", "wait", {"for": [{"seconds": 0}]})])
    _, q = o.wire(model)
    resumed, = o.rows("SELECT r.execution FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE w.parent IS NULL"
                      " ORDER BY r.rowid DESC LIMIT 1")[0]
    work = Turn(ctx, o, model, source, q)
    from_work = work(*queries)
    ctx.equal("the reads are those of a turn, of a run it delegated and of its Work resumed",
              (o.rows("SELECT origin FROM executions WHERE source=?", source), kind(run), kind(resumed)), ([(None,)], "child", "work"))
    ctx.equal("Main reads another person's chat, and not that of one who asked to be forgotten",
              (ids(own[0]), own[1].get("events") or []), ([event], []))
    ctx.equal("a run she delegated reads the same", from_child, own)
    ctx.equal("her Work reads the same when it is resumed", from_work, own)
    reply(work.q, calls=[call("stop", "manage_task", {"action": "cancel"})])
    o.until(lambda: not o.rows("SELECT 1 FROM work_nodes WHERE status IN('active','need_input','queued')"))
    reply(under.q, "late")


def disabled(ctx, o, model):
    event = o.human("你认识谁")
    _, q = o.wire(model)
    o.op("person", "set-enabled", o.actor, "false")
    reply(q, calls=[call("list", "find_contacts", {})])
    run, = o.rows("SELECT id FROM executions WHERE source=?", event)[0]
    o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", run))
    name = "a person who was disabled meanwhile is refused the directory, and nothing of it is read"
    ctx.equal(name, (o.rows("SELECT count(*) FROM operations WHERE namespace=? AND state='confirmed'", run), model.wires.empty()),
              ([(0,)], True))
    ctx.witness(DIRECTORY + "test_disabled_actor_cannot_read_the_directory", name)
