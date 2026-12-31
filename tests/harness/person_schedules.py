"""Schedules of a person: what a due run says and to whom, what it reads and takes back, whether or not its person still has an
account, and what a conversation shows once its account belongs to somebody else."""
import json
import runpy
import time
import uuid
from contextlib import closing

from tests.harness.schedule_nodes import SELF, SOON, calendar, schedule, task
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

FEEDBACK = "tests/integration/test_person_automation_final_feedback.py::"
RECEIPTS = "tests/integration/test_person_execution_receipts.py::"
PRIVACY = "tests/unit/test_binding_ownership_privacy.py::"
GROUP = json.dumps(["qq", "schedule", "700"], separators=(",", ":"))
INTERNAL = "INTERNAL_FINAL_MUST_NOT_AUTO_SEND"


def words(params):
    return "".join(part["data"]["text"] for part in params["message"] if part["type"] == "text")


class Scenes:
    def __init__(self, ctx, s, model, peer):
        self.ctx, self.s, self.model, self.peer, self.number = ctx, s, model, peer, 0

    def planned(self, actor, goal):
        """A schedule due in a second, made in the group, and the request its run makes."""
        s = self.s
        if actor == SELF:
            made = s.create(SELF, goal, SOON)
        else:
            self.number += 1
            text = "person-schedule-%d." % self.number
            event = s.human(text, actor, GROUP)
            _, q = s.take(lambda body: text in json.dumps(body["messages"]))
            made = s.rounds(q, [schedule("create", goal=goal, trigger=SOON)])[0][0]
            s.finished(event)
        body, q = s.due(goal)
        return made["id"], body, q

    def answers(self, q, *calls):
        """The model's calls; the result of the last one is awaited by `after`."""
        named = []
        for name, args in calls:
            self.number += 1
            named.append(("person-call-%d" % self.number, name, args))
        self.s.reply(q, calls=named)
        return named[-1][0]

    def after(self, call):
        body, q = self.s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))
        return json.loads(next(m["content"] for m in body["messages"] if m.get("tool_call_id") == call)), q

    def takes(self, action, locator, seen=None):
        """QQ takes the next message or recall; what else is asked of it meanwhile is answered with nothing."""
        while True:
            frame = self.peer.receive()
            if seen is not None:
                seen.append(frame["action"])
            wanted = frame["action"] == action
            self.peer.send(dict(echo=frame.get("echo"), status="ok", retcode=0, data=dict(message_id=locator) if wanted else {}))
            if wanted:
                return frame["params"]

    def quiet(self, seconds=1.2):
        """What QQ was asked to say or take back in this time."""
        self.peer.idle(seconds)
        return [frame["action"] for frame in self.peer.held if frame["action"].startswith(("send_", "delete_"))]

    def receipts(self, run):
        return self.s.rows("SELECT * FROM social_parts WHERE namespace=? ORDER BY rowid", run) + self.s.rows(
            "SELECT * FROM social_outbound WHERE namespace=? ORDER BY rowid", run)


def explicit(t):
    """Only what a run sends itself is said, and to the one it names; its own last words stay with it."""
    ctx, s = t.ctx, t.s
    for number, (accept, recipient) in enumerate(((False, "group"), (False, "person"), (True, "group"), (True, "person"))):
        case = "%s-%s" % (accept, recipient)
        target, _, q = t.planned(s.a, "tell the %s of it, with a task: %s" % (recipient, accept))
        sending = "send", dict(text="PUBLIC_EXPLICIT_SEND", **(dict(target=dict(person_id=s.a)) if recipient == "person" else {}))
        last = t.answers(q, *([task("start", goal="原始完整任务")] if accept else []), sending)
        said = t.takes("send_private_msg" if recipient == "person" else "send_group_msg", 7100 + number)
        _, q = t.after(last)
        if accept:
            t.answers(q, task("finish", result=INTERNAL))
        else:
            s.reply(q, INTERNAL)
        run = s.settled(target, "succeeded")
        kept = t.receipts(run[4])
        one = "a due run says once what it sends, to whom it sends it, and nothing of its own ending: " + case
        ctx.equal(one, (words(said), said.get("user_id") or said.get("group_id"), t.quiet(), s.paid(run[4]), s.sends(run[4])),
                  ("PUBLIC_EXPLICIT_SEND", 200 if recipient == "person" else 700, [], 2, 1))
        work = "it has a Work only if it began one, which is its person's and is finished: " + case
        ctx.equal(work, (s.rows("SELECT w.principal,w.status,w.id=? FROM work_nodes w JOIN work_runs r ON r.work=w.id WHERE r.execution=?",
                                run[5], run[4]), run[5] is not None), ([(s.a, "completed", 1)] if accept else [], accept))
        still = "once it is over it does not run again and its receipt stays as it was: " + case
        ctx.equal(still, (len(s.runs(target)), s.paid(run[4]), t.receipts(run[4]), s.rows(
            "SELECT DISTINCT state FROM social_parts WHERE namespace=?", run[4])), (1, 2, kept, [("confirmed",)]))
        ctx.witness(FEEDBACK + "test_person_notification_uses_real_target_and_only_explicit_send[%s]" % case, one, work, still)


def silent(t):
    ctx, s = t.ctx, t.s
    target, _, q = t.planned(s.a, "see to it quietly")
    s.reply(q, INTERNAL)
    run = s.settled(target, "succeeded")
    name = "a due run that only ends needs one request, no Work and no message"
    ctx.equal(name, (s.paid(run[4]), run[5], s.sends(run[4]), t.quiet()), (1, None, 0, []))
    ctx.witness(FEEDBACK + "test_quiet_internal_completion_needs_no_work_or_transport[True]", name)


def reads(t):
    """A due run finds somebody, writes, reads its receipt and takes the message back."""
    ctx, s = t.ctx, t.s
    for number, (kind, actor) in enumerate((("person", s.a), ("self", SELF))):
        target, _, q = t.planned(actor, "write, look and take it back: " + kind)
        asked = []
        found, q = t.after(t.answers(q, ("find_contacts", dict(target=dict(person_id=s.a)))))
        call = t.answers(q, ("send", dict(text="SCHEDULED_SHARED_SOCIAL")))
        t.takes("send_group_msg", 7200 + number, asked)
        sent, q = t.after(call)
        sent = sent["data"]
        read, q = t.after(t.answers(q, ("read_chat", dict(target=dict(operation_id=sent["operation_id"])))))
        call = t.answers(q, ("recall_message", dict(event_id=sent["event_id"])))
        back = t.takes("delete_msg", 0, asked)
        recalled, q = t.after(call)
        s.reply(q, "NO_REPLY")
        run = s.settled(target, "succeeded")
        did = "a due run finds a person, writes, reads its own receipt and takes the message back: " + kind
        ctx.equal(did, (found["items"][0]["id"], read["receipt"]["receipt_status"], recalled["status"], back["message_id"],
                        [action for action in asked if action.startswith(("send_", "delete_", "get_group_msg_history"))]),
                  (s.a, "succeeded", "succeeded", 7200 + number, ["send_group_msg", "delete_msg"]))
        whose = "all of it is the run's own, for whom the schedule is, with no message behind it: " + kind
        ctx.equal(whose, s.rows("SELECT o.owner,x.source FROM schedule_occurrences o JOIN executions x ON x.id=o.execution WHERE o.id=?", run[0]),
                  [(actor, None)])
        after = "and nothing of it is done twice: " + kind
        ctx.equal(after, (t.quiet(), s.paid(run[4]), s.sends(run[4])), ([], 5, 1))
        ctx.witness(FEEDBACK + "test_scheduled_main_contacts_receipt_history_and_recall_share_real_social_service[%s]" % kind, did, whose, after)


def long(t):
    """A reminder longer than one message arrives whole, in parts that each have a receipt."""
    ctx, s = t.ctx, t.s
    event = s.human("ORIGINAL_PRIVATE_MATERIAL", s.a)
    _, q = s.take(lambda body: "ORIGINAL_PRIVATE_MATERIAL" in json.dumps(body["messages"]))
    s.reply(q, "NO_REPLY")
    s.finished(event)
    text = "完整提醒原文：" + "A" * 13000 + "PRIVATE_BODY_TAIL"
    target, body, q = t.planned(s.a, text)
    call, parts = t.answers(q, ("send", dict(text=text, target=dict(person_id=s.a)))), []
    while len("".join(parts).replace("\n", "")) < len(text):
        parts.append(words(t.takes("send_private_msg", 7300 + len(parts))))
    _, q = t.after(call)
    s.reply(q, INTERNAL)
    run = s.settled(target, "succeeded")
    whole = "a long private reminder arrives whole, in more than one message, and shows nothing of the private chat to the group's run"
    ctx.equal(whole, ("".join(parts).replace("\n", "") == text, len(parts) > 1, "ORIGINAL_PRIVATE_MATERIAL" in json.dumps(body["messages"])),
              (True, True, False))
    kept = t.receipts(run[4])
    events = s.rows("SELECT p.state,d.event IS NOT NULL,o.locator,o.body FROM social_parts p JOIN social_outbound o ON o.namespace=p.namespace"
                    " AND o.child=p.child LEFT JOIN personal_deliveries d ON d.outbound=o.id WHERE p.namespace=? ORDER BY p.ordinal", run[4])
    each = "every part has its own receipt and stands in the history, the last with the end of the text"
    ctx.equal(each, ([row[:3] for row in events], "PRIVATE_BODY_TAIL" in events[-1][3]),
              ([("confirmed", 1, str(7300 + number)) for number in range(len(parts))], True))
    once = "the reminder is not sent again and its receipts stay as they were"
    ctx.equal(once, (t.quiet(), s.paid(run[4]), t.receipts(run[4]), len(s.runs(target))), ([], 2, kept, 1))
    ctx.witness(FEEDBACK + "test_long_private_reminder_keeps_actual_history_parts_and_original_receipts", whole, each, once)


def accounts(t):
    """A schedule accepted in a group runs for its person, however many accounts they have by then."""
    ctx, s = t.ctx, t.s
    far = dict(type="after", seconds=360000)
    for accounts, actor in (("multiple", s.c), ("none", s.d)):
        goal = "run for a person with accounts: " + accounts
        text = "accounts-%s." % accounts
        event = s.human(text, actor, GROUP)
        _, q = s.take(lambda body: text in json.dumps(body["messages"]))
        target = s.rounds(q, [schedule("create", goal=goal, trigger=far)])[0][0]["id"]
        s.finished(event)
        if accounts == "multiple":
            s.op("account", "open", "qq", "schedule", "10088", 1, "--person", actor, "--start", 1)
        else:
            s.op("account", "enabled", s.handles[actor]["assignment"], "false", 100 * s.seq + 50)
        s.one(s.b, schedule("run_now", id=target))
        _, q = s.due(goal)
        s.reply(q, INTERNAL)
        s.settled(target, "succeeded")
        name = "a group's schedule runs for the person who made it, whose accounts are now: " + accounts
        ctx.equal(name, (s.rows("SELECT owner FROM schedules WHERE id=?", target), s.rows(
            "SELECT count(*) FROM assignments WHERE original_person=? AND status='active'", actor)),
                  ([(actor,)], [(2 if accounts == "multiple" else 0,)]))
        ctx.witness(RECEIPTS + "test_accepted_group_automation_runs_without_a_representative_account[%s]" % accounts, name)


def handed(t):
    """An account Yuki wrote to belongs to somebody else: each owner's conversation shows its own, also once the first is forgotten."""
    ctx, s = t.ctx, t.s

    def speaks(who, text):
        event = s.human(text, who)
        _, q = s.take(lambda body: text in json.dumps(body["messages"], ensure_ascii=False))
        s.reply(q, "NO_REPLY")
        s.finished(event)
        return event

    for forgotten in (False, True):
        who, after = str(uuid.uuid4()), str(uuid.uuid4())
        for person in (who, after):
            s.op("person", "create", person)
        s.handles[who] = s.op("account", "open", "qq", "schedule", "2090%d" % forgotten, 1, "--person", who, "--start", 1)
        speaks(who, "the first owner speaks, %s" % forgotten)
        event, q = s.said(s.b)
        call = t.answers(q, ("send", dict(text="old", target=dict(person_id=who))))
        t.takes("send_private_msg", 7400 + forgotten)
        sent, q = t.after(call)
        sent = sent["data"]
        s.reply(q, "NO_REPLY")
        s.finished(event)
        at = 100 * s.seq + 50
        s.op("account", "transfer", s.handles[who]["assignment"], at, at, "--person", after)
        newer = speaks(who, "new owner's message")
        entry, = s.rows("SELECT entry_id FROM events WHERE id=?", newer)[0]
        checks = []
        if forgotten:
            s.op("privacy", "forget", str(uuid.uuid4()), who)
        else:
            page, = s.turn(s.b, [("read_chat", dict(target=dict(operation_id=sent["operation_id"])))])[0]
            checks.append("the receipt of a message opens the conversation it went to, without the next owner's words")
            ctx.equal(checks[-1], (page["receipt"]["operation_id"], any("new owner's message" in item["content"] for item in page["events"])),
                      (sent["operation_id"], False))
        t.quiet(0.1)
        t.peer.held.clear()
        page, = s.turn(s.b, [("read_chat", dict(target=dict(conversation_id=entry)))])[0]
        checks.append("the next owner's conversation has their own message alone, the first owner forgotten: %s" % forgotten)
        ctx.equal(checks[-1], ([item["event_id"] for item in page["events"]], "new owner's message" in page["events"][0]["content"],
                               t.peer.idle(0.5)), ([newer], True, True))
        ctx.witness(PRIVACY + "test_live_history_uses_current_row_even_after_previous_owner_is_forgotten[%s]" % forgotten, *checks)


def run(ctx):
    helpers = runpy.run_path(str(ctx.root / "tests/cases/CORE-018.py"))
    with Recorder() as model:
        s = calendar(ctx, helpers, model, "person-schedules")
        s.reply = helpers["answer"]
        with s.svc.running(environment=s.env), closing(Peer(s.svc.address, "100", s.env["YUKI_SCHEDULE_PEER"])) as peer:
            s.group(peer)
            t = Scenes(ctx, s, model, peer)
            for scene in (explicit, silent, reads, long, handed, accounts):
                scene(t)
