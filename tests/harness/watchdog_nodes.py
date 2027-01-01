"""What upstream's watchdog tests ask, asked of the real owner in a store of its own.

A Work an error stops is a real private Work whose model request the loopback service refuses. Any other problem is
a schedule whose stored status says that it failed. Upstream moves a clock; here the check comes every second and
the two other times are set to seconds."""
import json
import sqlite3
import time
from contextlib import closing

from tests.harness.schedule_nodes import FAR, SELF, blocks, calendar, schedule, task
from tests.peers.onebot.peer import Peer

INCIDENT = "tests/integration/test_watchdog_capacity_incident_e2e.py::"
FAILED = "tests/integration/test_watchdog_failed_work_e2e.py::"
OWN = "tests/integration/test_watchdog_own_task_e2e.py::"
REFUSED = ({"error": {"message": "SECRET peer closed", "type": "invalid_request_error"}}, 0, 400)
SPACE = json.dumps(["qq", "schedule", "700"], separators=(",", ":"))
# What upstream's notice reads in one batch.
READS = (("read_chat", {"limit": 20}), ("search_memory", {"query": "看门狗"}), ("web_search", {"query": "x"}),
         ("read_webpage", {"url": "https://source.example/a"}), ("find_contacts", {"name": "本人"}), ("get_members", {}),
         ("get_schedules", {}), ("view_file", {"path": "/tmp/nothing"}), ("get_environment", {}),
         ("read_command", {"id": "nothing"}), ("read_result", {"handle": "0" * 32}), ("browser", {"action": "screenshot"}),
         ("computer", {"action": "screenshot"}))
FACTS = {"work_id", "revision", "origin", "owner", "conversation_id", "stage", "code", "failed_at", "model_requests",
         "resume_blocker"}


def told(body, kind):
    """What a private notice of this kind is told. None for its later requests, and for every other turn."""
    if body["messages"][-1]["role"] == "tool":
        return None
    items = [item for block in blocks(body) for item in block.get("materials", [block])]
    return next((item for item in items if item.get("origin") == "proactive_private" and kind in item), None)


class Watch:
    def __init__(self, ctx, helpers, model):
        self.ctx, self.model = ctx, model
        self.s = calendar(ctx, helpers, model, "watchdog-nodes")
        self.answer = helpers["answer"]
        self.locator = 8100
        self.sent, self.entries = [], {}

    def boot(self, check, window=2, pause=1, **more):
        return self.s.svc.running(environment={
            **self.s.env, "WATCHDOG_CHECK_INTERVAL_SECONDS": str(check),
            "WATCHDOG_NO_PROGRESS_SECONDS": str(window),
            "WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS": str(pause), **more})

    def peer(self):
        return closing(Peer(self.s.svc.address, "100", self.s.env["YUKI_SCHEDULE_PEER"]))

    def edit(self, *changes):
        with closing(sqlite3.connect(self.s.svc.data / "core.sqlite", timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for query, *args in changes:
                db.execute(query, args)

    def says(self, actor, text, group=None):
        event = self.s.human(text, actor, group)
        _, q = self.s.take(lambda body: text in json.dumps(body["messages"], ensure_ascii=False))
        return event, q

    def drop(self, q, run):
        """The service refuses this request, and the run stops there."""
        q.put(REFUSED)
        self.s.until(lambda: self.s.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", run))

    def failed(self, actor, text, goal=None, group=None):
        """A Work of actor's, private or in the group, that an error stops after one step; its id and key."""
        event, q = self.says(actor, text, group)
        _, _, q = self.s.step(q, task("start", goal=goal) if goal else ("read_chat", {"limit": 1}))
        (run, work), = self.s.rows("SELECT x.id,r.work FROM executions x JOIN work_runs r ON r.execution=x.id "
                                   "WHERE x.source=?", event)
        self.drop(q, run)
        return work, self.key(work)

    def key(self, work):
        return f"work_failed:{work}:" + str(
            self.s.rows("SELECT revision FROM personal_work_revisions WHERE work=?", work)[0][0])

    def notice(self, kind="watchdog"):
        body, q = self.s.take(lambda body: told(body, kind) is not None)
        return told(body, kind), body, q

    def quiet(self, seconds=2.3):
        """No notice is asked for while the checks go on."""
        time.sleep(seconds)
        while not self.model.wires.empty():
            raw, q = self.model.receive(timeout=1)
            self.s.held.append((json.loads(raw), q))
        return not any(told(body, kind) for body, _ in self.s.held for kind in ("watchdog", "stopped_tasks"))

    def tell(self, q, text, peer, **more):
        """The notice sends its one message, and ends."""
        self.s.number += 1
        call = f"node-call-{self.s.number}"
        self.answer(q, calls=[(call, "send", {"text": text, **more})])
        self.locator += 1
        params = self.s.deliver(peer, "send_private_msg", self.locator)
        self.sent.append((str(params["user_id"]), text))
        _, q = self.s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))
        self.answer(q, "说完了")
        self.over({"200": self.s.a, "201": self.s.b}[str(params["user_id"])])

    def over(self, person):
        self.s.until(lambda: "running" not in [state for state, _, _ in self.turns(person)])

    def turns(self, person, kind=None):
        return self.s.rows("SELECT state,reason,attempts FROM proactive_turns WHERE person=? AND kind=coalesce(?,kind) "
                           "ORDER BY rowid", person, kind)

    def last(self, person, *state):
        return self.s.until(lambda: (lambda rows: rows and rows[-1] == state)(self.turns(person, "watchdog")))

    def keys(self, person):
        return {key for key, in self.s.rows("SELECT issue_key FROM watchdog_issues WHERE person=?", person)}

    def works(self, person):
        return {key for key in self.keys(person) if key.startswith("work_failed:")}

    def route(self, actor, on=True):
        self.s.op("main", "proactive-route", actor, *([self.entries[actor]] if on else []))

    def fault(self, at, on=True):
        self.edit(("UPDATE schedules SET status=? WHERE id=?", "failed" if on else "paused", self.schedules[at]))
        return f"automation:{self.schedules[at]}"


def issues(block):
    return {item["key"]: item["facts"] for item in block["watchdog"]["issues"]}


def prepare(w):
    """Nobody is told anything yet: the checks are off."""
    s = w.s
    for actor in (s.a, s.b, s.c, s.d):
        event, q = w.says(actor, f"你好，{actor[-3:]}")
        w.answer(q)
        s.finished(event)
        w.entries[actor] = s.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
    for actor in (s.a, s.b, s.d):
        w.route(actor)
    made, = s.turn(s.b, [schedule("create", goal=f"占位安排 {at}", trigger=FAR) for at in range(20)])
    w.schedules = [item["id"] for item in made]
    w.first = w.failed(s.a, "帮我整理资料甲", "把资料甲整理成一页")
    w.mine = w.failed(s.b, "SECRET-GOAL 机主的事", "机主自己的任务")


def each_once(ctx, w, peer):
    """The person and the owner are each told once; a later failure waits, also over a restart."""
    s = w.s
    own, body, q = w.notice("stopped_tasks")
    w.own = [(own, body)]
    w.tell(q, "停了：把资料甲整理成一页", peer)
    owner, body, q = w.notice()
    facts = issues(owner)
    ctx.equal("the owner is told of both Works that an error stopped", set(facts), {w.first[1], w.mine[1]})
    ctx.equal("the person is told of their own task, in their words, and that it can go on",
              [{**item, "stopped_at": "T" in item["stopped_at"]} for item in own["stopped_tasks"]],
              [{"task": "把资料甲整理成一页", "stopped_at": True, "where": "这个私聊", "can_continue": True}])
    fact = facts[w.mine[1]]
    ctx.equal("a failed Work is told by its codes and numbers alone",
              [set(fact), {**fact, "failed_at": "T" in fact["failed_at"]}],
              [FACTS, {"work_id": w.mine[0], "revision": int(w.mine[1].rsplit(":", 1)[1]), "origin": "user_message",
                       "owner": None, "conversation_id": w.entries[s.b], "stage": "activation",
                       "code": "LLMInvalidRequestError", "failed_at": True, "model_requests": 2, "resume_blocker": None}])
    stored = json.dumps([owner, s.rows("SELECT facts FROM watchdog_issues")], ensure_ascii=False)
    ctx.check("neither the goal nor the error's own words are in what is stored or told",
              "SECRET" not in stored and "整理" not in stored and "机主" not in stored)
    w.tell(q, "两件事停了：" + w.mine[1], peer)
    w.second = w.failed(s.a, "帮我整理资料乙")
    s.until(lambda: len(w.turns(s.a)) == 2)
    ctx.check("a second failure inside the least interval waits", w.quiet())


def once_more(ctx, w, peer):
    """After a restart: what was told stays told, and the later failure is told when its time comes."""
    s = w.s
    early = s.rows("SELECT count(*) FROM proactive_turns WHERE person=? AND started IS NOT NULL", s.a)
    own, body, q = w.notice("stopped_tasks")
    w.own.append((own, body))
    ctx.equal("a restart tells nobody again before that", early, [(1,)])
    (memory, chat, note), body, q = s.step(q, ("search_memory", {"query": "资料"}), ("read_chat", {"limit": 5}),
                                           ("set_short_note", {"slot": 1, "text": "x"}))
    ctx.equal("a notice about a person's own task reads nothing and changes nothing",
              [item.get("error") for item in (memory, chat, note)], ["report_only_source"] * 3)
    w.tell(q, "停了：帮我整理资料乙", peer)
    owner, _, q = w.notice()
    ctx.equal("the owner's next notice holds the new failure alone", set(issues(owner)), {w.second[1]})
    w.tell(q, "又一件停了：" + w.second[1], peer)
    ctx.equal("each notice of the person names the one task that is new",
              [[item["task"] for item in block["stopped_tasks"]] for block, _ in w.own],
              [["把资料甲整理成一页"], ["帮我整理资料乙"]])
    ctx.equal("the person and the owner got two messages each",
              [[text for to, text in w.sent if to == account] for account in ("200", "201")],
              [["停了：把资料甲整理成一页", "停了：帮我整理资料乙"],
               ["两件事停了：" + w.mine[1], "又一件停了：" + w.second[1]]])
    material = json.dumps([block for block, _ in w.own], ensure_ascii=False)
    ctx.check("the person's notice holds no number, no code and nothing of anybody else",
              not any(word in material for word in (w.first[0], w.mine[0], "机主", "rejected", "revision", "SECRET")))
    ctx.witness(OWN + "test_the_person_and_the_owner_are_each_told_once",
                "the owner is told of both Works that an error stopped",
                "the person is told of their own task, in their words, and that it can go on",
                "neither the goal nor the error's own words are in what is stored or told",
                "a second failure inside the least interval waits", "a restart tells nobody again before that",
                "the owner's next notice holds the new failure alone",
                "each notice of the person names the one task that is new",
                "the person and the owner got two messages each",
                "the person's notice holds no number, no code and nothing of anybody else")
    ctx.witness(OWN + "test_the_notice_turn_can_only_send",
                "a notice about a person's own task reads nothing and changes nothing",
                "the person and the owner got two messages each")
    ctx.check("nothing is told a third time", w.quiet() and w.works(s.b) == {w.first[1], w.mine[1], w.second[1]})
    ctx.witness(FAILED + "test_runtime_failure_is_told_once",
                "the owner is told of both Works that an error stopped",
                "a failed Work is told by its codes and numbers alone",
                "neither the goal nor the error's own words are in what is stored or told",
                "the owner's next notice holds the new failure alone", "nothing is told a third time")

    event = s.human("继续第一件", s.a)
    body, q = s.take(lambda body: "继续第一件" in json.dumps(body["messages"], ensure_ascii=False))
    chat = json.dumps(body["messages"], ensure_ascii=False)
    (resumed,), _, q = s.step(q, task("resume", id=w.first[0]))
    w.answer(q, "好")
    s.finish(s.woken(w.first[0]))
    s.until(lambda: s.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", w.first[0]))
    ctx.equal("a person who says so goes on with the task that stopped", resumed["work_id"], w.first[0])
    s.finished(event)
    shown = "the person's next turn shows what the notice said and the task it was about"
    ctx.equal(shown, ["停了：把资料甲整理成一页" in chat, w.first[0] in chat], [True, True])
    ended = "the task they go on with is queued by their word, and ends completed"
    ctx.equal(ended, [resumed["status"], s.rows("SELECT status FROM work_nodes WHERE id=?", w.first[0])],
              ["queued", [("completed",)]])
    ctx.witness(OWN + "test_continue_after_the_notice_goes_on_with_the_task",
                "a person who says so goes on with the task that stopped", shown, ended)


def unreachable(w):
    """Failures of people who cannot be told, and of Yuki's own Work, while the checks are off."""
    s = w.s
    w.edit(("DELETE FROM watchdog_issues WHERE person=? AND issue_key LIKE 'own\\_%' ESCAPE '\\'", s.a),
           ("DELETE FROM proactive_turns WHERE person=?", s.a))
    e = f"00000000-0000-4000-8000-{418:012x}"
    s.op("person", "create", e)
    s.handles[e] = s.op("account", "open", "qq", "schedule", "204", 1, "--person", e, "--start", 1)
    stock = [w.failed(actor, f"帮我办 {actor[-3:]}")[1] for actor in (s.c, s.d, e)]
    w.route(s.d, False)
    w.edit(("UPDATE persons SET enabled=0 WHERE id=?", e))
    run = s.op("main", "trigger", SELF, "own-work", json.dumps({"text": "own-work."}))["execution"]
    _, q = s.take(lambda body: "own-work." in json.dumps(body["messages"]))
    (started,), _, q = s.step(q, task("start", goal="Yuki 自己的事"))
    w.drop(q, run)
    return e, stock, w.key(started["work_id"])


def recipients(ctx, w, peer, e, stock, self_key):
    s = w.s
    before = len(w.sent)
    owner, _, q = w.notice()
    facts = issues(owner)
    ctx.equal("every failure that was there already is told in one notice, Yuki's own among them",
              [set(facts), facts[self_key]["origin"]], [{*stock, self_key}, "self_initiative"])
    w.tell(q, "这几件停了", peer)
    s.until(lambda: w.turns(s.d) == [("pending", "route_paused", 0)])
    ctx.check("nobody who cannot be reached costs a request", w.quiet() and len(w.sent) == before + 1)
    for name, person, turns in (("route", s.c, [("pending", "route_none", 0)]),
                                ("paused", s.d, [("pending", "route_paused", 0)]), ("disabled", e, [])):
        check = f"the notice of a person without a way to be told ({name}) stays as it is"
        ctx.equal(check, w.turns(person), turns)
        ctx.witness(OWN + f"test_without_a_way_to_reach_the_person_nothing_is_bought[{name}]", check,
                    "nobody who cannot be reached costs a request",
                    "every failure that was there already is told in one notice, Yuki's own among them")
    ctx.equal("a failure the owner had heard of is no news to the person who asked",
              [w.turns(s.a), {key for key in w.keys(s.a) if key.startswith("own_")}], [[], set()])
    ctx.witness(OWN + "test_failures_from_before_this_release_stay_quiet",
                "a failure the owner had heard of is no news to the person who asked")
    w.edit(("UPDATE proactive_routes SET enabled=1 WHERE person=?", s.d),
           ("UPDATE persons SET enabled=0 WHERE id=?", s.d))
    s.until(lambda: w.turns(s.d)[0][0] == "finished")
    ctx.equal("somebody disabled before the notice starts is not told",
              [w.turns(s.d), w.quiet(), len(w.sent)], [[("finished", "recipient_disabled", 0)], True, before + 1])
    ctx.witness(OWN + "test_a_person_disabled_before_the_turn_is_not_told",
                "somebody disabled before the notice starts is not told")

    s.op("person", "set-admin", s.c, "true")
    s.until(lambda: w.turns(s.c, "watchdog") == [("pending", "route_none", 0)])
    ctx.equal("a new superuser is to be told every failure that is still open", w.works(s.c), w.works(s.b))
    s.op("person", "set-admin", s.c, "false")
    s.until(lambda: not w.works(s.c))
    ctx.equal("a person who no longer is one keeps none of them, and the owner heard nothing twice",
              [w.works(s.c), len(w.sent), {*stock, self_key} <= w.works(s.b)], [set(), before + 1, True])
    ctx.witness(FAILED + "test_stock_is_told_once_per_person_and_only_to_superusers",
                "every failure that was there already is told in one notice, Yuki's own among them",
                "a new superuser is to be told every failure that is still open",
                "a person who no longer is one keeps none of them, and the owner heard nothing twice")


def reports(ctx, w, peer):
    """What a notice may do, and what keeps one waiting."""
    s = w.s
    key = w.fault(0)
    block, _, q = w.notice()
    works = s.rows("SELECT count(*) FROM work_nodes")
    results, _, q = s.step(
        q, task("start", goal="修复"), task("resume", id=w.mine[0]), ("message_task", {"id": w.mine[0], "text": "修"}),
        ("set_short_note", {"slot": 1, "text": "x"}), schedule("pause", id=w.schedules[1]),
        ("run_command", {"command": "true"}), ("send", {"text": "群里说", "target": {"person_id": s.a}}))
    ctx.equal("a notice to the owner manages, changes and runs nothing, and sends to nobody else",
              [item.get("error") for item in results],
              ["work_control_unavailable"] * 3 + ["report_only_source"] * 3 + ["permission_denied"])
    count = len(w.sent)
    w.tell(q, "提醒 " + key, peer)
    ctx.equal("it sends its one message and makes no Work",
              [set(issues(block)), len(w.sent) - count, s.rows("SELECT count(*) FROM work_nodes")], [{key}, 1, works])
    ctx.witness(INCIDENT + "test_notice_turn_only_reports",
                "a notice to the owner manages, changes and runs nothing, and sends to nobody else",
                "it sends its one message and makes no Work")

    w.route(s.b, False)
    key = w.fault(1)
    w.last(s.b, "pending", "route_paused", 0)
    stamp = s.rows("SELECT updated FROM proactive_turns WHERE state='pending' AND person=?", s.b)
    still = w.quiet()
    ctx.equal("a paused route costs no request, and each check leaves its turn as it is",
              [still, s.rows("SELECT updated FROM proactive_turns WHERE state='pending' AND person=?", s.b)], [True, stamp])
    w.route(s.b)
    block, _, q = w.notice()
    ctx.equal("the notice comes once the route is open again", set(issues(block)), {key})
    w.tell(q, "提醒 " + key, peer)
    ctx.witness(INCIDENT + "test_paused_route_pays_nothing_and_resumes",
                "a paused route costs no request, and each check leaves its turn as it is",
                "the notice comes once the route is open again")

    _, q = w.says(s.b, "我先说一句")
    key = w.fault(2)
    w.last(s.b, "pending", "conversation_busy", 0)
    ctx.check("a notice does not interrupt a chat that is under way", w.quiet(1.3))
    w.answer(q, "好")
    block, _, q = w.notice()
    ctx.equal("the notice comes once the chat is free", set(issues(block)), {key})
    w.tell(q, "提醒 " + key, peer)
    ctx.witness(INCIDENT + "test_busy_conversation_keeps_the_turn_pending",
                "a notice does not interrupt a chat that is under way", "the notice comes once the chat is free")


def reading(ctx, w, peer):
    """One batch of every read, and a send that asks for a sticker too, in the notice's own turn."""
    s = w.s
    for at in range(3):
        event, q = w.says(s.b, "很长的消息" * 600 + str(at))
        w.answer(q, "好")
        s.finished(event)
    count = len(w.sent)
    w.fault(19)
    _, _, q = w.notice()
    results, _, q = s.step(q, *READS)
    w.tell(q, "看门狗提醒：runtime_work 停了", peer, sticker={"goal": "担心"})
    every = "a notice may make every read in one batch, and each has its result"
    ctx.equal(every, [len(results), [name for (name, _), found in zip(READS, results)
                                     if found.get("error") in ("report_only_source", "work_control_unavailable")]],
              [len(READS), []])
    once = "its message that asks for a sticker is sent once, and the notice is told"
    ctx.equal(once, [w.turns(s.b)[-1], len(w.sent) - count, s.rows(
        "SELECT count(*) FROM social_outbound WHERE namespace=(SELECT execution FROM proactive_turns WHERE person=? "
        "ORDER BY rowid DESC LIMIT 1)", s.b)], [("finished", None, 1), 1, [(1,)]])
    ctx.witness(INCIDENT + "test_every_read_tool_and_a_sticker_send_work_in_a_proactive_turn", every, once)


def retries(ctx, w, peer):
    """A notice that told nothing is tried once more, and then waits for something new."""
    s = w.s

    def refused_send(q):
        (result,), _, q = s.step(q, ("send", {"text": "提醒", "reply_to": 999999}))
        ctx.equal("a send that answers no message of this chat is refused", "error" in result, True)
        w.answer(q, "发不出去")

    ways = (("model", 3, "rejected", lambda q: q.put(REFUSED), "test_failed_notice_is_retried_once_then_waits_for_next_batch"),
            ("no_send", 5, "no_delivery", lambda q: w.answer(q, "看门狗提醒：停了"),
             "test_a_turn_without_a_delivered_send_is_not_told[no_send]"),
            ("refused_send", 7, "no_delivery", refused_send,
             "test_a_turn_without_a_delivered_send_is_not_told[refused_send]"))
    for name, at, reason, act, node in ways:
        count = len(w.sent)
        lost = w.fault(at)
        seen = []
        for attempt in (1, 2):
            block, _, q = w.notice()
            seen.append(set(issues(block)))
            act(q)
            w.last(s.b, "failed", reason, attempt)
        twice = f"a notice that told nothing ({name}) is tried once more and then left"
        ctx.equal(twice, [seen, w.quiet(3.3), len(w.sent) - count], [[{lost}, {lost}], True, 0])
        new = w.fault(at + 1)
        block, _, q = w.notice()
        both = f"the next notice after that ({name}) tells the old and the new"
        ctx.equal(both, set(issues(block)), {lost, new})
        w.tell(q, "提醒 " + new, peer)
        ctx.witness(INCIDENT + node, twice, both)


def split(ctx, w, peer):
    """A send that reached the person in part is not repeated."""
    s = w.s
    for whole, at in ((False, 9), (True, 11)):
        w.fault(at)
        _, _, q = w.notice()
        if whole:
            s.number += 1
            call = f"node-call-{s.number}"
            w.answer(q, calls=[(call, "send", {"text": "FULL"})])
            w.locator += 1
            s.deliver(peer, "send_private_msg", w.locator)
            _, q = s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))
        s.number += 1
        call = f"node-call-{s.number}"
        w.answer(q, calls=[(call, "send", {"text": "FIRST\nLOSE"})])
        w.locator += 1
        parts = [json.dumps(s.deliver(peer, "send_private_msg", w.locator), ensure_ascii=False)]
        lost = s.outgoing(peer)
        parts.append(json.dumps(lost["params"], ensure_ascii=False))
        peer.send({"echo": lost["echo"], "status": "failed", "retcode": 100, "data": None})
        _, q = s.take(lambda body: any(m.get("tool_call_id") == call for m in body["messages"]))
        w.answer(q, "说完了")
        w.over(s.b)
        turn, state, reason, result = s.rows(
            "SELECT id,state,reason,result FROM proactive_turns WHERE person=? ORDER BY rowid DESC LIMIT 1", s.b)[0]
        sends = json.loads(result)["deliveries"]
        partial = [[part["status"] for part in item["parts"]] for item in sends if item["status"] == "partial"]
        name = f"a send that failed half way{' after a whole one' if whole else ''} is settled from its receipts"
        ctx.equal(name, ["FIRST" in parts[0], "LOSE" in parts[1], state, reason, len(sends), partial],
                  [True, True, "finished" if whole else "unknown", None if whole else "partial_delivery",
                   1 + whole, [["succeeded", "failed"]]])
        w.edit(("UPDATE proactive_turns SET state='running',reason=NULL,result=NULL WHERE id=?", turn))
        w.over(s.b)
        again = s.rows("SELECT state,result FROM proactive_turns WHERE id=?", turn)[0]
        same = f"settling it again{' after a whole one' if whole else ''} says the same and sends nothing"
        ctx.equal(same, [again[0], json.loads(again[1])["deliveries"], w.quiet()], [state, sends, True])
        new = w.fault(at + 1)
        block, _, q = w.notice()
        only = f"the next notice{' after a whole one' if whole else ''} tells the new problem alone"
        ctx.equal(only, set(issues(block)), {new})
        w.tell(q, "提醒 " + new, peer)
        ctx.witness(INCIDENT + f"test_split_send_settlement_and_restart[{whole}-failed]", name, same, only)


def again(ctx, w, peer):
    """A Work that goes on and fails again is a new problem; one given up is none."""
    s = w.s
    work, first = w.failed(s.b, "帮我核对清单", "核对清单")
    block, _, q = w.notice()
    ctx.equal("the owner's own failure is told", set(issues(block)), {first})
    w.tell(q, "停了 " + first, peer)
    _, q = w.says(s.b, "继续核对")
    _, _, q = s.step(q, task("resume", id=work))
    w.answer(q, "好")
    q = s.woken(work)
    _, _, q = s.step(q, ("read_chat", {"limit": 1}))
    w.drop(q, s.rows("SELECT execution FROM work_runs WHERE work=? ORDER BY rowid DESC LIMIT 1", work)[0][0])
    second = w.key(work)
    block, _, q = w.notice()
    ctx.equal("the same Work that fails again is told again", [second != first, set(issues(block))], [True, {second}])
    w.tell(q, "又停了 " + second, peer)
    s.until(lambda: first not in w.keys(s.b))
    ctx.check("the failure it went on from is over, the new one is open", second in w.keys(s.b))
    count = len(w.sent)
    s.one(s.b, task("cancel", id=work, text="不要了"))
    s.until(lambda: second not in w.keys(s.b))
    ctx.equal("a Work the owner gives up is told no more",
              [s.rows("SELECT status FROM work_nodes WHERE id=?", work), w.quiet(1.3), len(w.sent) - count],
              [[("cancelled",)], True, 0])
    ctx.witness(FAILED + "test_resume_closes_refailure_is_told_again_and_abandon_closes",
                "the owner's own failure is told", "the same Work that fails again is told again",
                "the failure it went on from is over, the new one is open", "a Work the owner gives up is told no more")


def superuser(ctx, w, peer):
    s = w.s
    count = len(w.sent)
    s.op("person", "set-admin", s.b, "false")
    s.until(lambda: not w.works(s.b))
    key = w.fault(13)
    ctx.equal("somebody who is no superuser is told of no problem", [w.quiet(), w.keys(s.b), len(w.sent) - count],
              [True, set(), 0])
    s.op("person", "set-admin", s.b, "true")
    block, _, q = w.notice()
    ctx.check("a superuser is told the problems there are now", key in issues(block))
    w.tell(q, "提醒 " + key, peer)
    s.op("person", "set-admin", s.b, "false")
    s.until(lambda: not w.keys(s.b))
    w.fault(14)
    ctx.equal("after that right is gone nothing more is told", [w.quiet(), w.keys(s.b), len(w.sent) - count],
              [True, set(), 1])
    ctx.witness(INCIDENT + "test_superuser_changes", "somebody who is no superuser is told of no problem",
                "a superuser is told the problems there are now", "after that right is gone nothing more is told")
    s.op("person", "set-admin", s.b, "true")
    _, _, q = w.notice()
    w.tell(q, "都告诉过了", peer)


def places(ctx, w, peer):
    """Where a stopped task can go on, and whether, are read when the notice starts. The least time between two notices
    is long here, and is over once what the last one started at is moved back."""
    s = w.s

    def later():
        w.edit(("UPDATE proactive_turns SET started=0 WHERE started IS NOT NULL AND state!='running'",))

    # The owner hears of all of it at the end.
    w.route(s.b, False)
    later()
    w.failed(s.a, "先停的")
    _, _, q = w.notice("stopped_tasks")
    w.tell(q, "停了：先停的", peer)
    keys = [w.failed(s.a, "群里的事，帮我看看", "群里的事", SPACE)[1]]
    lost, key = w.failed(s.a, "续不了的", "续不了的事")
    going, last = w.failed(s.a, "已经继续的", "已经继续的事")
    s.until(lambda: {"own_" + one for one in (*keys, key, last)} <= w.keys(s.a))
    waiting = sorted(state for state, _, _ in w.turns(s.a, "own_tasks"))
    _, q = w.says(s.a, "那件继续吧")
    _, _, q = s.step(q, task("resume", id=going))
    w.answer(q, "好")
    s.finish(s.woken(going))
    s.until(lambda: s.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", going))
    # A Work whose original run can no longer be proven refuses to go on.
    w.edit(("UPDATE work_admin_metadata SET generation=99 WHERE work=?", lost))
    later()
    block, _, q = w.notice("stopped_tasks")
    name = "a notice says where each task can go on and whether it can, and leaves out one that went on meanwhile"
    ctx.equal(name, [waiting, sorted([item["task"], item["where"], item["can_continue"]] for item in block["stopped_tasks"])],
              [["finished", "pending"], sorted([["群里的事", "原来的群聊", True], ["续不了的事", "这个私聊", False]])])
    w.tell(q, "两件停了", peer)
    ctx.witness(OWN + "test_the_notice_says_where_and_whether_to_continue", name)
    w.route(s.b)
    _, _, q = w.notice()
    w.tell(q, "这几件也停了", peer)


def merged(ctx, w, peer):
    """Problems that come inside the least interval are told together, and only while they last."""
    s = w.s
    first = w.fault(15)
    block, _, q = w.notice()
    ctx.equal("the first problem is told alone", set(issues(block)), {first})
    w.tell(q, "提醒 " + first, peer)
    keys = set()
    for at in (16, 17, 0):
        if at == 0:
            w.edit(("INSERT INTO work_suspensions SELECT ?,'shutdown_failed'", w.mine[0]))
            keys.add("work_suspended:" + w.mine[0])
        else:
            keys.add(w.fault(at))
        s.until(lambda: keys <= w.keys(s.b))
    early = s.rows("SELECT count(*) FROM proactive_turns WHERE state!='pending' AND started IS NOT NULL AND person=? "
                   "AND created>=(SELECT opened FROM watchdog_issues WHERE person=? AND issue_key=?)", s.b, s.b, first)
    block, _, q = w.notice()
    ctx.equal("three problems of three checks inside the interval make one notice",
              [early, block["watchdog"]["issues_total"], set(issues(block))], [[(1,)], 3, keys])
    w.tell(q, "提醒三件", peer)
    ctx.witness(INCIDENT + "test_new_issues_inside_the_min_interval_are_merged", "the first problem is told alone",
                "three problems of three checks inside the interval make one notice")

    count = len(w.sent)
    key = w.fault(18)
    w.last(s.b, "pending", None, 0)
    w.fault(18, on=False)
    w.last(s.b, "finished", "cleared_before_start", 0)
    ctx.equal("a problem over before its notice starts is not told, and stays registered as untold",
              [w.quiet(1.3), len(w.sent) - count,
               s.rows("SELECT turn FROM watchdog_issues WHERE person=? AND issue_key=?", s.b, key)], [True, 0, [(None,)]])
    w.fault(18)
    block, _, q = w.notice()
    ctx.equal("the same problem back within the window is told", set(issues(block)), {key})
    w.tell(q, "提醒 " + key, peer)
    ctx.witness(INCIDENT + "test_cleared_before_start_says_nothing",
                "a problem over before its notice starts is not told, and stays registered as untold")
    ctx.witness(INCIDENT + "test_cleared_before_start_and_back_within_the_window_is_told",
                "a problem over before its notice starts is not told, and stays registered as untold",
                "the same problem back within the window is told")


def storage(ctx, w, peer):
    """The store of paid answers nears its size: which failed Work holds how much, and what giving it up changes."""
    s = w.s
    work = w.second[0]
    block, _, q = w.notice()
    said = issues(block)
    near = said["protocol_storage_near_cap"]
    ctx.equal("a store near its size is told with the failed Work that holds a part of it",
              [set(said), w.second[1] in w.keys(s.b), "protocol_storage_capacity" in w.keys(s.b), near["usage_bytes"],
               near["cap_bytes"], [[item["work_id"], item["held_bytes"], item["exclusive_bytes"]]
                                   for item in near["failed_holders"]], near["failed_only_bytes"]],
              [{"protocol_storage_near_cap"}, True, False, 900, 1000, [[work, 100, 100]], 100])
    w.tell(q, "快满了", peer)
    s.one(s.a, task("cancel", id=work, text="不要了"))
    s.until(lambda: w.second[1] not in w.keys(s.b))
    ctx.equal("giving the Work up ends its own problem; the store's stays while it is near its size",
              ["protocol_storage_near_cap" in w.keys(s.b),
               s.rows("SELECT count(*) FROM work_protocol_refs WHERE owner=?", work)], [True, [(0,)]])
    ctx.witness(FAILED + "test_storage_holders_and_failed_issue_are_separate",
                "a store near its size is told with the failed Work that holds a part of it",
                "giving the Work up ends its own problem; the store's stays while it is near its size")

    before = [bool(w.turns(s.b)), bool(w.keys(s.b))]
    s.op("privacy", "forget", "forget-notified", s.b)
    ctx.equal("forgetting a person who was told removes their notices and problems",
              [before, w.turns(s.b), w.keys(s.b)], [[True, True], [], set()])
    ctx.witness(INCIDENT + "test_forgetting_a_notified_person_removes_the_watchdog_rows",
                "forgetting a person who was told removes their notices and problems")


def run(ctx, helpers, model):
    from tests.harness import storage_nodes, watchdog_review

    watchdog_review.upgraded(ctx)
    w = Watch(ctx, helpers, model)
    with w.boot(0), w.peer() as peer:
        w.s.group(peer)
        prepare(w)
    with w.boot(1, pause=15), w.peer() as peer:
        each_once(ctx, w, peer)
    with w.boot(1, pause=15), w.peer() as peer:
        once_more(ctx, w, peer)
    with w.boot(0), w.peer():
        stock = unreachable(w)
    with w.boot(1), w.peer() as peer:
        recipients(ctx, w, peer, *stock)
        reports(ctx, w, peer)
        reading(ctx, w, peer)
        retries(ctx, w, peer)
        split(ctx, w, peer)
        again(ctx, w, peer)
        superuser(ctx, w, peer)
    with w.boot(1, pause=600), w.peer() as peer:
        places(ctx, w, peer)
    with w.boot(1, window=30, pause=8), w.peer() as peer:
        merged(ctx, w, peer)
    watchdog_review.run(ctx, w)
    storage_nodes.run(ctx, w)
    # What a stopped Work of a's holds, beside something that no failed Work holds.
    w.edit(*(("INSERT INTO work_protocol_objects VALUES(?,'{}',?,0)", name, size)
             for name, size in (("held", 100), ("other", 800))),
           ("INSERT INTO work_protocol_refs VALUES('held',?,'work')", w.second[0]),
           ("INSERT INTO work_protocol_refs VALUES('other','no-failed-work','reader')",))
    with w.boot(1, WORK_PROTOCOL_TOTAL_MAX_BYTES="1000"), w.peer() as peer:
        storage(ctx, w, peer)
    ctx.write("watchdog-nodes.json", {"sent": [to for to, _ in w.sent], "turns": w.s.rows(
        "SELECT kind,state,reason,attempts FROM proactive_turns ORDER BY rowid")})
