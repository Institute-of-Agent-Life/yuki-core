"""What upstream asks of the protocol storage of failed Works: the superuser is told who holds how much, gives one up,
and what nobody holds any more is kept for a day before the collector frees it.

The failed Works are real ones whose model request the loopback service refuses. As upstream does, the protocol objects
they hold, and their age, are written into the store."""
import json
from urllib.request import urlopen

from tests.harness.abandon_nodes import GONE, STORAGE, SUPERUSER, cancel, hold, read
from tests.harness.schedule_nodes import SELF, task
from tests.harness.watchdog_nodes import issues

DAY = 86_400_000
KB = 1024
HOLDER = {"work_id", "parent_work_id", "revision", "origin", "owner", "conversation_id", "reason", "failed_at",
          "model_requests", "held_bytes", "exclusive_bytes"}


def sums(s, failed):
    """Independent arithmetic over the objects and who holds them, compared with the facts of the notice."""
    sizes = dict(s.rows("SELECT digest,bytes FROM work_protocol_objects"))
    owners = {}
    for name, kind, owner in s.rows("SELECT object,kind,owner FROM work_protocol_refs"):
        owners.setdefault(name, set()).add((kind, owner))
    held = {work: sum(sizes[name] for name, who in owners.items() if ("work", work) in who) for work in failed}
    sole = {work: sum(sizes[name] for name, who in owners.items() if who == {("work", work)}) for work in failed}
    only = sum(sizes[name] for name, who in owners.items() if all(kind == "work" and owner in failed for kind, owner in who))
    return held, sole, only, sum(sizes.values())


def yuki(w, goal, *calls):
    """A task Yuki began by herself in the group, up to the request after `calls`; its run, Work and next request."""
    s = w.s
    s.number += 1
    text = f"自己看看 {s.number}."
    run = s.op("main", "trigger", SELF, text, json.dumps({"text": text}))["execution"]
    _, q = s.take(lambda body: text in json.dumps(body["messages"], ensure_ascii=False))
    (started, *_), _, q = s.step(q, task("start", goal=goal), *calls)
    return run, started["work_id"], q


def state(s):
    """Every Work's status and revision and every reference: what a notice must not move."""
    return [s.rows("SELECT w.id,w.status,r.revision FROM work_nodes w JOIN personal_work_revisions r ON r.work=w.id ORDER BY 1"),
            s.rows("SELECT * FROM work_protocol_refs ORDER BY 1,2,3")]


def stock(w):
    """Three failed Works of the superuser's, one of Yuki's from an earlier session of the group, and a live one."""
    s = w.s
    works = [w.failed(s.b, f"帮我办 {name}", f"SECRET-GOAL-{name}")[0] for name in ("账单", "照片", "周报")]
    run, own, q = yuki(w, "SECRET-GOAL-SELF")
    w.drop(q, run)
    before = s.rows("SELECT w.status,m.generation FROM work_nodes w JOIN main_windows m ON m.conversation=w.entry WHERE w.id=?", own)
    event = s.human("/ai new", s.b, "700")
    s.until(lambda: s.rows("SELECT 1 FROM main_controls WHERE event=?", event))
    after = s.rows("SELECT w.status,m.generation FROM work_nodes w JOIN main_windows m ON m.conversation=w.entry WHERE w.id=?", own)
    w.ctx.equal("a new session of the group leaves the failed Work of the one before", after,
                [(status, number + 1) for status, number in before])
    _, live, q = yuki(w, "SECRET-GOAL-LIVE")
    s.number += 1
    w.answer(q, calls=[(f"node-call-{s.number}", "wait", {"for": [{"seconds": 3600}]})])
    s.until(lambda: s.rows("SELECT 1 FROM work_waits WHERE work=? AND state='armed'", live))
    return works, own, live


def near(w):
    """The notice that tells of the storage; one of something else is told on the way."""
    for _ in range(4):
        block, _, q = w.notice()
        said = issues(block)
        if "protocol_storage_near_cap" in said:
            return block, said["protocol_storage_near_cap"], q
        w.tell(q, "提醒", w.wire)
    raise AssertionError("no notice told of the storage")


def checked(w):
    """What the watchdog says of its own checks."""
    with urlopen("http://" + w.s.svc.address + "/healthz", timeout=5) as response:
        return json.load(response)["watchdog"]["check_errors"]


def run(ctx, w):
    s = w.s
    w.edit(("DELETE FROM work_protocol_refs",), ("DELETE FROM work_protocol_objects",))
    with w.boot(0), w.peer():
        (a, b, c), own, live = stock(w)
        failed = (a, b, c, own)
        names = {work: name for work, name in zip((*failed, live), ("A", "B", "C", "SELF", "live"))}
        for work, name, size in ((a, "pad-A", 300), (b, "pad-B", 200), (c, "pad-C", 100), (own, "pad-SELF", 250),
                                 (a, "shared-A", 50), (live, "shared-A", 50), (own, "shared-SELF", 30),
                                 (live, "shared-SELF", 30), (b, "shared-failed", 40), (c, "shared-failed", 40)):
            hold(s, work, name, size * KB)
    keys = {w.key(work) for work in failed}
    with w.boot(1), w.peer() as w.wire:
        block, _, q = w.notice()
        below = "below the warn line the failed Works are told in one notice, and nothing of storage"
        ctx.equal(below, [keys <= set(issues(block)), any(key.startswith("protocol_storage") for key in w.keys(s.b))],
                  [True, False])
        w.tell(q, "这几件停了", w.wire)
    held, sole, only, used = sums(s, failed)
    before = state(s)
    with w.boot(1, WORK_PROTOCOL_TOTAL_MAX_BYTES=str(int(used / 0.9))), w.peer() as w.wire:
        block, facts, q = near(w)
        w.tell(q, "快满了", w.wire)
        holders = facts["failed_holders"]
        told = "near its limit the store's holders are told in the order of what they hold, with the exact sums"
        ctx.equal(told, [[names.get(item["work_id"]) for item in holders],
                         {item["work_id"]: (item["held_bytes"], item["exclusive_bytes"]) for item in holders},
                         facts["failed_holders_total"], facts["failed_only_bytes"], facts["usage_bytes"]],
                  [["A", "SELF", "B", "C"], {work: (held[work], sole[work]) for work in failed}, 4, only, used])
        each = "every holder is named by its Work, where it is from and why it failed, and never by its goal"
        ctx.equal(each, [all(set(item) == HOLDER for item in holders),
                         {item["work_id"]: (item["revision"], item["conversation_id"]) for item in holders},
                         {names[item["work_id"]]: item["origin"] for item in holders},
                         "估算" in facts["reclaim_note"] and "不保证" in facts["reclaim_note"],
                         "SECRET" in json.dumps(block, ensure_ascii=False)],
                  [True, {work: s.rows("SELECT r.revision,w.entry FROM work_nodes w JOIN personal_work_revisions r "
                                       "ON r.work=w.id WHERE w.id=?", work)[0] for work in failed},
                   {"A": "user_message", "B": "user_message", "C": "user_message", "SELF": "self_initiative"}, True, False])
        still = "the notice moves no Work and no reference"
        ctx.equal(still, state(s) == before, True)

        w.edit(("UPDATE work_protocol_objects SET bytes=bytes+0.5 WHERE digest='pad-B'",))
        s.until(lambda: "works" in checked(w))
        blind = "a check of the storage that fails leaves the open problem open, and the checks go on"
        ctx.equal(blind, [w.quiet(), "protocol_storage_near_cap" in w.keys(s.b)], [True, True])
        w.edit(("UPDATE work_protocol_objects SET bytes=CAST(bytes AS INTEGER) WHERE digest='pad-B'",))
        s.until(lambda: not checked(w))

        def gives_up(work, text):
            revision = s.rows("SELECT revision FROM personal_work_revisions WHERE work=?", work)[0][0]
            (shown,), (done,) = s.turn(s.b, [read(work)], [cancel(work, text=text)])
            status, now, reason = s.rows("SELECT w.status,r.revision,m.reason FROM work_nodes w JOIN personal_work_revisions r "
                                         "ON r.work=w.id LEFT JOIN work_admin_metadata m ON m.work=w.id WHERE w.id=?", work)[0]
            return [shown["status"], done.get("status"), status, now - revision, reason, refs(work)]

        def refs(work):
            return {name for name, in s.rows("SELECT object FROM work_protocol_refs WHERE owner=? AND kind='work'", work)}

        mine = "the superuser reads a failed Work in an ordinary turn and gives it up, and it lets go of what it held"
        ctx.equal(mine, gives_up(a, "主人同意放弃恢复"), ["failed", "cancelled", "cancelled", 1, "主人同意放弃恢复", set()])
        hers = "so with Yuki's own of the group's earlier session, whose reason is a fixed one"
        ctx.equal(hers, gives_up(own, "SECRET-TEXT 主人同意"), ["failed", "cancelled", "cancelled", 1, GONE, set()])
        others = "what another Work holds stays held"
        ctx.equal(others, [refs(live), refs(b), refs(c)],
                  [{"shared-A", "shared-SELF"}, {"pad-B", "shared-failed"}, {"pad-C", "shared-failed"}])

        def stored():
            return dict(s.rows("SELECT digest,bytes FROM work_protocol_objects"))

        full = stored()
        removed = s.op("media", "gc")["protocol_objects_removed"]
        grace = "what nobody holds any more is kept for a day"
        ctx.equal(grace, [removed, stored()], [0, full])
        w.edit(("UPDATE work_protocol_objects SET prepared=prepared-?", 2 * DAY))
        s.op("media", "gc")
        gone = "after that day exactly this is freed, and nothing somebody holds"
        ctx.equal(gone, [{name: full[name] for name in full.keys() - stored().keys()}, sum(full.values()) - sum(stored().values())],
                  [{"pad-A": 300 * KB, "pad-SELF": 250 * KB}, 550 * KB])
        s.turn(s.b, [cancel(b, text="不要了"), cancel(c, text="不要了")])
        s.until(lambda: "protocol_storage_near_cap" not in w.keys(s.b))
    ctx.witness(STORAGE + "test_failed_holders_are_told_and_the_owner_abandons_one", below, told, each, still, blind, mine,
                others, grace, gone)
    ctx.witness(SUPERUSER + "test_owner_abandons_an_old_group_self_failed_work_from_private", told, each, hers, others,
                grace, gone)
    limited(ctx, w, live)


def limited(ctx, w, live):
    """The day of grace lasts only while the store has room, and never for what came of an erased message."""
    s, names = w.s, {"old", "newer", "newest"}
    w.edit(("DELETE FROM work_protocol_refs",), ("DELETE FROM work_protocol_objects",))
    with w.boot(0, WORK_PROTOCOL_TOTAL_MAX_BYTES="1000"), w.peer():
        hold(s, live, "held", 400)
        w.edit(*(("INSERT INTO work_protocol_objects SELECT ?,'{}',300,prepared-? FROM work_protocol_objects WHERE digest='held'",
                  name, age) for age, name in enumerate(("newest", "newer", "old"))))
        removed = s.op("media", "gc")["protocol_objects_removed"]
        kept = {name for name, in s.rows("SELECT digest FROM work_protocol_objects")}
        ctx.equal("over the store's limit the oldest that nobody holds go first", [removed, kept],
                  [1, {"held", *names} - {"old"}])
        work = w.failed(s.b, "把这句话交给电脑", "以后要忘掉的事")[0]
        event, = s.rows("SELECT x.source FROM executions x JOIN work_runs r ON r.execution=x.id WHERE r.work=?", work)[0]
        w.edit(("INSERT INTO work_delegations(work,plugin,device,agent,relationship,scope,notify_turn_end,turn,state,created) "
                "VALUES(?,'agents','device','claude','delegate','{}',0,'t','failed',1)", work),
               ("INSERT INTO work_delegation_events(work,event_key,kind,object,fingerprint,late,received) "
                "VALUES(?,'progress','progress','newer','f',0,1)", work))
        kept = s.op("media", "gc")["protocol_objects_removed"]
        s.op("privacy", "erase", "forget-delegated", s.b, json.dumps([event]))
        ctx.equal("what a device said for an erased message goes at once, the rest of that day stays",
                  [kept, s.op("media", "gc")["protocol_objects_removed"],
                   {name for name, in s.rows("SELECT digest FROM work_protocol_objects")}], [0, 1, {"held", "newest"}])
    w.edit(("UPDATE work_nodes SET status='cancelled' WHERE id=?", work), ("DELETE FROM work_protocol_refs",), ("DELETE FROM work_protocol_objects",))
