"""Whom a turn nobody wrote acts for (upstream #920): a private notice for its recipient, a private wake of Yuki's own for
the person whose chat it is, one in a group for nobody.

Upstream's probe is a plugin tool only an administrator may use. A plugin's tool has no such level here, so the
administrator's action is the whole computer's snapshot, carried by the same plugin. A notice's turn and a wake have
their Work from the start, and so has a turn the plugin proposes in the group; a schedule's run, and a turn an
operator triggers, start one by their first call.
"""
import base64
import hashlib
import json
import runpy
import select
import socket
import sqlite3
import threading
import time
import urllib.request
from contextlib import closing

from tests.harness.device_link import Computer
from tests.harness.json_file import read_json
from tests.harness.person_claims import key
from tests.harness.person_plugin import Plugin
from tests.harness.schedule_nodes import SELF, SOON, calendar, origins, schedule, task
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

FILE = "tests/integration/test_work_authority_e2e.py::"
CAT = "我养了一只橘猫，叫年糕"
WAKES = ("1000000000", "950000000", "900000000", "850000000", "800000000")
SPACE = json.dumps(["qq", "schedule", "700"], separators=(",", ":"))
SNAPSHOT = ("computer", {"action": "snapshot"})
AGENTS = ("get_tasks", {"agents": {}})
FAR = {"type": "after", "seconds": 86400}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
OWN = ("tasks", "sent", "note", "tasks-again")
NAMES = ("tasks", "agents", "admin", "memory", "command", "schedule", "history", "contacts", "sent")


class Bot(threading.Thread):
    """QQ answers whatever is asked of it, and keeps what was said."""

    def __init__(self, peer):
        super().__init__(daemon=True)
        self.peer, self.sent, self.over = peer, [], False

    def run(self):
        number = 940000
        while not self.over:
            try:
                if not select.select([self.peer.socket], [], [], 0.1)[0]:
                    continue
                frame = self.peer.receive()
                if frame is None:
                    return
                data = {}
                if frame["action"].startswith("send_"):
                    number += 1
                    self.sent.append(json.dumps(frame["params"], ensure_ascii=False))
                    data = {"message_id": number}
                elif frame["action"] == "get_group_member_info":
                    data = {"group_id": 700, "user_id": 100}
                self.peer.send({"echo": frame.get("echo"), "status": "ok", "retcode": 0, "data": data})
            except (OSError, ValueError):
                return

    def stop(self):
        self.over = True
        self.join(6)
        try:
            self.peer.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # the core closed it first
        self.peer.close()


class Tickets(Plugin):
    """The plugin whose notices these are. It also carries the computer and the commands, and answers those by itself."""

    def __init__(self, ctx, s):
        super().__init__(ctx, s, "tickets.fixture")
        self.lock, self.open, self.shots, self.over = threading.Lock(), {}, 0, False
        threading.Thread(target=self.serve, daemon=True).start()

    def submit(self, method, **params):
        with self.lock:
            return super().submit(method, **params)

    def serve(self):
        seen = set()
        while not self.over:
            for path in sorted(self.folder.glob("call-*.json")):
                if path.name in seen:
                    continue
                seen.add(path.name)
                params = read_json(path)["params"]
                name, handle = params["name"], params["handle"]
                if name == "subscriptions":
                    self.open[name] = handle
                    continue
                data = {"snapshot": "fixture"}
                if name == "computer_action":
                    self.shots += 1
                else:
                    run = "run-" + handle if name == "terminal_exec" else params["arguments"]["run_id"]
                    if name == "terminal_exec":
                        bound = self.submit("terminal.bind", handle=handle, request_id=handle, run_id=run)
                        end = time.monotonic() + 10
                        while not bound.exists() and time.monotonic() < end:
                            time.sleep(0.02)
                    data = {"run_id": run, "status": "succeeded", "pending": False, "exit_code": 0, "output": "done",
                            "next_cursor": 4}
                self.place("finish-" + handle, {"ok": True, "data": data})
            time.sleep(0.02)


class Room:
    def __init__(self, ctx, helpers, model):
        self.ctx, self.answer = ctx, helpers["answer"]
        s = self.s = calendar(ctx, helpers, model, "authority-nodes")
        self.owner, self.member, self.first, self.notices, self.opened = s.b, s.a, {}, 0, False
        self.run = None
        self.p = Tickets(ctx, s)
        with s.svc.running():
            stage = s.bot["assignment"]
            self.entry = {who: s.op("entry", "private", s.handles[person]["assignment"], stage)["entry"]
                          for who, person in (("owner", s.b), ("member", s.a))}
            self.entry["group"] = s.op("entry", "group", SPACE)["entry"]
        tool = dict(cacheable=False, parallel_read=False, code_direct=False, schema=dict(type="object"))
        # The plugin that proposes a turn of Yuki's own in the group has a route to it; an operator's trigger has none.
        self.p.declare(grants=["notification.publish", "forget.owner", "tool.call", "terminal.work", "media.publish",
                               "participation.self_propose"],
                       participation=dict(entries=[self.entry["group"]], self_scenes={self.entry["group"]: stage}),
                       tools=[dict(name=name, description="Fixture " + name, **tool) for name in
                              ("subscriptions", "computer_action", "terminal_exec", "terminal_read")],
                       notifications=dict(agent=True, targets={}))

    def boot(self, scenes, wake="0"):
        s = self.s
        (self.p.folder / "ready.json").unlink(missing_ok=True)
        with s.svc.running(environment={**s.env, "WATCHDOG_CHECK_INTERVAL_SECONDS": "0",
                                        "CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS": wake}):
            peer = Peer(s.svc.address, "100", s.env["YUKI_SCHEDULE_PEER"])
            if not self.opened:
                s.group(peer)
                self.opened = True
            self.bot = Bot(peer)
            self.bot.start()
            try:
                self.p.ready()
                scenes()
            finally:
                self.bot.stop()

    # What starts a turn.
    def says(self, person, text, group=False, quote=None):
        s = self.s
        s.seq += 1
        parts = ([{"type": "reply", "native_id": quote}] if quote else []) + [{"type": "text", "text": text}]
        frame = {"source": f"authority-{s.seq}", "account": s.handles[person]["account"], "bot_stage": s.bot["assignment"],
                 "reply_bot": "100", "occurred": 100 * s.seq, "observed": 100 * s.seq, "kind": "message", "segments": parts}
        if group:
            frame["space"] = SPACE
        return s.op("ingress", "record", json.dumps(frame, ensure_ascii=False), "--accept")["event"]

    def said(self, text):
        return self.s.take(lambda body: text in json.dumps(body["messages"], ensure_ascii=False))

    def asks(self, person, *steps, text="看一下", group=False):
        """A message of theirs and the results of its turn's calls."""
        self.s.number += 1
        text = f"{text} {self.s.number}."
        event = self.says(person, text, group)
        body, q = self.said(text)
        self.first.setdefault("person", body)
        out = self.s.rounds(q, *steps)
        self.s.finished(event)
        return out

    def target(self, to):
        return dict(target_type="group" if to == "group" else "private",
                    target_id=SPACE if to == "group" else getattr(self, to), conversation_id=self.entry[to])

    def lends(self, use):
        """The owner, an administrator, calls the plugin in a turn of their own; `use` does what it does with the call."""
        s = self.s
        s.number += 2
        text, call = f"改一下订阅 {s.number}.", f"node-call-{s.number}"
        event = self.says(self.owner, text)
        _, q = self.said(text)
        self.p.open.clear()
        self.answer(q, calls=[(call, "subscriptions", {})])
        s.until(lambda: "subscriptions" in self.p.open)
        handle = self.p.open["subscriptions"]
        out = use(handle)
        self.p.finish(handle)
        _, q = s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))
        self.answer(q)
        s.finished(event)
        return event, out

    def subscribe(self, method, *targets):
        """The owner changes whom the plugin may tell."""
        _, out = self.lends(lambda handle: [
            self.p.ask(method, handle=handle, key=key(), target=self.target(to)) for to in targets])
        self.ctx.check("the plugin's change of whom it may tell is taken", "denied" not in out)

    def drawn(self):
        """The owner's message, and the picture the plugin made for it."""
        event, made = self.lends(lambda handle: self.p.ask(
            "media.publish", handle=handle, key="picture", filename="red.png", kind="image", mime="image/png",
            digest=hashlib.sha256(PNG).hexdigest(), size=len(PNG), offset=0, bytes=base64.b64encode(PNG).decode()))
        return event, made["artifact_id"]

    def edit(self, query, *args):
        """What a later moment would find, without waiting for it."""
        with closing(sqlite3.connect(self.s.svc.data / "core.sqlite", timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(query, args)

    def notify(self, to, summary="工单有新评论", **more):
        """A notice's turn, at its first request."""
        self.notices += 1
        summary = f"{summary} {self.notices}."
        notice = dict(event_key=f"ticket-{self.notices}", event_type="comment", external_source="tickets",
                      target=self.target(to), occurred_at="2026-11-05T09:00:00Z", summary=summary, text="",
                      ask_agent=True, agent_intent="看看这条工单评论", **more)
        made = self.p.ask("notification.publish", **notice)
        self.ctx.check("the notice is taken and wakes a turn", made != "denied" and bool(made.get("agent_execution")))
        self.last, self.run = (notice, made), made["agent_execution"]
        body, q = self.said(summary)
        self.first.setdefault(to + " notice", body)
        return q

    def wakes(self):
        body, q = self.said("定时自主唤醒")
        self.first.setdefault("own", body)
        self.run = self.s.rows("SELECT x.id FROM self_wakeups w JOIN executions x ON x.origin=w.origin ORDER BY w.rowid DESC LIMIT 1")[0][0]
        return q

    def due(self, goal):
        self.run = None
        return self.s.due(goal)

    def group_self(self):
        s = self.s
        s.number += 1
        text = f"自己看看 {s.number}."
        s.op("main", "trigger", SELF, text, json.dumps({"text": text}, ensure_ascii=False))
        self.run = None
        return self.said(text)[1]

    def proposed(self):
        """A turn of Yuki's own in the group, that the plugin proposes."""
        self.s.number += 1
        text = f"群里看看 {self.s.number}."
        made = self.p.ask("participation.self_propose", entry=self.entry["group"], key=key(), text=text)
        self.ctx.check("the proposal is taken", made != "denied" and made["newly_accepted"])
        self.run = made["execution"]
        return self.said(text)[1]

    # What a turn does.
    def works(self, q, goal="看工单"):
        """The Work the turn has: opened with a notice's turn or a wake, else started by its first call."""
        run, self.run = self.run, None
        if run:
            return self.s.rows("SELECT work_id FROM executions WHERE id=?", run)[0][0], q
        (made,), _, q = self.s.step(q, task("start", goal=goal))
        return made["work_id"], q

    def rests(self, q, work, *before, on=None):
        """The Work waits, by default for a moment; its other calls of the same batch come first."""
        s, calls = self.s, []
        for name, args in (*before, ("wait", {"for": on if isinstance(on, list) else [on or {"seconds": 2}]})):
            s.number += 1
            calls.append((f"node-call-{s.number}", name, args))
        self.answer(q, calls=calls)
        s.until(lambda: s.rows("SELECT 1 FROM work_waits WHERE work=? AND state!='proposed'", work))

    def ends(self, q, work):
        self.s.finish(q)
        return self.over(work)

    def over(self, work):
        self.s.until(lambda: self.state(work) in ("completed", "failed", "cancelled"))
        return self.state(work)

    def state(self, work):
        return self.s.rows("SELECT status FROM work_nodes WHERE id=?", work)[0][0]

    def goal(self, work):
        return self.s.rows("SELECT goal FROM work_nodes WHERE id=?", work)[0][0]

    def owner_of(self, target):
        person = self.s.rows("SELECT owner FROM schedules WHERE id=?", target)[0][0]
        return {self.owner: "owner", self.member: "member"}.get(person, "self")


def code(result):
    error = result.get("error") or result.get("error_code")
    return "ok" if not error else error.get("code") if isinstance(error, dict) else error


def note(event):
    fact = {"text": "已经告诉对方", "refs": [f"event:{event}"]}
    return task("update", note={"facts": [fact], "unresolved": [], "next_steps": []})


def probe(r, q, says=True):
    """Everything once, a note that cites what was said, a wait, and some of it again after the wake."""
    s, shots, sent = r.s, r.p.shots, len(r.bot.sent)
    work, q = r.works(q)
    line = f"看到了，我来处理 {s.number}"
    calls = [("get_tasks", {}), AGENTS, SNAPSHOT, ("search_memory", {"query": "猫"}), ("run_command", {"command": "true"}),
             schedule("create", goal="稍后再看一眼", trigger=FAR), ("read_chat", {}), ("find_contacts", {})]
    found, _, q = s.step(q, *calls, *([("send", {"text": line})] if says else []))
    seen = dict(zip(NAMES, found))
    if says:
        (seen["note"],), _, q = s.step(q, note(seen["sent"].get("event_id")))
    r.rests(q, work)
    again, _, q = s.step(s.woken(work), SNAPSHOT, AGENTS, ("get_tasks", {"id": work}))
    seen.update(zip(("admin-again", "agents-again", "tasks-again"), again))
    state = r.ends(q, work)
    return {"actions": {name: code(value) for name, value in seen.items()}, "shots": r.p.shots - shots,
            "memories": [fact["content"] for fact in seen["memory"].get("memories") or () if fact["content"] == CAT],
            "schedule_of": r.owner_of(seen["schedule"]["id"]) if code(seen["schedule"]) == "ok" else None,
            "deliveries": sum(line in text for text in r.bot.sent[sent:]), "state": state, "run": seen["command"].get("id"),
            "goal": r.goal(work)}


def reads(r, person, run):
    """Whether this person's own turn in another chat may read that command: only whom it was run for may."""
    return code(r.asks(person, [("read_command", {"id": run})], group=True)[0][0]) == "ok"


def private_notices(ctx, r):
    r.asks(r.owner, [("save_memory", {"content": CAT, "target": {"person_id": r.owner}})], text=CAT)
    facts = probe(r, r.notify("owner"))
    whole = "a private notice's turn does all its recipient may do, an administrator's actions included, before and after a wait"
    ctx.equal(whole, ({name: value for name, value in facts["actions"].items() if value != "ok"}, facts["shots"]), ({}, 2))
    theirs = "the schedule, the memories and the command of a private notice's turn are its recipient's"
    ctx.equal(theirs, (facts["schedule_of"], facts["memories"], reads(r, r.owner, facts["run"]),
                       reads(r, r.member, facts["run"])), ("owner", [CAT], True, False))
    opened = "a notice's turn has its Work from the start, named by what the plugin asked for, and waits without starting one"
    ctx.equal(opened, facts["goal"], "看看这条工单评论")
    notice, made = r.last
    again = r.p.ask("notification.publish", **notice)
    once = "a private notice is told once, its Work ends, and the same notice again is no other turn"
    ctx.equal(once, (facts["deliveries"], facts["state"], again["deduplicated"], again["agent_execution"]),
              (1, "completed", True, made["agent_execution"]))
    ctx.witness(FILE + "test_private_notification_acts_for_an_administrator_recipient", whole, theirs, once, opened)

    facts = probe(r, r.notify("member"))
    lent = "a notice to a member lends nothing of the administrator who allowed it"
    ctx.equal(lent, ({name for name, value in facts["actions"].items() if value != "ok"}, facts["shots"],
                     facts["schedule_of"], facts["memories"], reads(r, r.member, facts["run"]), facts["deliveries"],
                     facts["state"]), ({"admin", "admin-again"}, 0, "member", [], True, 1, "completed"))
    ctx.witness(FILE + "test_private_notification_never_lends_the_grantor", lent)


def nobody(ctx, r):
    facts = probe(r, r.notify("group"))
    own = "a group notice's turn reads, notes and waits for its own Work, and says what it has to say once"
    ctx.equal(own, ({name: facts["actions"][name] for name in OWN}, facts["deliveries"], facts["state"]),
              (dict.fromkeys(OWN, "ok"), 1, "completed"))
    refused = ("admin", "admin-again", "agents", "agents-again", "memory", "schedule")
    none = "a group notice's turn acts for nobody: no administrator's action, computer, memory or schedule"
    ctx.equal(none, ([name for name in refused if facts["actions"][name] == "ok"], facts["shots"], facts["schedule_of"],
                     facts["memories"]), ([], 0, None, []))
    ctx.witness(FILE + "test_group_notification_manages_only_its_own_work", own, none)

    facts = probe(r, r.proposed())
    hers = "Yuki's own turn in a group acts for nobody, and what it makes is hers"
    ctx.equal(hers, ([name for name in ("admin", "admin-again", "agents", "agents-again") if facts["actions"][name] == "ok"],
               facts["actions"]["tasks"], facts["actions"]["tasks-again"], facts["shots"], facts["schedule_of"],
               facts["memories"], facts["state"]), ([], "ok", "ok", 0, "self", [], "completed"))
    said = "Yuki's own turn in a group says what it has to say there once, and notes it"
    ctx.equal(said, ({name: facts["actions"][name] for name in OWN}, facts["deliveries"]), (dict.fromkeys(OWN, "ok"), 1))
    unread = "a command of Yuki's own turn in a group is no person's to read"
    ctx.equal(unread, [reads(r, person, facts["run"] or "none") for person in (r.owner, r.member)], [False, False])
    ctx.witness(FILE + "test_group_self_corresponds_to_nobody", hers, said, unread)


def device(ctx, r):
    """A file on the owner's computer, sent by the turn of a notice to them, and refused to a member's."""
    s = r.s

    def post(path, body):
        request = urllib.request.Request("http://" + s.svc.address + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=8) as answer:
            value = json.load(answer)
        return value.get("data", value)

    code_ = s.op("personal", "issue", r.owner, key(), "connector")["code"]
    paired = post("/agents/v1/pair", {"code": code_, "device_label": "owner's computer"})
    path = "/Users/owner/list.png"
    computer = Computer(s.svc.address, paired, {path: PNG})
    ctx.check("the owner's computer is connected beside the plugin", computer.ready)
    computer.start()
    file = {"path": path, "device": paired["device_id"]}
    shown = "base64://" + base64.b64encode(PNG).decode()
    try:
        before, seen = len(r.bot.sent), []
        for to in ("owner", "member"):
            (found,), _, q = s.step(r.notify(to), ("send", {"file": file}))
            r.answer(q)
            seen.append((code(found), sum(shown in text for text in r.bot.sent[before:]),
                         [command["action"] for command in computer.commands]))
        name = "a notice's turn sends a file from its recipient's own computer, and from nobody else's"
        ctx.equal(name, (seen, computer.failure), ([("ok", 1, ["stat", "read", "release"]),
                                                    ("not_supported", 1, ["stat", "read", "release"])], None))
        ctx.witness(FILE + "test_notification_round_sends_from_the_recipients_device", name)
        computer.wire.socket.shutdown(socket.SHUT_RDWR)
    finally:
        computer.join(6)


def erased(ctx, r):
    """A notice that carries a picture made for a message goes when that message is erased, and its Work stops."""
    s = r.s
    source, picture = r.drawn()
    work, q = r.works(r.notify("owner", media_handles=[picture]))
    notice = r.last[1]["notification_id"]
    r.rests(q, work, on={"seconds": 86000})
    s.until(lambda: s.rows("SELECT 1 FROM notification_deliveries WHERE publication=? AND state='confirmed'", notice))
    runs = "SELECT count(*) FROM work_runs WHERE work=?"
    before = s.rows(runs, work)
    s.op("privacy", "erase", "notice-source", r.owner, json.dumps([source]))
    r.edit("UPDATE work_wait_terms SET due=? WHERE wait IN(SELECT id FROM work_waits WHERE work=?)",
           int(time.time() * 1000), work)
    # A later notice's Work that waits a moment is woken: by then the first one's time had come too.
    other, q = r.works(r.notify("owner"))
    r.rests(q, other)
    ended = r.ends(s.woken(other), other)
    (seen,), = r.asks(r.owner, [("get_tasks", {"id": work})])
    ctx.equal("the Work of a notice whose event is erased is not woken again, and nobody finds it",
              (s.rows("SELECT count(*) FROM invalidated_sources i JOIN notification_publications p ON p.event=i.source"
                      " WHERE p.id=?", notice), r.goal(work), s.rows(runs, work), before, ended, code(seen)),
              ([(1,)], None, [(1,)], [(1,)], "completed", "work_not_found_or_not_authorized"))


def cites(ctx, r):
    (told,), _, first = r.s.step(r.notify("owner"), ("send", {"text": "进展"}))
    r.answer(first)
    work, q = r.works(r.notify("group"))
    (own,), _, q = r.s.step(q, ("send", {"text": "进展"}))
    (mine,), _, q = r.s.step(q, note(own["event_id"]))
    (foreign,), _, q = r.s.step(q, note(told["event_id"]))
    r.ends(q, work)
    name = "a note of nobody's turn keeps the number of any delivery it cites, another chat's included"
    ctx.equal(name, (code(mine), code(foreign)), ("ok", "ok"))
    ctx.witness(FILE + "test_note_cites_any_delivery", name)


def counterpart(ctx, r, kind, q):
    """What the person asks for while such a turn runs is theirs."""
    s = r.s
    _, _, q = s.step(q, ("send", {"text": "正在看"}))
    s.number += 1
    cat = f"我又养了一只猫，编号 {s.number}"
    text = f"明天再提醒我一次。{cat}"
    event = r.says(r.owner, text)
    r.answer(q)
    _, q = r.said(text)
    (made, kept), = s.rounds(q, [schedule("create", goal="稍后再看一眼", trigger=FAR),
                                 ("save_memory", {"content": cat, "target": {"person_id": r.owner}})])
    s.finished(event)
    name = f"a schedule and a memory the person asks for during a {kind} turn are their own"
    ctx.equal(name, (code(made), code(kept), r.owner_of(made["id"]), s.rows(
        "SELECT f.person FROM memory_facts f JOIN memory_versions v ON v.fact=f.id WHERE v.body=?", cat)),
              ("ok", "ok", "owner", [(r.owner,)]))
    ctx.witness(FILE + f"test_what_the_counterpart_asks_for_is_theirs[{kind}]", name)


def answered(ctx, r, asker, q):
    """The question a waiting Work asked is answered by quoting it, and the rest of the answer is another task."""
    s = r.s
    work, q = r.works(q)
    (asked,), _, q = s.step(q, ("send", {"text": "要我回复他吗？"}))
    r.rests(q, work, on={"question_event_id": asked["event_id"]})
    locator = s.rows("SELECT locator FROM personal_live_deliveries WHERE event=?", asked["event_id"])[0][0]
    s.number += 1
    aside = f"可以回复。另外把周报整理一下 {s.number}."
    event = r.says(r.owner, aside, quote=str(locator))
    body, q = r.said(aside)
    shown = work in json.dumps(body["messages"])
    (handed,), _, q = s.step(q, task("start", goal="整理周报", event_id=event))
    first, other = r.ends(q, work), handed.get("work_id")
    second = r.ends(s.woken(other), other)
    name = f"a quoted answer reaches the Work of the {asker} that asked, which hands on what is separate as the person's own"
    ctx.equal(name, (shown, first, second, s.rows("SELECT event FROM work_accept_sources WHERE work=?", other),
                     s.rows("SELECT principal FROM work_nodes WHERE id=?", other)),
              (True, "completed", "completed", [(event,)], [(r.owner,)]))
    ctx.witness(FILE + f"test_a_quoted_answer_reaches_the_round_that_asked[{asker}]", name)


def subtask(ctx, r, start, q, person):
    s, shots = r.s, r.p.shots
    work, q = r.works(q)
    s.number += 1
    goal = f"查一下工单 {s.number}."
    (made,), _, q = s.step(q, ("start_subtask", {"goal": goal}))
    child = made.get("work_id") or made["id"]
    r.rests(q, work, on={"run": child})
    _, q = r.said(goal)
    (admin, tasks, history, contacts), _, q = s.step(q, SNAPSHOT, ("get_tasks", {}), ("read_chat", {}),
                                                     ("find_contacts", {}))
    ended = r.ends(q, child)
    r.ends(s.woken(work), work)
    name = f"a subtask of a {start} acts for {'its person' if person else 'nobody'}, as that turn does"
    ctx.equal(name, (code(admin) == "ok", r.p.shots - shots, code(tasks), ended,
                     *((code(history), code(contacts)) if person else ())),
              (person, int(person), "ok", "completed", *(("ok", "ok") if person else ())))
    ctx.witness(FILE + f"test_subtask_keeps_the_same_authority[{start}]", name)


def woken(ctx, r, start, q):
    s = r.s
    work, q = r.works(q)
    s.number += 1
    goal = f"慢慢查工单 {s.number}."
    (made,), _, q = s.step(q, ("start_subtask", {"goal": goal}))
    child = made.get("work_id") or made["id"]
    r.rests(q, work)
    _, late = r.said(goal)
    (own, stopped), _, q = s.step(s.woken(work), ("get_tasks", {"id": work}), task("cancel", id=child))
    r.answer(late)
    name = f"after a wait a {start} still reads its own Work and stops its own subtask"
    ctx.equal(name, (code(own), own.get("progress_available", True), code(stopped), r.over(child)),
              ("ok", True, "ok", "cancelled"))
    r.ends(q, work)
    ctx.witness(FILE + f"test_a_woken_round_still_manages_its_own_work[{start}]", name)


def resumed(ctx, r, change, happens):
    """Between two of its runs the recipient changes; what they were is no grant."""
    s = r.s

    def paid():
        return s.rows("SELECT count(*) FROM model_requests q JOIN activations a ON a.id=q.activation"
                      " JOIN work_runs w ON w.execution=a.execution WHERE w.work=?", work)[0][0]

    q, shots = r.notify("owner"), r.p.shots
    work, q = r.works(q)
    r.rests(q, work, SNAPSHOT, on={"seconds": 6})
    before = paid()
    happens()
    name = f"a waiting notice's turn goes on with what its recipient is now: {change}"
    if change == "demoted":
        (after,), _, q = s.step(s.woken(work), SNAPSHOT)
        ctx.equal(name, (code(after), r.p.shots - shots, r.ends(q, work)), ("permission_denied", 1, "completed"))
    else:
        ctx.equal(name, (r.over(work), r.p.shots - shots, paid()), ("failed", 1, before))
    ctx.witness(FILE + f"test_resumed_notification_uses_current_facts[{change}]", name)


def occurrence(ctx, r, scene, target, goal):
    """A schedule of Yuki's own comes due: the turn acts as the scene it was made in."""
    s, shots, owner = r.s, r.p.shots, scene == "owner"
    body, q = r.due(goal)
    creators = [item["creator"] for item in origins(body, target)]
    work, q = r.works(q, "看看之后的情况")
    r.rests(q, work, SNAPSHOT)
    (after, tasks), _, q = s.step(s.woken(work), SNAPSHOT, ("get_tasks", {}))
    name = f"a schedule Yuki made for herself acts as the scene it was made in, before and after a wait: {scene}"
    ctx.equal(name, (code(after) == "ok", r.p.shots - shots, code(tasks), r.ends(q, work)),
              (owner, 2 if owner else 0, "ok", "completed"))
    shown = f"the request names Yuki as the schedule's maker, never whom the turn acts for: {scene}"
    ctx.equal(shown, creators, [{"kind": "self", "person_id": None}])
    ctx.witness(FILE + f"test_self_schedule_acts_like_the_scene_it_was_made_in[{scene}]", name, shown)


def pauses(ctx, r, scene, result, target):
    name = f"Yuki's own turn may pause the person's schedule in their private chat only: {scene}"
    ctx.equal(name, (code(result) == "ok", r.s.plan(target)[0], r.owner_of(target)),
              (scene == "owner", "paused" if scene == "owner" else "active", "owner"))
    ctx.witness(FILE + f"test_self_round_manages_the_counterparts_schedule[{scene}]", name)


def notices(ctx, r):
    s = r.s
    r.subscribe("notification.grant_target", "owner", "member", "group")
    s.op("main", "proactive-route", r.owner, r.entry["owner"])
    private_notices(ctx, r)
    nobody(ctx, r)
    device(ctx, r)
    erased(ctx, r)
    cites(ctx, r)
    counterpart(ctx, r, "notification", r.notify("owner"))
    answered(ctx, r, "notification", r.notify("owner"))
    goal = "过一会儿看工单"
    s.create(r.owner, goal, SOON)
    answered(ctx, r, "schedule", r.due(goal)[1])
    subtask(ctx, r, "private notification", r.notify("owner"), True)
    subtask(ctx, r, "group notification", r.notify("group"), False)
    woken(ctx, r, "private notification", r.notify("owner"))
    woken(ctx, r, "group notification", r.notify("group"))
    r.kept = s.create(r.owner, "明天看一眼", FAR)["id"]
    goal = "群里之后再看"
    (paused, made), = s.rounds(r.group_self(), [schedule("pause", id=r.kept), schedule("create", goal=goal, trigger=SOON)])
    pauses(ctx, r, "group", paused, r.kept)
    occurrence(ctx, r, "group", made["id"], goal)


def own_probe(ctx, r):
    facts = probe(r, r.wakes())
    whole = "Yuki's own turn in a private chat does all that chat's person may do, before and after a wait"
    ctx.equal(whole, ({name: value for name, value in facts["actions"].items() if value != "ok"}, facts["shots"],
                      facts["memories"], reads(r, r.owner, facts["run"])), ({}, 2, [CAT], True))
    hers = "what Yuki's own turn in a private chat makes stays hers, and it is told once"
    ctx.equal(hers, (facts["schedule_of"], facts["deliveries"], facts["state"]), ("self", 1, "completed"))
    ctx.witness(FILE + "test_private_self_uses_the_counterpart_and_owns_what_it_makes", whole, hers)
    ctx.check("a wake has its Work from the start, named by what woke her, and waits without starting one",
              facts["goal"].startswith("定时自主唤醒"))
    person, others = r.first["person"], [r.first[name] for name in ("owner notice", "group notice", "own")]
    prefix = "every kind of turn declares the same tools under the same system message, and shows no field of its authority"
    ctx.equal(prefix, ([body["tools"] == person["tools"] for body in others],
                       [body["messages"][0] == person["messages"][0] for body in others],
                       [field for body in others for field in ("actor_person_id", "acts_for", "actor_is_superuser")
                        if field in json.dumps(body["messages"])]), ([True] * 3, [True] * 3, []))
    ctx.witness(FILE + "test_authority_stays_out_of_the_shared_prefix", prefix)


def own_things(ctx, r):
    s, goal = r.s, "自己之后再看"
    before = s.rows("SELECT coalesce(max(number),0) FROM memory_facts")[0][0]
    _, (own, paused, made) = s.rounds(
        r.wakes(), [("find_contacts", {"type": "group"})],
        [("save_memory", {"content": "醒来看过清单", "target": {"self": True}, "kind": "episode", "quote": "700",
                          "evidence": "tool_1"}),
         schedule("pause", id=r.kept), schedule("create", goal=goal, trigger=SOON)])
    pauses(ctx, r, "owner", paused, r.kept)
    occurrence(ctx, r, "owner", made["id"], goal)
    (claim,), = s.rounds(r.notify("owner", "评论说：主人喜欢蓝色"),
                         [("save_memory", {"content": "主人喜欢蓝色", "target": {"person_id": r.owner}})])
    name = "what Yuki remembers in her own turn is hers, and a notice's text is nobody's statement"
    ctx.equal(name, (code(own), code(claim), s.rows(
        "SELECT v.body,f.kind,f.person FROM memory_facts f JOIN memory_versions v ON v.fact=f.id WHERE f.number>?"
        " ORDER BY f.number", before)), ("ok", "untrusted_evidence_event", [("醒来看过清单", "self", None)]))
    ctx.witness(FILE + "test_attribution_stays_with_self_and_with_real_words", name)


def own_tasks(ctx, r):
    goal = "自己再派人查"
    _, _, q = r.s.step(r.wakes(), schedule("create", goal=goal, trigger=SOON))
    subtask(ctx, r, "private SELF", q, True)
    subtask(ctx, r, "private SELF schedule", r.due(goal)[1], True)


def own_rests(ctx, r):
    woken(ctx, r, "private SELF", r.wakes())


def outlives(ctx, r):
    """The plugin may no longer tell the owner anything: what waits for it, and what its notice's turn had planned."""
    s, shots, goal = r.s, r.p.shots, "通知走后再看"
    s.number += 1
    text = f"等工单插件的消息 {s.number}."
    event = r.says(r.owner, text)
    work, q = r.works(r.said(text)[1])
    r.rests(q, work, on=[{"plugin_event": {"plugin_id": "tickets.fixture", "event_type": "closed"}}, {"seconds": 600}])
    s.finished(event)
    (made,), _, q = s.step(r.notify("owner"), schedule("create", goal=goal, trigger=FAR))
    r.answer(q)
    r.subscribe("notification.revoke_target", "owner")
    waits = s.rows("SELECT state,wake_execution FROM work_waits WHERE work=?", work)
    open_still = r.state(work)
    given = r.asks(r.owner, [task("cancel", id=work)])[0][0]
    ctx.equal("a revoke ends every wait for that plugin's events, and the Work stays open for its person",
              (waits, open_still, code(given), r.state(work)), ([("cancelled", None)], "active", "ok", "cancelled"))
    line = f"按计划来看一眼 {s.number}"
    sent = len(r.bot.sent)
    r.edit("UPDATE schedules SET next_due=? WHERE id=?", int(time.time() * 1000), made["id"])
    _, q = r.due(goal)
    (shot, told), _, q = s.step(q, SNAPSHOT, ("send", {"text": line}))
    r.answer(q)
    s.settled(made["id"], "succeeded")
    ctx.equal("a schedule a notice's turn made comes due without the notice's grant, and still acts for its recipient",
              (code(shot), r.p.shots - shots, code(told), sum(line in text for text in r.bot.sent[sent:]),
               r.owner_of(made["id"])), ("ok", 1, "ok", 1, "owner"))


def own_company(ctx, r):
    """The last wake, and then what becomes of a recipient."""
    s = r.s
    counterpart(ctx, r, "self", r.wakes())
    resumed(ctx, r, "demoted", lambda: s.op("person", "set-admin", r.owner, "false"))
    s.op("person", "set-admin", r.owner, "true")
    resumed(ctx, r, "disabled", lambda: s.op("person", "set-enabled", r.owner, "false"))
    s.op("person", "set-enabled", r.owner, "true")
    resumed(ctx, r, "revoked", lambda: r.subscribe("notification.revoke_target", "owner"))
    r.subscribe("notification.grant_target", "owner")
    outlives(ctx, r)
    r.subscribe("notification.grant_target", "owner")
    resumed(ctx, r, "moved", lambda: s.op(
        "account", "transfer", s.handles[r.owner]["assignment"], 1000000, 1000000, "--person", r.member))


def run(ctx):
    helpers = runpy.run_path(str(ctx.root / "tests/cases/CORE-018.py"))
    with Recorder() as model:
        r = Room(ctx, helpers, model)
        try:
            r.boot(lambda: notices(ctx, r))
            for wake, scene in zip(WAKES, (own_probe, own_things, own_tasks, own_rests, own_company)):
                r.boot(lambda: scene(ctx, r), wake)
        finally:
            r.p.over = True
