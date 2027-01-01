"""What upstream asks of giving a failed Work up, asked of the real owner in a store of its own.

A Work that fails is a real one whose model request the loopback service refuses. Where upstream writes a Work, a
delegation record or a protocol object into its tables, so does this file: such a Work is a copy of a real one."""
import json
import sqlite3
import time
import uuid
from contextlib import closing
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.harness.schedule_nodes import REFUSED, SELF, SOON, calendar, schedule, task
from tests.peers.onebot.peer import Peer

STORAGE = "tests/integration/test_failed_work_abandon_storage_e2e.py::"
SUPERUSER = "tests/integration/test_superuser_abandon_failed_work_e2e.py::"
GONE = "superuser_abandoned"
DENIED = "work_not_found_or_not_authorized"
TOKEN = "fixture-abandon-operator-token-0000000000000"
SIZE = 4096


def key():
    return str(uuid.uuid4())


def cancel(work, **more):
    return task("cancel", id=work, **more)


def read(work):
    return "get_tasks", {"id": work}


def codes(results):
    return [item.get("error") for item in results]


def ended(results):
    """The answers of a cancel that was made: which Work, and what became of it."""
    return [(item.get("id") or item.get("work_id"), item.get("status"), item.get("error")) for item in results]


def hold(s, work, digest=None, size=SIZE):
    """One protocol object of this Work's, written now; another Work's when it is named. A closed Work takes none, so the
    guard is off while this is written."""
    digest = digest or "object-" + key()
    with closing(sqlite3.connect(s.svc.data / "core.sqlite", timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        guard, = db.execute("SELECT sql FROM sqlite_master WHERE name='work_protocol_refs_open'").fetchone()
        db.execute("DROP TRIGGER work_protocol_refs_open")
        db.execute("INSERT OR IGNORE INTO work_protocol_objects VALUES(?,'{}',?,?)", (digest, size, round(time.time() * 1000)))
        db.execute("INSERT INTO work_protocol_refs VALUES(?,?,'work')", (digest, work))
        db.execute(guard)
    return digest


class Desk:
    def __init__(self, ctx, helpers, model):
        self.ctx, self.model = ctx, model
        self.s = calendar(ctx, helpers, model, "abandon-nodes")
        self.answer = helpers["answer"]
        data = self.s.svc.data
        (data / "operators.toml").write_text(
            f'[[operators]]\nprincipal_id="{key()}"\ntoken_env="YUKI_ABANDON_OPERATOR"\n'
            'capabilities=["control.work.read","control.work.mutate","control.health.read"]\n', encoding="utf-8")
        config = data / "yuki.toml"
        config.write_text('operator_registry_file="operators.toml"\n' + config.read_text(encoding="utf-8"),
                          encoding="utf-8")
        self.env = {**self.s.env, "YUKI_ABANDON_OPERATOR": TOKEN, "WATCHDOG_CHECK_INTERVAL_SECONDS": "0"}

    def edit(self, *changes):
        with closing(sqlite3.connect(self.s.svc.data / "core.sqlite", timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for query, *args in changes:
                db.execute(query, args)

    def http(self, path, body=None, token=TOKEN, session=None):
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token}
        if session:
            headers["X-Yuki-Conversation"] = session
        request = Request("http://" + self.s.svc.address + path, headers=headers,
                          data=None if body is None else json.dumps(body).encode())
        try:
            with urlopen(request, timeout=10) as response:
                said = json.load(response)
            return 200, said.get("data", said)
        except HTTPError as refused:
            with refused:
                return refused.code, json.load(refused)["problem"]["code"]

    def manage(self, work, action, revision):
        """The administrator's own way to a Work: it holds to the revision it is given."""
        return self.http(f"/admin/v1/works/{work}/{action}", {"request_id": key(), "expected_revision": revision})

    def device(self, person):
        code = self.s.op("personal", "issue", person, key(), "chat", name="a pairing code is issued")["code"]
        return self.http("/client/v1/pair", {"code": code, "device_label": "abandon fixture"})[1]["token"]

    def said(self, actor, text, group=None, app=None):
        """A message of this person, in their chat, in the group or from the App; and the request it made."""
        self.s.number += 1
        text = f"{text} {self.s.number}."
        if app:
            token, session = app
            event = self.http("/client/v1/messages", {"request_id": key(), "text": text}, token, session)[1]["event_id"]
        else:
            event = self.s.human(text, actor, group)
        _, q = self.s.take(lambda body: text in json.dumps(body["messages"], ensure_ascii=False))
        return event, q

    def asks(self, actor, *calls, hook=None, **where):
        """One message and the calls its turn makes, one per request. `hook(index)` acts before that call is made."""
        event, q = self.said(actor, "处理一下", **where)
        out = []
        for index, call in enumerate(calls):
            if hook:
                hook(index)
            (result,), _, q = self.s.step(q, call(event) if callable(call) else call)
            out.append(result)
        self.answer(q)
        self.s.finished(event)
        return out

    def drop(self, q, run):
        q.put(REFUSED)
        self.s.until(lambda: self.s.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", run))

    def fails(self, actor, goal, **where):
        """A task somebody asked for, whose next model request is refused."""
        event, q = self.said(actor, "帮个忙", **where)
        (started,), _, q = self.s.step(q, task("start", goal=goal))
        self.drop(q, self.s.rows("SELECT id FROM executions WHERE source=?", event)[0][0])
        return started["work_id"]

    def own_fails(self, goal):
        """The same for a task Yuki began herself, in the group."""
        s = self.s
        s.number += 1
        text = f"自己看看 {s.number}."
        run = s.op("main", "trigger", SELF, text, json.dumps({"text": text}), name="Yuki wakes by herself")["execution"]
        _, q = s.take(lambda body: text in json.dumps(body["messages"], ensure_ascii=False))
        (started,), _, q = s.step(q, task("start", goal=goal))
        self.drop(q, run)
        return started["work_id"]

    def copy(self, like, status="failed", parent=None, person=None, relationship=None):
        """A Work written into the store as another one stands, or a delegation record; with bytes of its own."""
        work = key()
        self.edit(("INSERT INTO work_nodes(id,root,parent,owner_execution,principal,entry,budget,profile,goal,status,updated) "
                   "SELECT ?1,coalesce((SELECT root FROM work_nodes WHERE id=?3),?1),?3,owner_execution,coalesce(?4,principal),"
                   "entry,budget,profile,'SECRET-GOAL','active',updated FROM work_nodes WHERE id=?2", work, like, parent, person),
                  *([("INSERT INTO work_delegations(work,plugin,device,agent,relationship,scope,notify_turn_end,turn,state,created) "
                      "VALUES(?,'agents',?,'claude',?,'{}',0,?,'failed',1)", work, key(), relationship, "turn-" + work)]
                    if relationship else []))
        self.hold(work)
        if status == "suspended":
            self.edit(("INSERT INTO work_suspensions SELECT ?,'operator_paused'", work))
        elif status != "running":
            self.edit(("UPDATE work_nodes SET status=? WHERE id=?", status, work),
                      ("UPDATE work_admin_metadata SET reason='LLMInvalidRequestError' WHERE work=? AND ?='failed'",
                       work, status))
        return work

    def hold(self, work, digest=None):
        return hold(self.s, work, digest)

    def refs(self, work):
        return [name for name, in self.s.rows("SELECT object FROM work_protocol_refs WHERE owner=? AND kind='work'", work)]

    def row(self, work):
        """status, revision, reason"""
        return self.s.rows("SELECT w.status,r.revision,m.reason FROM work_nodes w JOIN personal_work_revisions r ON r.work=w.id "
                           "LEFT JOIN work_admin_metadata m ON m.work=w.id WHERE w.id=?", work)[0]

    def revision(self, work):
        return self.row(work)[1]

    def facts(self, *works):
        """Every fact a refused call must leave: the Work's own, all mail and everything sent to a device."""
        s, out = self.s, []
        for work in works:
            for table, column in (("work_nodes", "id"), ("personal_work_revisions", "work"), ("work_admin_metadata", "work"),
                                  ("work_protocol_refs", "owner"), ("work_waits", "work"), ("work_suspensions", "work"),
                                  ("work_delegations", "work"), ("work_sources", "work"), ("work_activities", "work")):
                out.append((table, s.rows(f"SELECT * FROM {table} WHERE {column}=? ORDER BY 1,2", work)))
            out.append(("runs", s.rows("SELECT x.id,x.state,x.cancelled,(SELECT count(*) FROM model_requests m JOIN activations a "
                                       "ON a.id=m.activation WHERE a.execution=x.id) FROM work_runs r JOIN executions x "
                                       "ON x.id=r.execution WHERE r.work=? ORDER BY x.id", work)))
        return [*out, s.rows("SELECT id,work,kind,body FROM work_mail ORDER BY id"), self.controls()]

    def controls(self):
        return self.s.rows("SELECT key,intent,state FROM work_native_controls ORDER BY key")

    def renew(self, group=False):
        event = self.s.human("/ai new", self.s.b, "700" if group else None)
        self.s.until(lambda: self.s.rows("SELECT 1 FROM main_controls WHERE event=?", event))

    def resumed(self, work, goal):
        """The administrator resumes the Work; its original run then asks the model again."""
        status, _ = self.manage(work, "resume", self.revision(work))
        return status, self.goes_on(goal)

    def goes_on(self, goal):
        return self.s.take(lambda body: goal in json.dumps(body["messages"], ensure_ascii=False)
                           and "Resume the original Work" in json.dumps(body["messages"]))[1]


def own_turns(ctx, d):
    """What a turn read holds its own cancel to, until it changed the Work itself."""
    s = d.s
    c, e, b = (d.fails(s.b, goal) for goal in ("写周报", "订机票", "迁移照片"))
    kept = [d.hold(b)]
    shown, first, second = d.asks(s.b, read(c), cancel(c, text="放弃"), cancel(c, text="再次"))
    twice = "a failed Work is given up once; giving it up again meets what it is now"
    ctx.equal(twice, [shown["status"], ended([first, second]), d.row(c)[0], d.row(c)[2]],
              ["failed", [(c, "cancelled", None), (None, None, "precondition_failed")], "cancelled", "放弃"])
    shown, = d.asks(s.b, read(e))
    d.edit(("UPDATE personal_work_revisions SET revision=revision+1 WHERE work=?", e))
    direct = d.asks(s.b, cancel(e, text="放弃"))
    later = "what one turn read does not bind the next, and a cancel needs no read before it"
    ctx.equal(later, [shown["status"], ended(direct)], ["failed", [(e, "cancelled", None)]])
    record, before = d.copy(b, relationship="delegate"), d.controls()
    done = d.asks(s.b, cancel(record, text="不要了"))
    given = "a failed delegation record is really cancelled, and nothing goes to its device"
    ctx.equal(given, [ended(done), d.row(record)[0], d.controls()], [[(record, "cancelled", None)], "cancelled", before])

    was, seen = d.revision(b), []

    def resume(index):
        if index == 1:
            seen.append(d.manage(b, "resume", was)[0])

    shown, conflict = d.asks(s.b, read(b), cancel(b, text="放弃"), hook=resume)
    moved = "a Work resumed after it was read as failed is not cancelled on that read"
    ctx.equal(moved, [shown["status"], seen[0], conflict["error"], d.row(b)[0], d.row(b)[1] > was, d.row(b)[2] != "放弃",
                      d.refs(b)], ["failed", 200, "version_conflict", "active", True, True, kept])
    # Its own run is of this chat too, and asks once the turn is over.
    q = d.goes_on("迁移照片")
    s.number += 1
    d.answer(q, calls=[(f"node-call-{s.number}", "wait", {"for": [{"seconds": 3600}]})])
    s.until(lambda: s.rows("SELECT 1 FROM work_waits WHERE work=? AND state='armed'", b))
    shown, live = d.asks(s.b, read(b), cancel(b, text="主人确认取消"), hook=lambda index: index == 1 and d.edit(
        ("UPDATE personal_work_revisions SET revision=revision+1 WHERE work=?", b)))
    free = "a Work read while it goes on is not bound to that read"
    ctx.equal(free, [shown["status"] != "failed", ended([live])], [True, [(b, "cancelled", None)]])
    ctx.witness(STORAGE + "test_owner_turn_checks_revision_and_failed_record_is_really_cancelled",
                twice, later, given, moved, free)


def guarded(ctx, d):
    """A Work read as failed that another way moved on since: no way of this turn acts on it, also not when tried
    once more without a new read."""
    s = d.s
    root = d.fails(s.b, "整理")

    def moves(work, *changes):
        def hook(index):
            if index == 1:
                d.edit(*((query, work) for query in changes))
        return hook

    goes_on = "UPDATE work_nodes SET status='queued' WHERE id=?"
    again = "UPDATE personal_work_revisions SET revision=revision+1 WHERE work=?"
    names = []

    def guards(name, work, call, *changes):
        before = d.controls()
        was, mail = d.revision(work), s.rows("SELECT count(*) FROM work_mail WHERE work=?", work)
        shown, *tried = d.asks(s.b, read(work), call, call, hook=moves(work, *changes))
        names.append(f"{name}: a failed Work that moved on is left as it is, twice")
        ctx.equal(names[-1], [shown["status"], codes(tried), d.revision(work) - was, d.controls(),
                              s.rows("SELECT count(*) FROM work_mail WHERE work=?", work)],
                  ["failed", ["version_conflict"] * 2, 1, before, mail])

    guards("cancel", root, cancel(root, text="放弃"), goes_on)
    parent = d.copy(root)
    for name, action, more in (("cancel of a subtask", "cancel", {}), ("resume of a subtask", "resume", {}),
                               ("resume of a subtask with words", "resume", {"text": "继续"})):
        child = d.copy(root, parent=parent)
        guards(name, child, task(action, id=child, **more), goes_on)
        ctx.equal(name + ": the subtask is what the other way made it", d.row(child)[0], "queued")
        names.append(name + ": the subtask is what the other way made it")
    for action, more in (("cancel", {}), ("resume", {"text": "继续"})):
        for state, changes in (("running", ("UPDATE work_delegations SET state='running' WHERE work=?",
                                            "UPDATE work_nodes SET status='active' WHERE id=?")), ("failed again", (again,))):
            record = d.copy(root, relationship="delegate")
            guards(f"{action} of a record that is {state}", record, task(action, id=record, **more), *changes)
    neutral = d.fails(s.b, "订票")
    was = d.revision(neutral)
    shown, handed = d.asks(s.b, read(neutral), lambda event: task("resume", id=neutral, event_id=event),
                           hook=moves(neutral, again))
    names.append("a failed Work that failed again since is not queued with the person's words")
    ctx.equal(names[-1], [shown["status"], handed.get("error"), d.revision(neutral) - was,
                          s.rows("SELECT count(*) FROM work_mail WHERE work=?", neutral)],
              ["failed", "version_conflict", 1, [(0,)]])
    ctx.witness(STORAGE + "test_a_failed_read_guards_every_manage_path", *names)

    # Upstream's own test goes on to release a cancelled record on its device; here nothing is held there any more.
    record, before = d.copy(root, relationship="delegate"), d.controls()
    refused = d.asks(s.b, task("release", id=record), task("release", id=record), cancel(record, text="放弃恢复"))
    ctx.equal("a failed record opens only cancel: handing it back is refused twice, and then it is given up",
              [codes(refused), d.row(record)[0], d.controls()],
              [["failed_record_release"] * 2 + [None], "cancelled", before])


def strangers(ctx, d):
    """A failed Work outside the superuser's own scope: who may give it up, from where, and only that."""
    s = d.s
    target = d.own_fails("SECRET 自主整理")
    d.hold(target)
    record = d.copy(target, person=s.c, relationship="delegate")
    d.renew(group=True)
    ctx.equal("a new session of the group leaves its failed Work as it was",
              [status for status, in s.rows("SELECT status FROM work_nodes WHERE id=? AND status!='cancelled'", target)] != [], True)
    watched = (target, record)
    still = d.facts(*watched)
    names = []

    def refuses(name, wanted, results):
        names.append(name + ": refused, and nothing is written")
        ctx.equal(names[-1], [codes(results), d.facts(*watched) == still], [wanted, True])

    def admin(on):
        s.op("person", "set-admin", s.b, str(on).lower(), name="a person's right changes")

    admin(False)
    refuses("somebody who is no superuser", [DENIED, "subtask_not_owned"], d.asks(s.b, cancel(target), cancel(record)))
    admin(True)
    refuses("the superuser in the group", ["superuser_abandon_private_only"], d.asks(s.b, cancel(target), group="700"))
    refuses("anything but a cancel", ["resume_work_not_authorized", DENIED, "subtask_not_owned"],
            d.asks(s.b, task("resume", id=target), task("fail", id=target), task("release", id=record)))
    refuses("a superuser whose right ends while the turn runs", [DENIED],
            d.asks(s.b, cancel(target), hook=lambda index: admin(False)))
    admin(True)
    made = s.create(s.b, "放弃那个失败的任务", SOON)
    _, q = s.due("放弃那个失败的任务")
    refuses("the superuser's own schedule", ["superuser_abandon_private_only"], s.rounds(q, [cancel(target)])[0])
    s.settled(made["id"], "succeeded")
    ctx.witness(SUPERUSER + "test_refusals_write_nothing", *names)

    like = d.own_fails("SECRET 另一件自己的事")
    states = {state: d.copy(like, state) for state in ("queued", "running", "suspended", "completed", "cancelled")}
    before = d.facts(*states.values())
    results = d.asks(s.b, *(cancel(work) for work in states.values()))
    only = "a Work that has not failed is not given up for somebody else, whatever its state"
    ctx.equal(only, [codes(results), d.facts(*states.values()) == before], [["superuser_abandon_failed_only"] * 5, True])
    ctx.witness(SUPERUSER + "test_only_failed_targets", only)
    d.edit(*(("UPDATE work_nodes SET status='cancelled' WHERE id=?", work) for work in states.values()))
    earlier(ctx, d, target, like, record)


def earlier(ctx, d, target, like, record):
    """The superuser's own Work of an earlier session, a worker under a paused parent, another person's record."""
    s = d.s
    own = d.fails(s.b, "本人旧任务")
    d.hold(own)
    d.renew()
    parent = d.copy(like, "suspended")
    worker = d.copy(like, parent=parent)
    owned = "SELECT principal,entry,goal,parent,owner_execution FROM work_nodes WHERE id IN(?,?,?) ORDER BY id"
    before = [s.rows(owned, own, worker, record), d.controls()]
    results = d.asks(s.b, *(cancel(work) for work in (own, worker, record)))
    gone = "the superuser gives up an earlier session's own Work, a worker and another person's record"
    ctx.equal(gone, [ended(results), [(d.row(work)[0], d.row(work)[2], d.refs(work)) for work in (own, worker, record)]],
              [[(work, "cancelled", None) for work in (own, worker, record)], [("cancelled", GONE, [])] * 3])
    told = "the paused parent has one message of it and stays paused"
    ctx.equal(told, [s.rows("SELECT kind,consumed FROM (SELECT m.kind,EXISTS(SELECT 1 FROM work_consumption c WHERE c.work=m.work "
                            "AND c.watermark>=m.id) AS consumed FROM work_mail m WHERE m.work=?)", parent),
                     s.rows("SELECT w.status,p.reason FROM work_nodes w JOIN work_suspensions p ON p.work=w.id WHERE w.id=?", parent)],
              [[("child_terminal", 0)], [("active", "operator_paused")]])
    whose = "each keeps its owner, its place and its goal, and nothing goes to a device"
    ctx.equal(whose, [s.rows(owned, own, worker, record), d.controls()], before)
    ctx.witness(SUPERUSER + "test_owner_abandons_own_old_generation_work_worker_and_others_record", gone, told, whose)

    was = d.revision(target)
    shown, done = d.asks(s.b, read(target), cancel(target, text="SECRET-TEXT 主人同意"))
    ctx.equal("a failed Work of Yuki's own in an earlier session of the group is read and given up in private",
              [shown["status"], ended([done]), d.row(target), d.refs(target)],
              ["failed", [(target, "cancelled", None)], ("cancelled", was + 1, GONE), []])


def app(ctx, d):
    """The App and an editor's session are the superuser's own words too; an administrator's resume races them."""
    s = d.s
    token = d.device(s.b)

    def session():
        return d.http("/client/v1/acp/sessions", {"request_id": key()}, token)[1]["session_id"]

    first, desktop = (token, session()), (token, None)
    one, two, three = (d.fails(s.b, f"编辑器里的事 {name}", app=first) for name in "甲乙丙")
    d.hold(one)
    shown, done = d.asks(s.b, read(one), cancel(one, text="SECRET-TEXT"), app=desktop)
    direct = "a direct message in the App gives up what failed in an editor's session"
    ctx.equal(direct, [shown["status"], ended([done]), d.row(one)[0], d.row(one)[2], d.refs(one)],
              ["failed", [(one, "cancelled", None)], "cancelled", GONE, []])
    other = "so does one in another editor's session"
    ctx.equal(other, [ended(d.asks(s.b, cancel(two), app=(token, session()))), d.row(two)[2]],
              [[(two, "cancelled", None)], GONE])
    before = d.facts(three)
    started, refused = d.asks(s.b, task("start", goal="先登记一个任务"), cancel(three), app=desktop)
    inside = "inside a Work it is refused and asks for a message of its own"
    ctx.equal(inside, [started.get("error"), refused.get("error"), "另起一句直接说" in refused.get("message", ""),
                       d.facts(three) == before], [None, "superuser_abandon_direct_only", True, True])
    ctx.witness(SUPERUSER + "test_desktop_app_and_acp_direct_input_abandon", direct, other, inside)

    names, seen = [], []
    work, was = three, d.revision(three)

    def wins(index):
        if index == 1:
            seen.append(d.resumed(work, "编辑器里的事 丙"))
            seen.append(d.facts(work))

    shown, *tried = d.asks(s.b, read(work), cancel(work), cancel(work), app=desktop, hook=wins)
    names.append("a resume that came first wins, and neither cancel writes")
    ctx.equal(names[-1], [shown["status"], seen[0][0], codes(tried), d.facts(work) == seen[1], d.row(work)[:2]],
              ["failed", 200, ["version_conflict"] * 2, True, ("active", was + 1)])
    d.drop(seen[0][1], s.rows("SELECT execution FROM work_runs WHERE work=?", work)[0][0])

    was, seen = d.revision(work), []

    def fails_again(index):
        if index == 1:
            _, q = d.resumed(work, "编辑器里的事 丙")
            d.drop(q, s.rows("SELECT execution FROM work_runs WHERE work=?", work)[0][0])
            seen.append(d.facts(work))
        if index == 3:
            seen.append(d.facts(work) == seen[0])

    shown, one, two, anew, done = d.asks(s.b, read(work), cancel(work), cancel(work), read(work), cancel(work),
                                         app=desktop, hook=fails_again)
    names.append("a Work resumed and failed again is given up only after it is read again")
    ctx.equal(names[-1], [shown["status"], codes([one, two]), seen[1], anew["status"], anew["revision"] > was + 1, ended([done])],
              ["failed", ["version_conflict"] * 2, True, "failed", True, [(work, "cancelled", None)]])

    work = d.fails(s.b, "编辑器里的事 丁", app=first)
    was = d.revision(work)
    shown, done = d.asks(s.b, read(work), cancel(work), app=desktop)
    before = d.facts(work)
    late = d.manage(work, "resume", was)
    names.append("a resume of the same revision that comes second is refused and writes nothing")
    ctx.equal(names[-1], [shown["status"], ended([done]), late, d.facts(work) == before, d.row(work)],
              ["failed", [(work, "cancelled", None)], (409, "version_conflict"), True, ("cancelled", was + 1, GONE)])

    work, seen = d.fails(s.b, "编辑器里的事 戊", app=first), []

    def lands(_):
        seen.extend((d.resumed(work, "编辑器里的事 戊"), d.facts(work)))

    refused, = d.asks(s.b, cancel(work), app=desktop, hook=lands)
    names.append("a cancel without a read that meets a resumed Work is refused and writes nothing")
    ctx.equal(names[-1], [seen[0][0], refused.get("error"), d.facts(work) == seen[1]],
              [200, "superuser_abandon_failed_only", True])
    seen[0][1].put(REFUSED)
    ctx.witness(SUPERUSER + "test_real_resume_entry_races_the_abandon", *names)


def entries(ctx, d, peer):
    """The App, the administrator's API and the administrator's typed command give a failed Work up alike."""
    s = d.s
    token, like = d.device(s.a), d.fails(s.a, "资料")
    client, admin = "/client/v1/works/", "/admin/v1/works/"

    def body(revision):
        return {"request_id": key(), "expected_revision": revision}

    mine, theirs = d.copy(like), d.copy(like)
    was = [d.revision(mine), d.revision(theirs)]
    offered = d.http(admin + theirs)[1]["actions"]["cancel"]
    asked = body(was[0])
    first, again = (d.http(f"{client}{mine}/cancel", asked, token) for _ in range(2))
    asked = body(was[1])
    one, same = (d.http(f"{admin}{theirs}/cancel", asked) for _ in range(2))
    after = d.http(admin + theirs)[1]["actions"]
    alike = "the App and the administrator give a failed Work up alike, and each is answered again"
    ctx.equal(alike, [offered, first[0], one[0], one == same, again[1]["state"], again[1]["replay"],
                      [(d.row(work)[0], d.row(work)[1] - before, d.refs(work)) for work, before in zip((mine, theirs), was)],
                      after["cancel"], after["resume"]],
              [True, 200, 200, True, "cancelled", True, [("cancelled", 1, [])] * 2, False, False])
    done = d.copy(like, "completed")
    closed = "a Work that ended is closed to both"
    ctx.equal(closed, [d.http(f"{client}{done}/cancel", body(d.revision(done)), token),
                       d.http(f"{admin}{theirs}/cancel", body(d.revision(theirs)))], [(409, "precondition_failed")] * 2)
    stale = d.copy(like)
    before, asked = d.facts(stale), body(d.revision(stale) + 7)
    old = "a stale revision writes nothing and says so each time"
    ctx.equal(old, [[d.http(f"{client}{stale}/cancel", asked, token) for _ in range(2)], d.facts(stale) == before],
              [[(409, "version_conflict")] * 2, True])
    foreign = d.copy(like, person=s.c)
    hidden = "another person's failed Work is not there for this device"
    ctx.equal(hidden, [d.http(f"{client}{foreign}/cancel", body(d.revision(foreign)), token), d.row(foreign)[0]],
              [(404, "not_found"), "failed"])
    records, before = [d.copy(like, relationship="delegate") for _ in range(2)], d.controls()
    answers = [d.http(f"{client}{records[0]}/cancel", body(d.revision(records[0])), token)[0],
               d.http(f"{admin}{records[1]}/cancel", body(d.revision(records[1])))[0]]
    both = "a failed delegation record is given up both ways"
    ctx.equal(both, [answers, [d.row(record)[0] for record in records], d.controls()], [[200, 200], ["cancelled"] * 2, before])
    ctx.witness(STORAGE + "test_device_and_admin_entries_abandon_alike", alike, closed, old, hidden, both)

    typed = d.copy(d.fails(s.a, "群任务", group="700"))
    was = d.revision(typed)
    peer.send({"self_id": 100, "user_id": 201, "message_type": "group", "post_type": "message", "group_id": 700,
               "time": 101, "message_id": 4932, "message": f"/ai admin work cancel {typed}"})
    s.until(lambda: d.row(typed)[0] == "cancelled")
    command = "an administrator's typed command gives up a failed Work and lets go of what it held"
    ctx.equal(command, [d.row(typed)[1] - was, d.refs(typed)], [1, []])
    ctx.witness(STORAGE + "test_admin_chat_command_abandons_a_failed_work", command)


def stopped(ctx, d):
    """A Work whose run was cut off stays open in the store, and has failed all the same."""
    s = d.s

    def cut_off(goal):
        work = d.fails(s.b, goal)
        d.edit(("UPDATE work_nodes SET status='active' WHERE id=?", work),
               ("UPDATE main_turns SET diagnostic='runner_failed' WHERE execution=(SELECT execution FROM work_runs "
                "WHERE work=? ORDER BY rowid DESC LIMIT 1)", work))
        return work

    token, child = d.device(s.b), cut_off("抄写目录")
    event, q = d.said(s.b, "从 App 看看", app=(token, None))
    d.answer(q)
    s.finished(event)
    place = s.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
    was = d.revision(child)
    moved = d.http(f"/client/v1/works/{child}/move", {"request_id": key(), "conversation_id": place, "previous_id": None}, token)
    ctx.equal("a Work an error stopped is not moved, so its failure stays the one that was told",
              [moved, d.revision(child)], [(404, "not_found"), was])

    parent = d.copy(child, "running")
    d.edit(("UPDATE work_nodes SET parent=?1,root=?1 WHERE id=?2", parent, child))
    kept = [d.hold(child)]
    given = d.asks(s.b, cancel(parent, text="不要了"))
    ctx.equal("giving up a Work leaves a subtask that had stopped before as it is",
              [ended(given), d.row(parent)[0], d.row(child)[0], d.refs(child)],
              [[(parent, "cancelled", None)], "cancelled", "active", kept])
    shown, done = d.asks(s.b, read(child), cancel(child, text="这个也不要了"))
    ctx.equal("that subtask reads as failed, and is given up by its own name",
              [shown["status"], ended([done]), d.row(child)[0], d.refs(child)],
              ["failed", [(child, "cancelled", None)], "cancelled", []])

    work = cut_off("核对名单")
    was = d.revision(work)
    event, q = d.said(s.b, "接着做")
    _, _, q = s.step(q, task("resume", id=work))
    ctx.check("resuming a Work an error stopped is a change of it, so what was read before does not hold",
              d.revision(work) > was)
    d.answer(q)
    s.finished(event)
    s.finish(s.woken(work))
    s.until(lambda: d.row(work)[0] == "completed")


def dreams(ctx, d):
    """Which Dream was the last to end, in the health the administrator reads. The watchdog reads the same rows."""
    plugin = ("INSERT INTO maintenance_dream_runs(plugin,revision,scope,run) VALUES('nights','1','all',?)",
              "UPDATE maintenance_dream_runs SET status=? WHERE run=?")

    def last():
        (dream,) = [part for part in d.http("/admin/v1/health")[1] if part["name"] == "memory_dream_worker"]
        return dream["last_run_status"], dream["recent_runs"][0]["id"]

    d.edit(("INSERT INTO memory_dream_runs(id,snapshot,floor,mark,status,started_at,completed_at,events) VALUES('own-first',0,0,0,"
            "'completed',strftime('%Y-%m-%dT%H:%M:%fZ','now','-2 hours'),strftime('%Y-%m-%dT%H:%M:%fZ','now','-1 hours'),0)",))
    seen = [last()]
    for name, status in (("published", "completed"), ("broken", "failed")):
        d.edit((plugin[0], name))
        d.edit((plugin[1], status, name))
        seen.append(last())
    d.edit(("INSERT INTO memory_dream_runs(id,snapshot,floor,mark,status,started_at,completed_at,events) VALUES('own-last',0,0,0,"
            "'completed',strftime('%Y-%m-%dT%H:%M:%fZ','now'),strftime('%Y-%m-%dT%H:%M:%fZ','now'),0)",))
    seen.append(last())
    ctx.equal("a success that ended before does not hide a Dream that failed, and one that ended later does", seen,
              [("completed", "own-first"), ("completed", "published"), ("failed", "broken"), ("completed", "own-last")])
    d.edit(("DELETE FROM maintenance_dream_runs",), ("DELETE FROM memory_dream_runs",))


def run(ctx, helpers, model):
    d = Desk(ctx, helpers, model)
    with d.s.svc.running(environment=d.env), closing(Peer(d.s.svc.address, "100", d.env["YUKI_SCHEDULE_PEER"])) as peer:
        d.s.group(peer)
        own_turns(ctx, d)
        stopped(ctx, d)
        guarded(ctx, d)
        strangers(ctx, d)
        app(ctx, d)
        entries(ctx, d, peer)
        dreams(ctx, d)
        for _, q in d.s.held:
            q.put(REFUSED)
    ctx.write("abandon-nodes.json", {"works": d.s.rows(
        "SELECT w.status,m.reason,count(*) FROM work_nodes w LEFT JOIN work_admin_metadata m ON m.work=w.id GROUP BY 1,2 ORDER BY 1,2")})
