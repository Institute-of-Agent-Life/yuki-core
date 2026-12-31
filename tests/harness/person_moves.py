"""A person moves a Work from one of their private conversations to another, in the App or by asking Yuki there: what had
begun to be sent stays where it began, and is told part by part; everything after goes to the new place, once."""
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tests.harness.client_stream import Stream
from tests.harness.compact import Owner, call, reply
from tests.harness.permanent_history import fixture
from tests.harness.person_cold import told
from tests.harness.person_notices import sent
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

DELIVERY = "tests/integration/test_work_move_delivery_e2e.py::test_move_during_delivery"
CROSS = "tests/integration/test_work_move_e2e.py::test_private_cross_entry"
CAPTION, REPORT, PAUSE = "private caption", b"# statistics", 3
OTHER, ANSWER = "UNRELATED_DEST private destination notes", "FINAL_REVIEW_ANSWER"
GROUP = json.dumps(["qq", "compact", "700"], separators=(",", ":"))


def key():
    return str(uuid.uuid4())


class Moves:
    """A person with a QQ conversation, and the App they ask from."""

    def __init__(self, ctx, app):
        self.ctx, self.app, self.o = ctx, app, app.o
        self.device, me = app.pair(self.o.actor)
        self.home, self.number = me["conversation_id"], 0

    def sends(self, name):
        """A Work in QQ whose turn has just called `send` with a file and its caption."""
        o, model = self.o, self.app.model
        event = o.human("Send the report: " + name)
        _, answer = o.wire(model)
        reply(answer, calls=[call("start", "manage_task", dict(action="start", goal="Expand report " + name))])
        body, answer = o.wire(model)
        execution, actor, entry = o.rows(
            "SELECT x.id,e.raw_actor,e.entry_id FROM executions x JOIN events e ON e.id=x.source WHERE x.source=?", event)[0]
        (o.svc.data / "media-inputs" / (name + ".md")).write_bytes(REPORT)
        report = o.op("media", "snapshot", execution, actor, "report-" + name, name + ".md", "paper.md", "file",
                      name="a report is kept: " + name)["artifact_id"]
        reply(answer, calls=[call("report", "send", dict(text=CAPTION, file=dict(artifact_id=report)))])
        return dict(work=told(body, "start")["work_id"], event=event, execution=execution, entry=entry)

    def ask(self, tool, args):
        """What the model reads back from one call in a turn of the App, and the turn's end."""
        self.number += 1
        name = "app-%d" % self.number
        _, said = self.app.says(self.device, "about that report")
        _, answer = self.o.wire(self.app.model)
        reply(answer, calls=[call(name, tool, args)])
        body, answer = self.o.wire(self.app.model)
        self.app.answered(said["event_id"], answer)
        return told(body, name)

    def move(self, one, destination, previous=None):
        args = dict(action="move", id=one["work"], conversation_id=destination)
        return self.ask("manage_task", dict(args, previous_id=previous) if previous else args)

    def shown(self, one):
        """What the App was told of this Work's sends: text, and files."""
        return self.o.rows("SELECT json_extract(l.body,'$.text'),d.entry FROM personal_live_deliveries d"
                           " JOIN social_outbound l ON l.id=d.id WHERE d.namespace=? ORDER BY d.id", one["execution"])

    def over(self, one, peer=None):
        """The Work's turn ends, and nothing else of the report is said to QQ."""
        _, answer = self.o.wire(self.app.model)
        finish(answer)
        self.o.finished(one["event"])
        if peer is None:
            return []
        peer.idle(0.5)
        return [frame["action"] for frame in peer.held if frame["action"].startswith(("send_", "upload_"))]


def kinds(frame):
    return [part["type"] for part in frame["params"]["message"]]


def finish(answer):
    reply(answer, calls=[call("finish", "manage_task", dict(action="finish", result="Done."))])


def ack(peer, frame, number):
    peer.send(dict(echo=frame["echo"], status="ok", retcode=0, data=dict(message_id=str(number))))


def states(plans):
    return [part["status"] for part in plans[0]["parts"]] if len(plans) == 1 else plans


def begun(ctx, m, one, stage, receipt, expected, said, *, witness=True):
    """What the move told of a send that had begun, as upstream's test reads it."""
    plans = receipt["accepted_deliveries"]
    plan = plans[0] if len(plans) == 1 else {}
    parts = plan.get("parts", [])
    fact = "a move tells what had begun to be sent, part by part, and nothing of its content: " + stage
    ctx.equal(fact, (states(plans), plan.get("platform"), plan.get("conversation_id"), bool(plan.get("stopped")),
                     [part.get("attachment_kind") for part in parts], [bool(part.get("event_id")) for part in parts],
                     CAPTION in json.dumps(plans), receipt["conversation_id"]),
              (expected, "qq", one["entry"], stage == "stopped", ["file", None],
               [state == "succeeded" for state in expected], False, m.home))
    stays = "what had begun goes on where it was, once, and nothing of it is told in the App: " + stage
    ctx.equal(stays, (said, [row for row in m.shown(one) if row[1] == m.home]),
              ({"lost": ["file"], "stopped": ["file"]}.get(stage, ["file", "text"]), []))
    if witness:
        ctx.witness(DELIVERY + "[%s]" % stage, fact, stays)


def before(ctx, m):
    """QQ is away, so nothing of the send has begun: all of it goes to the new place."""
    one = m.sends("before")
    m.o.until(lambda: m.o.rows("SELECT state FROM operations WHERE namespace=? AND target='send'", one["execution"]) == [("intent",)])
    receipt = m.move(one, m.home)
    again = m.over(one)
    whole = "a send that had not begun goes to the new place whole, once, and the move has none to tell"
    ctx.equal(whole, (receipt["conversation_id"], receipt["accepted_deliveries"], again, m.shown(one), m.o.rows(
        "SELECT v.filename,v.kind FROM personal_live_deliveries d JOIN social_part_versions b ON b.namespace=d.namespace AND b.child=d.child"
        " JOIN media_versions v ON v.id=b.version WHERE d.namespace=?", one["execution"]), m.o.rows(
        "SELECT count(*) FROM social_plans WHERE namespace=?", one["execution"])),
              (m.home, [], [], [(CAPTION, m.home)], [("paper.md", "file")], [(0,)]))
    return whole


def during(ctx, m, peer):
    one = m.sends("sending")
    first = sent(peer)
    receipt = m.move(one, m.home)
    ack(peer, first, 9101)
    second = sent(peer)
    ack(peer, second, 9102)
    _, answer = m.o.wire(m.app.model)
    look = m.ask("get_tasks", dict(id=one["work"]))
    finish(answer)
    m.o.finished(one["event"])
    later = "a later look at the Work says where it is now and how that send ended"
    ctx.equal(later, (look["move"]["id"], states(look["move"]["accepted_deliveries"]),
                      {row["conversation_id"] for row in look["destinations"]} >= {m.home, one["entry"]}),
              (receipt["id"], ["succeeded", "succeeded"], True))
    begun(ctx, m, one, "sending", receipt, ["executing", "prepared"], kinds(first) + kinds(second), witness=False)
    return later


def between(ctx, m, peer):
    """In the pause between two parts."""
    one = m.sends("partial")
    first = sent(peer)
    ack(peer, first, 9201)
    m.o.until(lambda: m.o.rows("SELECT state FROM social_parts WHERE namespace=? ORDER BY ordinal", one["execution"])[0] == ("confirmed",))
    receipt = m.move(one, m.home)
    second = sent(peer)
    ack(peer, second, 9202)
    said = kinds(first) + kinds(second) + m.over(one, peer)
    begun(ctx, m, one, "partial", receipt, ["succeeded", "prepared"], said)


def lost(ctx, m, peer):
    """QQ goes away with the first part: nobody knows whether it arrived, and the caption is not sent after it."""
    one = m.sends("lost")
    first = sent(peer)
    peer.close()
    _, answer = m.o.wire(m.app.model)
    receipt = m.move(one, m.home)
    finish(answer)
    m.o.finished(one["event"])
    return one, receipt, kinds(first)


def stopped(ctx, m, peer):
    """The rest is refused after the pause, so the send ends with a caption that was prepared and will not leave."""
    one = m.sends("stopped")
    first = sent(peer)
    ack(peer, first, 9401)
    m.o.until(lambda: m.o.rows("SELECT state FROM social_parts WHERE namespace=? ORDER BY ordinal", one["execution"])[0] == ("confirmed",))
    fixture(m.o, ("UPDATE social_plans SET native_target='1' WHERE namespace=?", (one["execution"],)))
    _, answer = m.o.wire(m.app.model)
    receipt = m.move(one, m.home)
    finish(answer)
    m.o.finished(one["event"])
    peer.idle(0.5)
    rest = [frame["action"] for frame in peer.held if frame["action"].startswith(("send_", "upload_"))]
    begun(ctx, m, one, "stopped", receipt, ["succeeded", "prepared"], kinds(first) + rest)


def done(ctx, m, peer):
    one = m.sends("done")
    frames = []
    for number in (9501, 9502):
        frames.append(sent(peer))
        ack(peer, frames[-1], number)
    _, answer = m.o.wire(m.app.model)
    receipt = m.move(one, m.home)
    back = m.move(one, one["entry"], receipt["id"])
    returned = "moved back, the Work does not tell again of what was sent before"
    ctx.equal(returned, (back["previous_id"], back["conversation_id"], back["accepted_deliveries"]), (receipt["id"], one["entry"], []))
    group = m.ask("manage_task", dict(action="move", id=one["work"]))
    refused = "a move without a destination is refused"
    ctx.check(refused, "work_move_requires_personal_request" in json.dumps(group))
    finish(answer)
    m.o.finished(one["event"])
    begun(ctx, m, one, "done", receipt, ["succeeded", "succeeded"], kinds(frames[0]) + kinds(frames[1]), witness=False)
    fact, stays = ("a move tells what had begun to be sent, part by part, and nothing of its content: done",
                   "what had begun goes on where it was, once, and nothing of it is told in the App: done")
    ctx.witness(DELIVERY + "[done]", fact, stays, returned)


def deliveries(ctx, make):
    o = Owner(ctx, "person-moves", 72)
    secret = "person-moves-fixture"
    environment = {**os.environ, "YUKI_PERSON_MOVES_QQ": secret,
                   "DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS": str(PAUSE), "DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS": str(PAUSE)}
    with Recorder(patience=40) as model:
        o.config(model, '\n[media]\ngateway_transfer_directory=%s\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n'
                 '[[qq.bots]]\nself_id="100"\nstage="%s"\ntoken_env="YUKI_PERSON_MOVES_QQ"\n'
                 % (json.dumps(str(o.svc.data / "media-transfer")), o.bot["assignment"]), binding=False)
        with o.svc.running(environment=environment):
            m = Moves(ctx, make(ctx, o, model))
            whole = before(ctx, m)
            with closing(Peer(o.svc.address, "100", secret)) as peer:
                peer.idle(0.5)
                later = during(ctx, m, peer)
                between(ctx, m, peer)
                stopped(ctx, m, peer)
                done(ctx, m, peer)
                one, receipt, said = lost(ctx, m, peer)
            with closing(Peer(o.svc.address, "100", secret)) as peer:
                peer.idle(1.5)
                said += [frame["action"] for frame in peer.held if frame["action"].startswith(("send_", "upload_"))]
                begun(ctx, m, one, "lost", receipt, ["uncertain", "prepared"], said)
    ctx.witness(DELIVERY + "[before]", whole)
    ctx.witness(DELIVERY + "[sending]", later,
                "a move tells what had begun to be sent, part by part, and nothing of its content: sending",
                "what had begun goes on where it was, once, and nothing of it is told in the App: sending")


def across(ctx, make):
    """QQ is away. The Work waits; its person moves it from the App, back, and again by asking Yuki, and answers it there."""
    o = Owner(ctx, "person-moves-across", 72)
    with Recorder() as model:
        o.config(model, binding=False)
        app = make(ctx, o, model)
        with o.svc.running():
            m = Moves(ctx, app)
            _, group = app.work("the group's own task", GROUP)
            space = o.rows("SELECT entry_id FROM events WHERE id=?", group)[0][0]
            _, other = app.says(m.device, OTHER)
            app.answered(other["event_id"])
            work, event = app.work("Review one item. Keep the prior constraints.")
            entry = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
            url = "/client/v1/works/" + work
            o.until(lambda: app.ok(url, m.device)["state"] == "waiting_user")
            was, source, spent, bought = app.ok(url, m.device), app.source(work), app.spent(work), app.bought()

            def moved(request, destination, previous=None):
                return app.http(url + "/move", m.device, dict(request_id=request, conversation_id=destination, previous_id=previous))

            denied = moved(key(), space)[0]
            request = key()
            with closing(Stream(o.svc.address, m.device)) as stream:
                opened = stream.frame()[0]
                first = moved(request, m.home)
                _, seen = stream.until(lambda kind, value: kind == "work" and value["work_id"] == work)
            with closing(Stream(o.svc.address, m.device)) as stream:
                again = stream.frame()[1]["works"]
            hint = "a move is told to who listens and to who comes later, and changes neither the Work nor its state"
            now = app.ok(url, m.device)
            ctx.equal(hint, (denied, opened, first[0], first[1]["conversation_id"], first[1]["work_id"], seen["move_id"], seen["revision"],
                             seen in again, now["revision"], now["state"], app.source(work), app.spent(work)),
                      (404, "sync", 200, m.home, work, first[1]["id"], was["revision"], True, was["revision"], was["state"], source, spent))
            late = key()
            conflict = moved(late, entry)
            kept = app.ok("/client/v1/requests/" + late, m.device)
            changed = moved(late, entry, first[1]["id"])
            back = moved(key(), entry, first[1]["id"])
            replayed = moved(request, m.home)
            raced = "the later of two moves is refused, keeps that answer and cannot become another; the first is answered again"
            ctx.equal(raced, (conflict[0], moved(late, entry)[0], kept["found"], kept["problem_code"], changed[0], back[0], back[1]["conversation_id"],
                              replayed[1], app.ok(url, m.device)["move"]["id"]),
                      (409, 409, True, "version_conflict", 409, 200, entry, dict(first[1], replay=True), back[1]["id"]))
            last = moved(key(), m.home, back[1]["id"])[1]
            ctx.equal("a moved Work has asked the model nothing", app.bought(), bought)

            told_of = []
            for destination in (entry, m.home):
                _, said = app.says(m.device, "Move this request.")
                _, answer = o.wire(model)
                reply(answer, calls=[call("look", "get_tasks", dict(id=work))])
                body, answer = o.wire(model)
                looked = told(body, "look")
                reply(answer, calls=[call("relocate", "manage_task", dict(
                    action="move", id=work, conversation_id=destination, previous_id=last["id"]))])
                body, answer = o.wire(model)
                result = told(body, "relocate")
                app.answered(said["event_id"], answer)
                view = app.ok(url, m.device)
                told_of.append((looked["move"]["id"], result["id"], view["move"]["previous_id"], view["result_delivery"]["conversation_id"]) ==
                               (last["id"], view["move"]["id"], last["id"], destination))
                last = view["move"]
            asked = "asked in the App, Yuki finds the same Work and moves it by the version it read"
            ctx.equal(asked, told_of, [True, True])

            sessions, bodies = [], []
            for number in (1, 2, 3):
                given = dict(request_id=key(), text="SUPPLEMENT_%d" % number)
                taken, repeated = app.ok(url + "/inputs", m.device, given), app.ok(url + "/inputs", m.device, given)
                ctx.equal("an answer to the moved Work is taken once: %d" % number, repeated, dict(taken, replay=True))
                body, answer = o.wire(model)
                sessions.append(model.sessions[-1])
                bodies.append(json.dumps(body, ensure_ascii=False))
                if number < 3:
                    app.rest(answer)
                    o.until(lambda: app.ok(url, m.device)["state"] == "waiting_user")
                    continue
                reply(answer, calls=[call("answer", "send", dict(text=ANSWER))])
                _, answer = o.wire(model)
                finish(answer)
                o.until(lambda: app.ok(url, m.device)["state"] == "completed")
            time.sleep(1)
            whole = "the Work goes on as itself in one session, reads nothing of the new place, and answers there once"
            ctx.equal(whole, (len(set(sessions)), sessions[0] is not None, ["SUPPLEMENT_%d" % (n + 1) in text for n, text in enumerate(bodies)],
                              any("UNRELATED_DEST" in text for text in bodies), app.source(work), o.rows(
                "SELECT d.entry FROM personal_live_deliveries d JOIN social_outbound l ON l.id=d.id WHERE json_extract(l.body,'$.text')=?", ANSWER)),
                      (1, True, [True] * 3, False, source, [(m.home,)]))
    ctx.witness(CROSS + "[chat]", hint, raced, asked, whole)


def run(ctx, make):
    """`make` gives the App of an owner and a model."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        for scene in [pool.submit(deliveries, ctx, make), pool.submit(across, ctx, make)]:
            scene.result()
