"""P1 resident prefix and P2.1 episode index: the data contract the original Rust writer keeps.

Every fact is written by the owner's own memory writer inside an original Main execution; every
derived row only through the operator's memory resident / episodes / dream commands, which the
single writer applies. The model is a loopback recorder: no paid call, no real chat data. A few
fixture rows are changed directly while the owner is stopped, to stand for what a later merge,
rewrite, contest or day leaves behind, and a fixture trigger orders one write inside finish, after
it records a selection; each is named where it happens.
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from tests.harness import layer_nodes, skills
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

DERIVED = ["memory_dream_audiences", "memory_dream_runs", "memory_dream_sets", "memory_episode_indexes",
           "memory_resident_sets"]
READS = ["memory_read_redactions", "memory_reads"]
REVIEW = "tests/fixtures/CORE-068/domain-source-review.json"


def tables(o, names):
    return [r[0] for r in o.rows("SELECT name FROM sqlite_master WHERE type='table' AND name IN (%s) ORDER BY name"
                                 % ",".join("?" * len(names)), *names)]


def run(ctx):
    review = source_review(ctx)
    o = Owner(ctx, "layers", 66)
    ctx.equal("reader 67 adds the derived resident and episode index tables, the Dream runs and their staging",
              tables(o, DERIVED), DERIVED)
    ctx.equal("reader 67 adds the record of the facts each execution showed and of the executions redacted for it",
              tables(o, READS), READS)
    ctx.equal("reader 67 adds the episode title column without a default",
              [r[1:5] for r in o.rows("SELECT * FROM pragma_table_info('memory_facts') WHERE name='title'")],
              [("title", "TEXT", 0, None)])
    s = Scene(ctx, o)
    with Recorder() as model:
        s.model = model
        o.config(model, "root_tool_calls=96\n")
        s.start()
        rows = resident_rows(ctx, s)
        states = []
        first_run(ctx, s)
        prefix = resident_prefix(ctx, s, rows)
        watermark(ctx, s, states)
        compared_once(ctx, s, states)
        group_index(ctx, s)
        locked_plans(ctx, s, states)
        boundaries(ctx, s)
        derived_at_finish(ctx, s, states)
        resident_runs(ctx, s, states)
        shown_reads(ctx, s)
        forgotten_owner(ctx, s)
        counts = migration(ctx, s)
        ctx.write("dream-publication-boundary.json", publication_boundary(ctx, s))
        s.stop()
    # Upstream's own resident and episode-index scenes, on a store of their own.
    with Recorder() as model:
        layer_nodes.run(ctx, model)
    # Skills share the prompt's cached part and the night that rewrites it (EXT-048).
    with Recorder() as model:
        skills.run(ctx, model)
    ctx.write("resident-prefix-by-audience.json", prefix)
    ctx.write("memory-migration-counts.json", counts)
    ctx.write("domain-source-review.json", review)
    return {"format_version": 1, "machine": MACHINE, "transitions": states,
            "paid_calls": 0, "model_requests": s.requests()}


MACHINE = {
    "row": "one per audience: a private chat's person root (private:<root>) or a group (space:<space>)",
    "states": {"absent": "no row: the index is empty; a run"
                         " that defers, refuses or leaves the audience whole, or first sees it after begin, leaves an"
                         " empty row at the watermark its reads used",
               "unlocked": "Dream may compare its leavers once", "locked": "the owner holds the impressions"},
    "published": "a prompt reads the row, the core sets, the titles and the facts' states as the last finished run"
                 " left them; an edit since keeps the earlier ones beside it until the next finished run; a fact"
                 " withdrawn, contested or losing its evidence leaves at once and nothing takes its place",
    "events": {
        "show": "read only",
        "set": "owner impressions, all visible here, at most 10, no duplicate: absent|unlocked|locked -> locked, revision+1",
        "lock": "unlocked -> locked, revision+1; absent is refused (no_index_row)",
        "unlock": "locked -> unlocked, revision+1; absent is refused (no_index_row)",
        "generate": "read only: a plan with the owner, base revision, base lock and snapshot; never writes",
        "apply": "plan -> row when the owner is valid, the plan's snapshot is the one the core generates now, the"
                 " lock and revision equal the plan's,"
                 " the row is unlocked and the core's own fields equal what it generates at that snapshot; only the"
                 " selection is the owner's; a kept impression keeps its source and since; an edited plan locks the"
                 " row; revision+1. An outside plan, naming neither base lock nor pool, is held to the revision, the"
                 " unlocked row and the facts visible now",
        "dream_begin": "one running run with the fact snapshot; registers every audience with a row and every"
                       " audience with a new episode, shown or hidden only reversibly, found from the read"
                       " watermark; records each one's revision, lock, the watermark its reads use and a digest of"
                       " its leavers, pool and room as the comparator reads them; registers each due group with its"
                       " set's revision, kept facts and unseen candidates; returns the pools, rooms and candidates."
                       " The staging holds that base and nothing derived",
        "dream_stage": "one transaction: records the caller's choices for audiences and groups the run registered,"
                       " the offered prefix, the selection and whether a reason was given, never the reason; one"
                       " naming anything else is refused whole; no reader reads it",
        "dream_finish": "one transaction: records the choices it names, then derives every registered audience's"
                        " row from the facts as they are now with its selection, at the snapshot: window of 15,"
                        " leavers compared once (unlocked: the selection over the pool, within the room; locked:"
                        " archived), months. An audience whose owner, lock, revision or comparison inputs moved since"
                        " begin is left whole; one deferred, refused or left whole, and one first seen after begin,"
                        " keeps the watermark its reads used. Each chosen group: an owner change since begin refuses"
                        " it; nothing offered keeps its kept facts; otherwise a choice among begin's kept facts and"
                        " an offered prefix of begin's unseen candidates, moving its considered watermark through the"
                        " last offered one only. A failed run publishes nothing; a finished run takes no second"
                        " finish",
    },
    "guards": ["owner", "revision", "lock", "comparison_inputs", "room", "snapshot", "plan_fields", "visible_now",
               "at_most_10", "no_duplicate", "selection_from_pool", "registered", "one_transaction"],
}


class Scene:
    def __init__(self, ctx, o):
        self.ctx, self.o, self.keys, self.labels = ctx, o, 0, {}

    def send(self, text, group=None, account=None):
        o = self.o
        o.seq += 1
        frame = {"source": "layers-" + str(o.seq), "account": (account or o.user)["account"],
                 "bot_stage": o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": 100 * o.seq, "observed": 100 * o.seq,
                 "segments": [{"type": "text", "text": text}]}
        if group:
            frame["space"] = group
        return o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), "--accept")["event"]

    def turn(self, text, group=None, account=None):
        event = self.send(text, group, account)
        wire, q = self.o.wire(self.model)
        execution = self.o.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
        entry = self.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]
        return {"event": event, "execution": execution, "entry": entry, "wire": wire, "q": q, "text": text}

    def done(self, t):
        reply(t["q"], "NO_REPLY")
        self.o.finished(t["event"])

    def fact(self, t, subject, body, kind="fact", day=None, actor=None, importance=None):
        self.keys += 1
        metadata = {"kind": kind}
        if importance is not None:
            metadata["importance"] = importance
        if day:
            metadata["valid_from"] = day
        edit = {"action": "add", "subject": subject, "fact_key": "layers-" + str(self.keys), "body": body,
                "metadata": metadata, "evidence": [{"kind": "event", "id": t["event"], "quote": t["text"]}]}
        fid = self.o.op("memory", "edit", t["execution"], actor or self.o.actor, "layers-" + str(self.keys),
                        json.dumps(edit, ensure_ascii=False), "--admin")["fact"]
        return self.o.rows("SELECT number FROM memory_facts WHERE id=?", fid)[0][0]

    def command(self, text):
        """A private `/ai memory add`: the fact it creates and the command's own event."""
        event = self.send(text)
        number = self.o.until(lambda: self.o.rows(
            "SELECT f.number FROM memory_facts f JOIN memory_command_events c ON c.execution=f.created_execution"
            " WHERE c.event=?", event))[0][0]
        return number, event

    def mem(self, *args):
        return self.o.op("memory", *args)

    def refused(self, name, *args):
        return self.o.svc.command("operator", "memory", *map(str, args), accepted=False, name=name)

    def row(self, owner_kind, owner_id):
        found = self.o.rows("SELECT recent,memorable,months,through,locked,revision FROM memory_episode_indexes"
                            " WHERE owner_kind=? AND owner_id=?", owner_kind, owner_id)
        if not found:
            return None
        recent, memorable, months, through, locked, revision = found[0]
        return {"recent": json.loads(recent), "memorable": [m["fact_id"] for m in json.loads(memorable)],
                "months": json.loads(months), "through": through, "locked": bool(locked), "revision": revision}

    def owners(self):
        return sorted(k + ":" + i for k, i in self.o.rows("SELECT owner_kind,owner_id FROM memory_episode_indexes"))

    def core_set(self, space):
        return self.mem("resident", "show", "--space", space)["core_set"]

    def requests(self):
        return self.o.rows("SELECT count(*) FROM model_requests")[0][0]

    def sql(self, *statements):
        with closing(sqlite3.connect(self.o.svc.data / "core.sqlite")) as db:
            for statement, args in statements:
                db.execute(statement, args)
            db.commit()

    def start(self):
        self.live = self.o.svc.running()
        self.live.__enter__()

    def stop(self):
        live, self.live = self.live, None
        live.__exit__(None, None, None)


def person(pid):
    return {"kind": "person", "person": pid, "space": None, "visibility": None, "entry": None}


def group(space):
    return {"kind": "group", "person": None, "space": space, "visibility": None, "entry": None}


def own(visibility, entry=None):
    return {"kind": "self", "person": None, "space": None, "visibility": visibility, "entry": entry}


def system(wire):
    return wire["messages"][0]["content"]


def runtime(wire):
    return "".join(m["content"] for m in wire["messages"]
                   if m["role"] == "user" and "<runtime_context>" in str(m["content"]))


def label(kind, owner):
    return kind + ":" + owner


def publish(s, episodes=None):
    """One finished Dream run: everything written before it may now be shown."""
    run = begin(s)
    finish(s, run["run"], episodes=episodes)
    return run


def resident_rows(ctx, s):
    """Fail condition 1's facts and core sets, all written before the first Dream run."""
    o = s.o
    # Facts about SELF, the group and other members are explicit administration: Alice is the administrator.
    o.op("person", "set-admin", o.actor, "true")
    t = s.turn("我叫 Alice，私聊暗号是蓝色鲸鱼。")
    s.private_entry, s.private_event = t["entry"], t["event"]
    s.alice = o.rows("SELECT coalesce(current_root,id) FROM persons WHERE id=?", o.actor)[0][0]
    secret_self = s.fact(t, own("private", t["entry"]), "只在 Alice 私聊里守的约定：蓝色鲸鱼")
    private_principle = s.fact(t, own("global"), "说话简洁，暗号蓝色鲸鱼")
    s.days, s.episodes = {}, []
    for day in range(1, 16):
        number = s.fact(t, person(o.actor), "和 Alice 的第%d件事" % day, "episode", "2026-11-%02d" % day)
        s.episodes.append(number)
        s.days[number] = day
    s.done(t)
    # Alice asks to be remembered through the normal private command, which writes no attribution.
    explicit, _ = s.command("/ai memory add 我不吃香菜")
    g = s.turn("本群周五晚上一起打羽毛球，群规是先听再说。", "3068")
    s.group_entry = g["entry"]
    s.space = o.rows("SELECT space FROM entries WHERE id=?", g["entry"])[0][0]
    badminton = s.fact(g, group(s.space), "本群周五晚上一起打羽毛球")
    whispered = s.fact(g, group(s.space), "群里传过的蓝色鲸鱼暗号")
    group_principle = s.fact(g, own("global"), "在群里先听再说")
    s.badminton, s.group_principle = badminton, group_principle
    s.group_episode = s.fact(g, group(s.space), "本群第一次约羽毛球", "episode", "2026-11-03")
    whispered_episode = s.fact(g, group(s.space), "群里传开蓝色鲸鱼", "episode", "2026-11-04")
    listed = s.mem("conversations")
    ctx.equal("the owner lists every conversation with its kind and owner", [listed["through"], listed["conversations"]],
              [0, [{"id": i, "kind": "private" if scope == "private" else "space", "person": who, "space": where}
                   for i, scope, who, where in o.rows(
                       "SELECT n.id,n.scope,coalesce(p.current_root,p.id),n.space FROM entries n LEFT JOIN assignments a"
                       " ON a.id=n.actor_stage LEFT JOIN persons p ON p.id=a.original_person ORDER BY n.id")]])
    ctx.equal("the owner reads facts' text by number, and no other fact",
              s.mem("content", "%d,%d,%d" % (badminton, s.group_episode, 10 ** 9)),
              {"facts": {str(badminton): {"text": "本群周五晚上一起打羽毛球", "title": None},
                         str(s.group_episode): {"text": "本群第一次约羽毛球", "title": None}}})
    ctx.equal("a shown set names the facts its group asked to have remembered, and SELF has none",
              [s.mem("resident", "show", "--space", s.space)["explicit"], s.mem("resident", "show", "--self")["explicit"]],
              [[n for n, in o.rows("SELECT f.number FROM memory_facts f JOIN memory_attributions a ON a.fact=f.id WHERE"
                                   " f.space=? AND f.kind='group' AND a.authority='explicit' ORDER BY f.number", s.space)],
               []])
    members, s.members = [], {}
    for k in range(20):
        pid = "00000000-0000-4000-8000-%012d" % (680 + k)
        o.op("person", "create", pid)
        s.members[pid] = [s.fact(g, person(pid), "成员%d在群里的第%d天" % (k, d), "episode", "2026-11-%02d" % d)
                          for d in (5, 6)]
        members += s.members[pid]
    s.done(g)

    status = s.mem("resident", "status")
    created = o.rows("SELECT v.created_at FROM memory_versions v JOIN memory_facts f ON f.id=v.fact"
                     " WHERE f.number=? AND v.revision=1", badminton)[0][0]
    ctx.equal("an unlocked group with new candidates is due for the Dream selection",
              status["due_owners"], [label("space", s.space)])
    ctx.equal("the oldest pending time is the earliest due fact's creation, as UTC",
              status["oldest_pending_at"], created.replace(" ", "T") + "Z")
    core = s.mem("resident", "set", "--space", s.space, "--facts", "%d,%d" % (badminton, whispered))["core_set"]
    ctx.equal("the owner's group core set is stored in order and held by the owner",
              [core["fact_ids"], core["source"], core["revision"]], [[badminton, whispered], "owner", 1])
    principles = "%d,%d,%d" % (secret_self, private_principle, group_principle)
    ctx.equal("SELF principles are written by the owner only",
              s.mem("resident", "set", "--self", "--facts", principles)["core_set"]["source"], "owner")
    s.refused("SELF principles are never handed to Dream", "resident", "unlock", "--self")
    ctx.equal("an owner-held group set is no longer due", s.mem("resident", "status")["due_owners"], [])
    # A second group whose Dream-held set lists one fact, which is then erased; a third whose only
    # candidate later gains a private-chat evidence row.
    g2 = s.turn("二群今晚开会。", "3069")
    s.space2 = o.rows("SELECT space FROM entries WHERE id=?", g2["entry"])[0][0]
    s.listed = listed = s.fact(g2, group(s.space2), "二群今晚开会")
    s.done(g2)
    s.mem("resident", "set", "--space", s.space2, "--facts", str(listed))
    s.mem("resident", "unlock", "--space", s.space2)
    o.op("privacy", "erase", "erase-listed", o.actor, json.dumps([g2["event"]]))
    g3 = s.turn("三群周末爬山。", "3070")
    space3 = o.rows("SELECT space FROM entries WHERE id=?", g3["entry"])[0][0]
    private_only = s.fact(g3, group(space3), "三群周末爬山")
    s.done(g3)
    s.stop()
    # Fixture rows a later merge would leave: a private-chat evidence row on group facts and on a group episode.
    s.sql(*[("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,event,quote)"
             " SELECT (SELECT id FROM memory_facts WHERE number=?),kind,source_key,source_version,entry,author,event,"
             "'私聊暗号' FROM memory_evidence WHERE event=? LIMIT 1", (n, t["event"]))
            for n in (whispered, whispered_episode, private_only)])
    s.start()
    ctx.equal("a group whose last listed fact was erased is due for cleanup, and one whose only candidate has"
              " private-chat evidence is not", s.mem("resident", "status")["due_owners"], [label("space", s.space2)])

    for name, entry in (("group", s.group_entry), ("private chat", s.private_entry)):
        shown, index = s.mem("resident", "render", "--entry", entry), render(s, entry)
        ctx.equal("before the first finished Dream the %s shows no resident segment and no index" % name,
                  [shown["text"], shown["fact_ids"], shown["omitted_explicit"], index["index_text"],
                   index["memorable"] + index["window"]], ["", [], 0, "", []])
    return {"secret_self": secret_self, "private_principle": private_principle, "explicit": explicit,
            "whispered": whispered, "whispered_episode": whispered_episode, "members": members,
            "principles": principles}


def resident_prefix(ctx, s, rows):
    """Fail condition 1: a group's prefix never loads a private fact. What is shown is what a Dream published."""
    o, badminton, group_principle = s.o, s.badminton, s.group_principle
    secret_self, private_principle, explicit, whispered, whispered_episode, members, principles = (
        rows[k] for k in ("secret_self", "private_principle", "explicit", "whispered", "whispered_episode", "members",
                          "principles"))
    rendered = s.mem("resident", "render", "--entry", s.group_entry)
    ctx.equal("the group render keeps only its own group facts and the principles evidenced in this group",
              rendered["fact_ids"], [badminton, group_principle])
    ctx.check("the group render carries no private-chat fact", "蓝色鲸鱼" not in rendered["text"])
    private = s.mem("resident", "render", "--entry", s.private_entry)
    ctx.equal("the private render carries the explicit fact, then the principles visible to that chat",
              private["fact_ids"], [explicit, secret_self, private_principle, group_principle])
    s.refused("a group fact with private-chat evidence cannot enter the group core set",
              "resident", "set", "--space", s.space, "--facts", str(whispered))
    s.refused("an episode with private-chat evidence cannot become a group impression",
              "episodes", "set", "--entry", s.group_entry, "--facts", str(whispered_episode))
    g = s.turn("这周还打羽毛球吗？", "3068")
    head, tail = system(g["wire"]), runtime(g["wire"])
    ctx.check("the group's system prefix ends with its resident segment, then the published index",
              "\n[本群]\n- 本群周五晚上一起打羽毛球（fact:%d）\n[我自己的原则]\n- 在群里先听再说（fact:%d）\n\n经历目录"
              % (badminton, group_principle) in head and head.endswith("（fact:%d）" % s.group_episode))
    ctx.check("the group's system prefix loads no private fact", "蓝色鲸鱼" not in head and "香菜" not in head)
    ctx.check("the group's published episode is in the system prefix, never in the current inputs",
              "（fact:%d）" % s.group_episode in head and "（fact:%d）" % s.group_episode not in tail)
    hidden = [whispered_episode] + members
    ctx.check("no private-evidence episode and no member's own episode reaches the group's turn",
              not any("（fact:%d）" % n in head + tail for n in hidden))
    s.done(g)
    appointment, said = s.command("/ai memory add 下周三复诊")
    p = s.turn("刚才让你记的呢？")
    ctx.check("a fact asked for since the last finished Dream is in no part of the next turn",
              "[对方明确要求记住的]\n- 我不吃香菜（fact:%d）\n[" % explicit in system(p["wire"])
              and "（fact:%d）" % appointment not in system(p["wire"]) + runtime(p["wire"]))
    s.done(p)
    publish(s)
    p = s.turn("还记得我们的暗号吗？")
    mine = system(p["wire"])
    ctx.check("the facts asked for through the private command lead the system prefix once a Dream publishes them",
              "[对方明确要求记住的]\n- 我不吃香菜（fact:%d）\n- 下周三复诊（fact:%d）" % (explicit, appointment) in mine)
    ctx.check("the private chat's system prefix carries its private principle",
              "- 只在 Alice 私聊里守的约定：蓝色鲸鱼（fact:%d）" % secret_self in mine)
    ctx.check("the private chat's system prefix never carries the group core set",
              "（fact:%d）" % badminton not in mine)
    # The command's event is in no turn's history: only the prefix ties this turn to it.
    o.op("privacy", "erase", "erase-appointment", o.actor, json.dumps([said]))
    ctx.equal("erasing the source of a fact the prefix showed cleans the turn's kept request",
              o.rows("SELECT r.request_json FROM model_requests r JOIN activations a ON a.id=r.activation"
                     " WHERE a.execution=?", p["execution"]), [("{}",)])
    reply(p["q"], "迟到的回复")
    late = o.until(lambda: o.rows("SELECT t.state,t.response FROM model_attempts t JOIN model_requests r ON"
                                  " r.id=t.logical JOIN activations a ON a.id=r.activation WHERE a.execution=?"
                                  " AND t.state!='dispatched'", p["execution"]))
    ctx.equal("a late reply to the cleaned request is held and nothing is resent",
              [late, s.model.wires.empty()], [[("response_held", None)], True])
    # A principle evidenced in the group, corrected in the private chat without new evidence: in the group's
    # turn after the next Dream only the version the correction wrote ties that turn to the private event.
    g = s.turn("本群约定：周六早上八点集合。", "3068")
    saturday = s.fact(g, own("global"), "周六早上八点集合")
    s.done(g)
    s.mem("resident", "set", "--self", "--facts", "%s,%d" % (principles, saturday))
    before = s.mem("resident", "render", "--entry", s.group_entry)["fact_ids"]
    publish(s)
    ctx.equal("a principle the owner adds enters the prefix at the next finished Dream",
              [before, s.mem("resident", "render", "--entry", s.group_entry)["fact_ids"]],
              [[badminton, group_principle], [badminton, group_principle, saturday]])
    c = s.turn("集合改到九点了。")
    fid = o.rows("SELECT id FROM memory_facts WHERE number=?", saturday)[0][0]
    read = o.op("memory", "read", c["execution"], o.actor, "--fact", fid, "--admin")["items"][0]
    o.op("memory", "edit", c["execution"], o.actor, "layers-saturday", json.dumps(
        {"action": "correct", "fact": fid, "revision": read["revision"], "proof": read["proof"], "body": "周六早上九点集合"},
        ensure_ascii=False), "--admin")
    s.done(c)
    corrected = s.mem("resident", "render", "--entry", s.group_entry)
    ctx.equal("a corrected principle leaves the prefix at once, its new wording waiting for a Dream",
              [corrected["fact_ids"], "集合" in corrected["text"]], [[badminton, group_principle], False])
    s.first_snapshot = publish(s)["snapshot"]
    g = s.turn("周六几点见？", "3068")
    ctx.check("the group's prefix shows the corrected principle once a Dream publishes it",
              "- 周六早上九点集合（fact:%d）" % saturday in system(g["wire"]))
    o.op("privacy", "erase", "erase-correction", o.actor, json.dumps([c["event"]]))
    ctx.equal("erasing the event that wrote the shown version cleans the kept request that showed it",
              o.rows("SELECT r.request_json FROM model_requests r JOIN activations a ON a.id=r.activation"
                     " WHERE a.execution=?", g["execution"]), [("{}",)])
    reply(g["q"], "迟到的回复")
    o.until(lambda: o.rows("SELECT t.state FROM model_attempts t JOIN model_requests r ON r.id=t.logical"
                           " JOIN activations a ON a.id=r.activation WHERE a.execution=? AND t.state!='dispatched'",
                           g["execution"]))
    return {"group": {"fact_ids": rendered["fact_ids"],
                      "text_sha256": hashlib.sha256(rendered["text"].encode()).hexdigest(),
                      "excluded_private": [whispered, secret_self, private_principle, explicit],
                      "excluded_episodes": hidden},
            "private": {"fact_ids": private["fact_ids"],
                        "text_sha256": hashlib.sha256(private["text"].encode()).hexdigest(),
                        "omitted_explicit": private["omitted_explicit"]},
            "group_system_sha256": hashlib.sha256(head.encode()).hexdigest()}


def render(s, entry=None):
    return s.mem("episodes", "render", "--entry", entry or s.private_entry)


def begin(s):
    return s.mem("dream", "begin")


def stage(s, run, episodes=None, resident=None):
    return s.mem("dream", "stage", run, json.dumps({"episodes": episodes or {}, "resident": resident or {}},
                                                   ensure_ascii=False))


def finish(s, run, status="completed", episodes=None, resident=None):
    return s.mem("dream", "finish", run, json.dumps({"status": status, "episodes": episodes or {},
                                                     "resident": resident or {}}, ensure_ascii=False))


def audience(run, owner):
    return next((a for a in run["episodes"] if a["owner"] == owner), None)


CAROL = "00000000-0000-4000-8000-000000000023"


def carol(s):
    """Carol: a second private audience, first met with 16 episodes and no index row."""
    o = s.o
    o.op("person", "create", CAROL)
    o.op("person", "set-admin", CAROL, "true")
    s.carol_account = o.op("account", "open", "qq", "compact", "201", 1, "--person", CAROL, "--start", 1)
    t = s.turn("我是 Carol。", account=s.carol_account)
    s.carol_entry = t["entry"]
    s.carol = o.rows("SELECT coalesce(current_root,id) FROM persons WHERE id=?", CAROL)[0][0]
    s.carol_episodes = [s.fact(t, person(CAROL), "Carol 的第%d件事" % d, "episode", "2026-10-%02d" % d, actor=CAROL)
                        for d in range(1, 17)]
    s.done(t)


def episode(s, text, day):
    t = s.turn("记一下：" + text)
    number = s.fact(t, person(s.o.actor), text, "episode", "2026-11-%02d" % day)
    s.done(t)
    s.days[number] = day
    return number


def first_run(ctx, s):
    """The store's first finished Dream run builds every audience's row."""
    me = label("private", s.alice)
    first = begin(s)
    ctx.equal("a window of 15 has no leaver to compare", audience(first, me)["offerable"], [])
    known = sorted([me, label("space", s.space)] + [label("private", m) for m in s.members])
    done = finish(s, first["run"])
    published = s.o.rows("SELECT published_state_event_id,published_at"
                         " FROM memory_dream_runs WHERE id=?", first["run"])
    if published != s.o.rows("SELECT (SELECT max(id) FROM memory_fact_state_events),completed_at"
                             " FROM memory_dream_runs WHERE id=?", first["run"]):
        raise AssertionError("completed Dream must capture its state-event watermark at finish")
    ctx.equal("the first finished run builds exactly the audiences the fixture knows",
              [done["written"], s.owners()], [len(known), known])
    ctx.equal("the private row lists the 15 recent episodes in date order and is brought to the snapshot",
              s.row("private", s.alice),
              {"recent": s.episodes, "memorable": [], "months": {}, "through": first["snapshot"],
               "locked": False, "revision": 1})
    ctx.equal("member episodes evidenced in the group index only their own private audiences",
              s.row("space", s.space)["recent"], [s.group_episode])
    ctx.equal("each member's row lists the member's own episodes in date order and no impression",
              [[s.row("private", m)[k] for k in ("recent", "memorable")] for m in sorted(s.members)],
              [[s.members[m], []] for m in sorted(s.members)])
    s.first, s.first_published = first["run"], published


def watermark(ctx, s, states):
    """Fail condition 2: a new day whose Dream has not finished never moves the watermark."""
    me, snapshot = label("private", s.alice), s.first_snapshot
    before = render(s)
    ctx.equal("the published index lists the window at the last finished run's snapshot",
              [before["window"], before["through"]], [s.episodes, snapshot])
    sixteenth = episode(s, "和 Alice 的第16件事", 16)
    s.sixteenth = sixteenth
    after = render(s)
    ctx.equal("a new episode changes nothing the index shows before the next finished run", after, before)
    running = begin(s)
    s.refused("a second Dream run cannot begin while one runs", "dream", "begin")
    ctx.equal("a running Dream run moves no watermark", render(s)["through"], snapshot)
    s.stop()
    # The day has turned: the last finished run completed yesterday, as its rows say; the running one has not
    # finished.
    s.sql(("UPDATE memory_dream_runs SET started_at=strftime('%Y-%m-%dT%H:%M:%SZ',started_at,'-1 day'),"
           "completed_at=strftime('%Y-%m-%dT%H:%M:%SZ',completed_at,'-1 day') WHERE status!='running'", ()),
          ("UPDATE memory_episode_indexes SET as_of=strftime('%Y-%m-%dT%H:%M:%SZ',as_of,'-1 day')", ()))
    s.start()
    crossed = render(s)
    ctx.equal("a new day without a finished Dream keeps the watermark and the window",
              [crossed["through"], crossed["window"]], [snapshot, s.episodes])
    row, cleanup = s.row("private", s.alice), s.core_set(s.space2)
    # After a stage: the run has recorded a selection that archives the leaver and a cleanup set.
    stage(s, running["run"], episodes={me: {"selected": [], "reason": "日常闲聊"}},
          resident={s.space2: {"offered": [], "selected": []}})
    ctx.check("the staging keeps whether a reason was given, never its text",
              "日常闲聊" not in json.dumps(s.o.rows("SELECT * FROM memory_dream_audiences"), ensure_ascii=False))
    between = render(s)
    ctx.equal("a read after a stage sees neither a new row, a new set nor a new watermark",
              [between, s.row("private", s.alice), s.core_set(s.space2)], [crossed, row, cleanup])
    failed = finish(s, running["run"], "failed")
    if s.o.rows("SELECT published_state_event_id,published_at FROM memory_dream_runs WHERE id=?",
                running["run"]) != [(None, None)]:
        raise AssertionError("failed Dream published a boundary")
    if s.o.rows("SELECT published_state_event_id,published_at FROM memory_dream_runs WHERE id=?",
                s.first) != s.first_published:
        raise AssertionError("a later write or failed Dream moved the last published boundary")
    ctx.equal("a failed Dream run publishes nothing it staged and keeps the watermark",
              [failed["written"], s.row("private", s.alice), s.core_set(s.space2), render(s)["through"]],
              [0, row, cleanup, snapshot])
    t = s.turn("今天怎么样？")
    ctx.check("the turn's system index still ends at the last finished run",
              "（fact:%d）" % s.episodes[-1] in system(t["wire"]) and "（fact:%d）" % sixteenth not in system(t["wire"]))
    ctx.check("the turn's current inputs carry no episode after the watermark",
              "（fact:%d）" % sixteenth not in runtime(t["wire"]) and "今天新记下的经历" not in runtime(t["wire"]))
    s.done(t)
    states.append({"event": "dream_finish failed", "through": snapshot, "waiting": [sixteenth]})


def compared_once(ctx, s, states):
    """Fail condition 3: the 16th leaves the recent 15 once; a rewrite is not a new episode."""
    me = label("private", s.alice)
    first, second = s.episodes[0], s.episodes[1]
    carol(s)
    her, c = label("private", s.carol), s.carol_episodes
    pending = begin(s)
    ctx.equal("the oldest episode leaves the window when the 16th arrives",
              [audience(pending, me)["offerable"], audience(pending, me)["pool"], audience(pending, me)["needs_selection"]],
              [[first], [first], True])
    ctx.equal("a first-met audience with 16 episodes offers its oldest, with the whole room",
              [audience(pending, her)[k] for k in ("offerable", "pool", "room")], [[c[0]], [c[0]], 10])
    deferred = finish(s, pending["run"])
    ctx.equal("an audience that needs a comparison and gets none waits untouched",
              [me in deferred["deferred"], s.row("private", s.alice)["revision"], render(s)["window"]],
              [True, 1, s.episodes])
    waiting = render(s, s.carol_entry)
    ctx.equal("an audience deferred at its first run keeps its own watermark and shows no index yet",
              [her in deferred["deferred"], waiting["through"], waiting["window"], waiting["index_text"]],
              [True, s.first_snapshot, [], ""])
    run = begin(s)
    ctx.equal("the next run offers the deferred audience's leaver again", audience(run, her)["offerable"], [c[0]])
    # A group fact written while the run compares: the run's snapshot does not cover it.
    g2 = s.turn("二群明天聚餐。", "3069")
    late = s.fact(g2, group(s.space2), "二群明天聚餐")
    s.done(g2)
    done = finish(s, run["run"], episodes={me: {"selected": [], "reason": "日常闲聊"}, her: {"selected": [], "reason": "日常"}},
                  resident={s.space2: {"offered": [late], "selected": [late]}})
    ctx.equal("the compared leaver is archived and counted by month",
              s.row("private", s.alice), {"recent": s.episodes[1:] + [s.sixteenth], "memorable": [],
                                           "months": {"2026-11": 1}, "through": run["snapshot"], "locked": False,
                                           "revision": 2})
    ctx.equal("the deferred audience is built at the run that compares it",
              s.row("private", s.carol), {"recent": c[1:], "memorable": [], "months": {"2026-10": 1},
                                           "through": run["snapshot"], "locked": False, "revision": 2})
    ctx.equal("a Dream set naming a fact created after the run's snapshot is refused and the set is kept",
              [[r["owner"] for r in done["resident"]["rejected"]], s.core_set(s.space2)["fact_ids"]],
              [[label("space", s.space2)], [s.listed]])
    ctx.check("the index counts the archived episode under its month", "[其余]\n- 2026-11：共 1 条" in render(s)["index_text"])
    g2 = s.turn("二群下周爬山。", "3069")
    later = s.fact(g2, group(s.space2), "二群下周爬山")
    s.done(g2)
    again = begin(s)
    ctx.equal("an archived episode is never offered again", [audience(again, me)["offerable"],
                                                              audience(again, me)["pool"]], [[], []])
    ctx.equal("begin lists a due group's kept facts and unseen candidates in number order",
              [p for p in again["resident"]["pending"] if p["owner"] == label("space", s.space2)],
              [{"owner": label("space", s.space2), "kept": [], "unseen": [late, later]}])
    # The input budget held one candidate: the comparison was offered the first only.
    finish(s, again["run"], resident={s.space2: {"offered": [late], "selected": [late]}})
    ctx.equal("a run with nothing to compare keeps the row's revision", s.row("private", s.alice)["revision"], 2)
    status = s.mem("resident", "status")
    ctx.equal("a Dream set moves the considered watermark through the last offered candidate; the next stays pending",
              [s.core_set(s.space2)["fact_ids"], s.core_set(s.space2)["considered_through"],
               [p["unseen"] for p in status["pending"] if p["owner"] == label("space", s.space2)]],
              [[late], late, [[later]]])
    seventeenth = episode(s, "和 Alice 的第17件事", 17)
    run = begin(s)
    ctx.equal("the next leaver meets the current impressions in one pool",
              [audience(run, me)["offerable"], audience(run, me)["pool"]], [[second], [second]])
    # While the comparison runs, the owner holds an archived episode as an impression, then hands the row back.
    s.mem("episodes", "set", "--entry", s.private_entry, "--facts", str(first))
    s.mem("episodes", "unlock", "--entry", s.private_entry)
    owned = s.row("private", s.alice)
    done = finish(s, run["run"], episodes={me: {"selected": [second], "reason": "第一次一起做的事"}},
                  resident={s.space2: {"offered": [later], "selected": [s.badminton]}})
    ctx.equal("a selection made before the owner changed the row is refused and the owner's row is kept whole",
              [[x["owner"] for x in done["conflicts"]], s.row("private", s.alice)], [[me], owned])
    ctx.equal("a Dream set choosing a candidate it was not offered is refused and the set is kept",
              [[r["owner"] for r in done["resident"]["rejected"]], s.core_set(s.space2)["fact_ids"]],
              [[label("space", s.space2)], [late]])
    run = begin(s)
    ctx.equal("the next run offers the leaver beside the owner's impression",
              [audience(run, me)["offerable"], audience(run, me)["pool"]], [[second], [first, second]])
    finish(s, run["run"], episodes={me: {"selected": [second], "reason": "第一次一起做的事"}})
    row = s.row("private", s.alice)
    ctx.equal("the selected leaver becomes an impression and leaves the window",
              [row["memorable"], row["recent"], row["months"]],
              [[second], s.episodes[2:] + [s.sixteenth, seventeenth], {"2026-11": 1}])
    states.append({"event": "dream_finish", "offered": [second], "selected": [second], "revision": row["revision"]})
    fifth = s.episodes[4]
    rewrite = episode(s, "和 Alice 的第5件事（改写）", 5)
    s.first_rewrite = episode(s, "和 Alice 的第1件事（改写）", 1)
    title = s.mem("episodes", "set-title", s.episodes[6], "第七天的经历")
    ctx.equal("an episode title is rewritten in place", title, {"fact_id": s.episodes[6], "title": "第七天的经历"})
    # Carol's owner holds one of her episodes as an impression and hands the row back; 11 more episodes follow.
    s.mem("episodes", "set", "--entry", s.carol_entry, "--facts", str(c[1]))
    s.mem("episodes", "unlock", "--entry", s.carol_entry)
    t = s.turn("又有好多事。", account=s.carol_account)
    c += [s.fact(t, person(CAROL), "Carol 的第%d件事" % d, "episode", "2026-10-%02d" % d, actor=CAROL)
          for d in range(17, 28)]
    s.done(t)
    before = render(s)
    ctx.equal("a retitled episode keeps the title a prompt last showed until a Dream publishes the new one",
              ["（未命名经历）（fact:%d）" % s.episodes[6] in before["index_text"], "第七天的经历" in before["index_text"]],
              [True, False])
    s.stop()
    # A rewrite supersedes the original episode, as an attribution change does; a contest flags Carol's
    # impression, which her row keeps while it is hidden.
    s.sql(("INSERT INTO memory_attributions(fact,authority,supersedes) SELECT n.id,'explicit',o.id"
           " FROM memory_facts n, memory_facts o WHERE n.number=? AND o.number=?", (rewrite, fifth)),
          ("UPDATE memory_facts SET status='retracted' WHERE number=?", (fifth,)),
          # The first episode is archived: its rewrite stays archived.
          ("INSERT INTO memory_attributions(fact,authority,supersedes) SELECT n.id,'explicit',o.id"
           " FROM memory_facts n, memory_facts o WHERE n.number=? AND o.number=?", (s.first_rewrite, first)),
          ("UPDATE memory_facts SET status='retracted' WHERE number=?", (first,)),
          ("INSERT INTO memory_conflict_flags(fact,role) SELECT id,'original' FROM memory_facts WHERE number=?",
           (c[1],)))
    s.start()
    shown = render(s)
    ctx.equal("a rewritten episode leaves the index at once and nothing takes its place before the next finished run",
              shown["window"], [n for n in before["window"] if n != fifth])
    ctx.equal("a rewrite of an archived episode stays archived: it is neither listed nor new",
              [s.first_rewrite in shown["memorable"] + shown["window"],
               "第1件事（改写）" in shown["index_text"]], [False, False])
    run = begin(s)
    ctx.equal("neither a rewrite nor a retitle is offered as a new episode",
              [audience(run, me)["offerable"], audience(run, me)["pool"]], [[], []])
    leavers = audience(run, her)["offerable"]
    ctx.equal("a hidden impression keeps its place among the ten: the room left is nine",
              [leavers, audience(run, her)["room"]], [c[2:12], 9])
    held = s.row("private", s.carol)
    done = finish(s, run["run"], episodes={her: {"selected": leavers, "reason": "都想记住"}})
    row = s.row("private", s.alice)
    expected = s.episodes[2:] + [s.sixteenth, seventeenth]
    expected[expected.index(fifth)] = rewrite
    ctx.equal("the rewrite replaces its original in place and the month count does not grow",
              [row["recent"], row["months"]], [expected, {"2026-11": 1}])
    shown = render(s)
    ctx.equal("the finished run shows the rewrite in its original's place", shown["window"], expected)
    ctx.check("a retitled episode keeps its number and shows its new title once a Dream publishes it",
              "第七天的经历（fact:%d）" % s.episodes[6] in shown["index_text"])
    ctx.equal("an audience over the ten-impression limit alone is refused, and the run publishes the rest",
              [done["rejected"], s.row("private", s.carol), row["through"]],
              [[{"owner": her, "code": "too_many"}], held, run["snapshot"]])
    run = begin(s)
    s.stop()
    # The contest is settled while the run compares: the hidden impression is shown again.
    s.sql(("DELETE FROM memory_conflict_flags WHERE fact=(SELECT id FROM memory_facts WHERE number=?)", (c[1],)))
    s.start()
    done = finish(s, run["run"], episodes={her: {"selected": [c[2]], "reason": "第一次"}})
    ctx.equal("a selection over a pool that changed since begin is refused and the row is kept whole",
              [done["conflicts"], s.row("private", s.carol)], [[{"owner": her, "code": "pool_changed"}], held])
    s.window = expected
    s.seventeenth = seventeenth


def group_index(ctx, s):
    """Fail condition 1 on P2.1: a group impression that later gains private evidence leaves the group's
    turn; and a P2.1 failure keeps the P1 segment it does not share."""
    o = s.o
    resident = "\n[本群]\n- 本群周五晚上一起打羽毛球（fact:%d）\n[我自己的原则]\n- 在群里先听再说（fact:%d）" % (
        s.badminton, s.group_principle)
    s.mem("episodes", "set", "--entry", s.group_entry, "--facts", str(s.group_episode))
    waiting = render(s, s.group_entry)["memorable"]
    publish(s)
    ctx.equal("the owner's group impression is listed for the group once a Dream publishes it",
              [waiting, render(s, s.group_entry)["memorable"]], [[], [s.group_episode]])
    g = s.turn("这周还有什么安排？", "3068")
    head = system(g["wire"])
    ctx.check("a healthy group turn carries the resident segment, then the index with its impression",
              resident + "\n\n经历目录" in head and "（fact:%d）" % s.group_episode in head)
    s.done(g)
    months = o.rows("SELECT months FROM memory_episode_indexes WHERE owner_kind='space' AND owner_id=?", s.space)[0][0]
    s.stop()
    # A row the index reader cannot decode: the P2.1 read fails, the P1 read does not. The program text names
    # the index too, so what is looked for is the index's own heading.
    s.sql(("UPDATE memory_episode_indexes SET months='{\"2026-11\":\"unreadable\"}' WHERE owner_kind='space'"
           " AND owner_id=?", (s.space,)))
    s.start()
    g = s.turn("目录读不出来也要回复。", "3068")
    head, tail = system(g["wire"]), runtime(g["wire"])
    ctx.check("a failed episode index keeps the group's resident segment as rendered", head.endswith(resident))
    ctx.check("a failed episode index puts no index and no new episodes in the turn",
              "经历目录（" not in head and "今天新记下的经历" not in tail)
    s.done(g)
    s.stop()
    s.sql(("UPDATE memory_episode_indexes SET months=? WHERE owner_kind='space' AND owner_id=?", (months, s.space)),
          # A later merge leaves a private-chat evidence row on the group's impression.
          ("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,event,quote)"
           " SELECT (SELECT id FROM memory_facts WHERE number=?),kind,source_key,source_version,entry,author,event,"
           "'私聊暗号' FROM memory_evidence WHERE event=? LIMIT 1", (s.group_episode, s.private_event)))
    s.start()
    shown = render(s, s.group_entry)
    ctx.check("a group impression that gains a private-chat evidence row leaves the group's index",
              s.group_episode not in shown["memorable"] + shown["window"])
    g = s.turn("这周的羽毛球还打吗？", "3068")
    ctx.check("the group's turn no longer carries the impression with private-chat evidence",
              "（fact:%d）" % s.group_episode not in system(g["wire"]) + runtime(g["wire"]))
    s.done(g)


def locked_plans(ctx, s, states):
    """Fail condition 4: after a lock, a generated plan never applies."""
    me = label("private", s.alice)
    base = s.row("private", s.alice)
    plan = s.mem("episodes", "generate", "--entry", s.private_entry)
    ctx.equal("generate writes nothing", s.row("private", s.alice), base)
    ctx.equal("a plan names its owner, base revision and base lock",
              [[p["owner"], p["base_revision"], p["base_locked"]] for p in plan["plans"]],
              [[me, base["revision"], False]])
    # The lock round trip: the row comes back unlocked as it was, but not as the plan saw it.
    locked = s.mem("episodes", "lock", "--entry", s.private_entry)
    unlocked = s.mem("episodes", "unlock", "--entry", s.private_entry)
    ctx.equal("each lock change moves the revision", [locked["locked"], locked["revision"], unlocked["revision"]],
              [True, base["revision"] + 1, base["revision"] + 2])
    ctx.equal("a plan generated before a lock and an unlock is refused",
              [r["code"] for r in s.mem("episodes", "apply", json.dumps(plan))["rejected"]], ["revision_changed"])
    states.append({"event": "lock round trip", "code": "revision_changed", "revision": base["revision"] + 2})
    base = s.row("private", s.alice)
    plan = s.mem("episodes", "generate", "--entry", s.private_entry)
    locked = s.mem("episodes", "lock", "--entry", s.private_entry)
    applied = s.mem("episodes", "apply", json.dumps(plan))
    ctx.equal("a plan generated before the lock is refused", [applied["applied"],
                                                              [r["code"] for r in applied["rejected"]]],
              [[], ["lock_changed"]])
    held = s.mem("episodes", "generate", "--entry", s.private_entry)
    ctx.equal("a plan generated after the lock is refused as well",
              [r["code"] for r in s.mem("episodes", "apply", json.dumps(held))["rejected"]], ["locked"])
    ctx.equal("the locked row is untouched by both plans", s.row("private", s.alice),
              base | {"locked": True, "revision": base["revision"] + 1})
    states.append({"event": "apply after lock", "codes": ["lock_changed", "locked"], "revision": base["revision"] + 1})
    eighteenth = episode(s, "和 Alice 的第18件事", 18)
    run = begin(s)
    entry = audience(run, me)
    ctx.equal("a locked audience asks for no comparison", [entry["locked"], entry["needs_selection"]], [True, False])
    third = s.window[0]
    done = finish(s, run["run"], episodes={me: {"selected": [third], "reason": "不该被采用"}})
    row = s.row("private", s.alice)
    ctx.equal("Dream does not write a selection into a locked row and archives its leaver",
              [me in done["locked"], row["memorable"], third in row["recent"], row["months"]],
              [True, base["memorable"], False, {"2026-11": 2}])
    unlocked = s.mem("episodes", "unlock", "--entry", s.private_entry)
    plan = s.mem("episodes", "generate", "--entry", s.private_entry)
    owned = plan["plans"][0]
    fourth = s.window[1]

    def forged(**fields):
        p = json.loads(json.dumps(plan))
        p["plans"][0].update(fields)
        return [r["code"] for r in s.mem("episodes", "apply", json.dumps(p))["rejected"]]
    ctx.equal("a plan past every fact, or whose window or generated list is not the core's, is refused",
              [forged(through=owned["through"] + 1000), forged(recent=owned["recent"][1:]),
               forged(generated=owned["generated"] + [fourth], memorable=owned["generated"] + [fourth])],
              [["through_ahead"], ["plan_changed"], ["plan_changed"]])
    kept = s.row("private", s.alice)
    ctx.equal("a plan moved to an older snapshot, its window and pool emptied to match, is refused and the row kept",
              [forged(through=0, recent=[], pool=[], generated=[], memorable=[]), s.row("private", s.alice)],
              [["snapshot_moved"], kept])
    owned["memorable"] = owned["generated"] + [fourth]
    applied = s.mem("episodes", "apply", json.dumps(plan))
    ctx.equal("an owner-edited plan applies on an unlocked row of the same revision and locks it",
              [[a["edited"], a["locked"], a["revision"]] for a in applied["applied"]],
              [[True, True, unlocked["revision"] + 1]])
    shown = s.mem("episodes", "show", "--entry", s.private_entry)
    ctx.equal("the owner's added impression is marked as the owner's",
              [(m["fact_id"], m["source"]) for m in shown["memorable"]],
              [(base["memorable"][0], "dream"), (fourth, "owner")])
    ctx.equal("an edited plan that locked the row cannot apply twice",
              [r["code"] for r in s.mem("episodes", "apply", json.dumps(plan))["rejected"]], ["lock_changed"])
    states.append({"event": "apply edited", "revision": unlocked["revision"] + 1, "locked": True})
    unlocked = s.mem("episodes", "unlock", "--entry", s.private_entry)
    kept = {m["fact_id"]: [m["source"], m["since"]] for m in s.mem("episodes", "show", "--entry", s.private_entry)["memorable"]}
    plan = s.mem("episodes", "generate", "--entry", s.private_entry)
    applied = s.mem("episodes", "apply", json.dumps(plan))
    ctx.equal("an unedited plan applies without locking the row",
              [[a["edited"], a["locked"], a["revision"]] for a in applied["applied"]],
              [[False, False, unlocked["revision"] + 1]])
    ctx.equal("an applied plan keeps each impression's source and since",
              {m["fact_id"]: [m["source"], m["since"]]
               for m in s.mem("episodes", "show", "--entry", s.private_entry)["memorable"]}, kept)
    ctx.equal("an applied plan cannot apply twice",
              [r["code"] for r in s.mem("episodes", "apply", json.dumps(plan))["rejected"]], ["revision_changed"])
    # Upstream's plan file: a model's own choice, with neither the base lock nor the pool.
    core = s.mem("episodes", "generate", "--entry", s.private_entry)["plans"][0]
    both = core["generated"]
    row = s.row("private", s.alice)

    def outside(**fields):
        p = {k: core[k] for k in ("owner", "base_revision", "through", "recent")}
        done = s.mem("episodes", "apply", json.dumps({"plans": [{**p, "generated": both, "memorable": both, **fields}]}))
        return done["applied"] or [r["code"] for r in done["rejected"]]
    ctx.equal("an outside plan of another revision, or listing a fact this chat does not see, is refused",
              [outside(base_revision=core["base_revision"] - 1), outside(memorable=[10 ** 9]),
               outside(recent=[10 ** 9]), s.row("private", s.alice)],
              [["revision_changed"], ["unavailable_fact"], ["unavailable_fact"], row])
    chosen = outside(through=core["through"] - 1, generated=both[1:], memorable=both[1:])
    after = s.row("private", s.alice)
    ctx.equal("a model's own choice applies to the unlocked row it was made for and takes no lock",
              [[a["edited"], a["locked"], a["revision"]] for a in chosen] + [after["locked"]],
              [[False, False, core["base_revision"] + 1], False])
    ctx.equal("an outside plan never moves the watermark back",
              s.mem("episodes", "show", "--entry", s.private_entry)["through"], core["through"])
    outside(base_revision=core["base_revision"] + 1)
    shown = s.mem("episodes", "show", "--entry", s.private_entry)["memorable"]
    ctx.equal("an impression the model added is marked as Dream's", [[m["fact_id"] for m in shown],
                                                                 [m["source"] for m in shown if m["fact_id"] == both[0]]],
              [both, ["dream"]])
    s.mem("episodes", "lock", "--entry", s.private_entry)
    ctx.equal("a locked row takes no outside plan either", outside(base_revision=core["base_revision"] + 3), ["locked"])
    s.mem("episodes", "unlock", "--entry", s.private_entry)
    s.eighteenth = eighteenth


ERIN = "00000000-0000-4000-8000-000000000024"


def between(s, owner_id, statement):
    """A write the single writer orders right after finish records one audience's selection, before the run's rows
    are published: a fixture trigger on that staging row, dropped by `settled`."""
    s.stop()
    s.sql(("CREATE TRIGGER fixture_between AFTER UPDATE ON memory_dream_audiences WHEN NEW.owner_id='%s'"
           " BEGIN %s; END" % (owner_id, statement), ()))
    s.start()


def settled(s):
    s.stop()
    s.sql(("DROP TRIGGER fixture_between", ()))
    s.start()


def boundaries(ctx, s):
    """A run publishes only what it compared, every audience it began with, and one finish's choice."""
    o = s.o
    her = label("private", ERIN)
    o.op("person", "create", ERIN)
    o.op("person", "set-admin", ERIN, "true")
    account = o.op("account", "open", "qq", "compact", "202", 1, "--person", ERIN, "--start", 1)
    t = s.turn("我是 Erin。", account=account)
    entry = t["entry"]
    e = [s.fact(t, person(ERIN), "Erin 的第%d件事" % d, "episode", "2026-09-%02d" % d, actor=ERIN) for d in range(1, 17)]
    s.done(t)

    def shown():
        r = render(s, entry)
        return r["memorable"] + r["window"]

    run = begin(s)
    ctx.equal("a first-met audience with 16 episodes offers its oldest", audience(run, her)["offerable"], [e[0]])
    s.mem("episodes", "set-title", e[0], "Erin 的开头")
    done = finish(s, run["run"], episodes={her: {"selected": [], "reason": "日常"}})
    ctx.equal("a retitle while the run compares refuses that audience's selection and builds nothing for it",
              [done["conflicts"], shown(), [s.row("private", ERIN)[k] for k in ("recent", "months")]],
              [[{"owner": her, "code": "pool_changed"}], [], [[], {}]])
    run = begin(s)
    ctx.equal("the next run offers the leaver again", audience(run, her)["offerable"], [e[0]])
    between(s, ERIN, "UPDATE memory_facts SET status='retracted' WHERE number=%d" % e[15])
    done = finish(s, run["run"], episodes={her: {"selected": [], "reason": "日常"}})
    settled(s)
    ctx.equal("a retraction between staging and publish refuses the audience and builds nothing for it",
              [done["conflicts"], shown(), [s.row("private", ERIN)[k] for k in ("recent", "months")]],
              [[{"owner": her, "code": "pool_changed"}], [], [[], {}]])

    t = s.turn("又一件事。", account=account)
    e.append(s.fact(t, person(ERIN), "Erin 的第17件事", "episode", "2026-09-17", actor=ERIN))
    s.done(t)
    run = begin(s)
    keep = {"status": "completed", "episodes": {her: {"selected": [e[0]], "reason": "第一件"}}}
    months = o.rows("SELECT months FROM memory_episode_indexes WHERE owner_kind='private' AND owner_id=?", ERIN)[0][0]
    archive = {"status": "completed", "episodes": {her: {"selected": [], "reason": "归档"}}}
    stage(s, run["run"], episodes=archive["episodes"])
    held = s.row("private", ERIN)
    s.stop()
    # A row the run cannot read: finish fails part way, as a finish that stops mid-way does.
    s.sql(("UPDATE memory_episode_indexes SET months='{\"2026-09\":\"unreadable\"}' WHERE owner_kind='private'"
           " AND owner_id=?", (ERIN,)))
    s.start()
    s.refused("a finish that cannot read a row is refused", "dream", "finish", run["run"],
              json.dumps(keep, ensure_ascii=False))
    s.stop()
    s.sql(("UPDATE memory_episode_indexes SET months=? WHERE owner_kind='private' AND owner_id=?", (months, ERIN)))
    s.start()
    ctx.equal("a refused finish keeps nothing: the row is as it was and the run still takes a stage",
              [s.row("private", ERIN), stage(s, run["run"], episodes=archive["episodes"])["episodes"]], [held, [her]])
    done = finish(s, run["run"], episodes=keep["episodes"])
    ctx.equal("the next finish publishes its own selection over the one staged",
              [done["status"], (s.row("private", ERIN) or {}).get("memorable")], ["completed", [e[0]]])
    s.refused("a finished run takes no second finish", "dream", "finish", run["run"],
              json.dumps(archive, ensure_ascii=False))
    ctx.equal("a second finish changes nothing the first published", (s.row("private", ERIN) or {}).get("memorable"),
              [e[0]])

    # Every audience has a row now; one member's staging row is taken while the run compares, as a forget does.
    order = s.owners()
    skipped = order[16].split(":", 1)[1]
    g = s.turn("成员们又聚了一次。", "3068")
    s.members[skipped].append(s.fact(g, person(skipped), "成员又在群里的一天", "episode", "2026-11-07"))
    s.done(g)
    run = begin(s)
    s.stop()
    s.sql(("DELETE FROM memory_dream_audiences WHERE owner_id=?", (order[0].split(":", 1)[1],)))
    s.start()
    finish(s, run["run"])
    ctx.equal("an audience removed while the run compares costs no other audience its place",
              [(s.row("private", skipped) or {}).get(k) for k in ("recent", "through")],
              [s.members[skipped], run["snapshot"]])


def new_group(s, code, *days):
    """A group Alice opens, with one episode of her own message per July day."""
    g = s.turn("记一下：%s 群的事。" % code, code)
    space = s.o.rows("SELECT space FROM entries WHERE id=?", g["entry"])[0][0]
    numbers = [s.fact(g, group(space), "%s 群的第%d件事" % (code, d), "episode", "2026-07-%02d" % d) for d in days]
    s.done(g)
    return g["entry"], space, numbers


def fixture(s, *statements):
    s.stop()
    s.sql(*statements)
    s.start()


def status(n, value):
    return "UPDATE memory_facts SET status=? WHERE number=?", (value, n)


ELI = "00000000-0000-4000-8000-000000000026"


def derived_at_finish(ctx, s, states):
    """Finish derives each row from the facts as they are then (B2), and an audience that needs a place keeps
    one (B3): hidden only reversibly at begin, or first seen after it."""
    # Two episodes, the second retracted when the run begins and restored after its selection was recorded.
    _, space, (one, two) = new_group(s, "3073", 1, 2)
    first_space = space
    fixture(s, status(two, "retracted"))
    run = begin(s)
    between(s, space, "UPDATE memory_facts SET status='active' WHERE number=%d" % two)
    finish(s, run["run"], episodes={label("space", space): {"selected": [], "reason": "日常"}})
    settled(s)
    ctx.equal("an episode restored after its audience's selection was recorded is in the row the run publishes",
              [(s.row("space", space) or {}).get(k) for k in ("recent", "through")], [[one, two], run["snapshot"]])
    # Eli's only episode, from a group message, while Eli is paused: hidden, not gone.
    s.o.op("person", "create", ELI)
    g = s.turn("Eli 上周去了海边。", "3068")
    shore = s.fact(g, person(ELI), "Eli 上周去了海边", "episode", "2026-07-05")
    s.done(g)
    s.o.op("person", "set-enabled", ELI, "false")
    paused = begin(s)
    finish(s, paused["run"])
    s.o.op("person", "set-enabled", ELI, "true")
    ctx.equal("an audience whose only episode was hidden at begin keeps it in a row, so it is shown once resumed",
              (s.row("private", ELI) or {}).get("recent"), [shore])
    # The only episode is retracted when the run begins and restored while it compares.
    entry, space, (restored,) = new_group(s, "3074", 6)
    fixture(s, status(restored, "retracted"))
    run = begin(s)
    fixture(s, status(restored, "active"))
    finish(s, run["run"])
    waiting = render(s, entry)
    ctx.equal("an audience first seen after begin keeps the watermark its reads used and shows no index until the"
              " next run", [waiting["window"], waiting["through"], restored > waiting["through"]],
              [[], paused["snapshot"], True])
    run = begin(s)
    finish(s, run["run"])
    ctx.equal("the next run builds that audience's row", (s.row("space", space) or {}).get("recent"), [restored])
    s.later = [label("space", first_space), label("private", ELI), label("space", space)]
    states.append({"event": "dream_finish after a restore", "recent": [one, two], "held_through": paused["snapshot"]})


def publication_boundary(ctx, s):
    def snapshot():
        return {
            "private": s.mem("resident", "render", "--entry", s.private_entry),
            "group": s.mem("resident", "render", "--entry", turn["entry"]),
            "sets": s.o.rows("SELECT * FROM memory_resident_sets ORDER BY owner_kind,owner_space"),
        }

    turn = s.turn("新群讨论周五聚会", "3072")
    space = s.o.rows("SELECT space FROM entries WHERE id=?", turn["entry"])[0][0]
    original = s.fact(turn, group(space), "聚会定在周五")
    s.done(turn)
    s.mem("resident", "set", "--space", space, "--facts", str(original))
    s.mem("resident", "unlock", "--space", space)
    finish(s, begin(s)["run"])
    before = snapshot()
    calls = s.requests()
    turn = s.turn("周五的新议程要点", "3072")
    facts = [s.fact(turn, group(space), "新议程要点%d" % i, importance=5) for i in range(11)]
    s.done(turn)
    after = snapshot()
    ctx.equal("importance five never selects a resident or updates a prefix between Dreams", after, before)
    ctx.equal("the only new model call was the incoming chat turn", s.requests() - calls, 1)
    owner = label("space", space)
    rejected = {}
    for name, proposed in (("oversize", facts), ("duplicate", facts[:1] * 2),
                           ("unknown", [facts[-1] + 1000000])):
        run = begin(s)
        pending = next(r for r in run["resident"]["pending"] if r["owner"] == owner)
        ctx.equal("all unpublished candidates remain available for " + name, pending["unseen"], facts)
        choice = {space: {"offered": facts, "selected": proposed}}
        result = finish(s, run["run"], resident=choice)["resident"]
        ctx.equal("invalid resident choice leaves all resident rows unchanged: " + name,
                  [[r["owner"] for r in result["rejected"]], snapshot()], [[owner], before])
        rejected[name] = result["rejected"][0]["code"]
    run = begin(s)
    selected = facts[:10]
    stage(s, run["run"], resident={space: {"offered": facts, "selected": selected}})
    ctx.equal("staged resident facts remain invisible until successful finish", snapshot(), before)
    result = finish(s, run["run"])["resident"]
    published = snapshot()
    ctx.equal("a valid retry publishes only the chosen group facts",
              [result["written"], s.core_set(space)["fact_ids"], published["private"]],
              [[owner], selected, before["private"]])
    ctx.check("the next group render includes the chosen facts", set(selected) <= set(published["group"]["fact_ids"]))
    return {"before": before, "pending": facts, "after_ingress": after, "rejected": rejected,
            "published": published, "selection_calls": s.requests() - calls - 1}


def resident_runs(ctx, s, states):
    """P1 under a run, as A1 ResidentSelection.select: nothing offered keeps the kept facts (B5), a stage is
    recorded whole or not at all (B6), and an owner change since begin refuses the group (B4)."""
    o = s.o

    def group_fact(text):
        g = s.turn(text, "3071")
        space = o.rows("SELECT space FROM entries WHERE id=?", g["entry"])[0][0]
        number = s.fact(g, group(space), text)
        s.done(g)
        return space, number, g["event"]

    space, kept, _ = group_fact("四群每周三开会")
    _, stale, said = group_fact("四群的旧群规")
    owner = label("space", space)
    s.mem("resident", "set", "--space", space, "--facts", "%d,%d" % (kept, stale))
    s.mem("resident", "unlock", "--space", space)
    o.op("privacy", "erase", "erase-stale", o.actor, json.dumps([said]))
    through = s.core_set(space)["considered_through"]

    def pending():
        return [p for p in s.mem("resident", "status")["pending"] if p["owner"] == owner]

    def held(choice):
        done = finish(s, run["run"], resident={space: choice})
        return [[r["owner"] for r in done["resident"]["rejected"]], s.core_set(space)]

    run = begin(s)
    ctx.equal("a group whose listed fact was erased is due with the fact it keeps and nothing unseen",
              [p for p in run["resident"]["pending"] if p["owner"] == owner],
              [{"owner": owner, "kept": [kept], "unseen": []}])
    finish(s, run["run"], resident={space: {"offered": [], "selected": []}})
    ctx.equal("a run that offers a group nothing keeps its kept facts and cleans only what is no longer a candidate",
              [s.core_set(space)["fact_ids"], s.core_set(space)["considered_through"], pending()], [[kept], through, []])

    _, first, _ = group_fact("四群下周换场地")
    run = begin(s)
    s.refused("a stage naming an audience the run did not begin with is refused whole", "dream", "stage", run["run"],
              json.dumps({"resident": {space: {"offered": [first], "selected": [kept, first]}},
                          "episodes": {"private:nobody": {"selected": [], "reason": "无"}}}, ensure_ascii=False))
    finish(s, run["run"])
    ctx.equal("a refused stage records none of its choices: finish publishes no part of it",
              [s.core_set(space)["fact_ids"], [p["unseen"] for p in pending()]], [[kept], [[first]]])

    # While each run compares, the owner holds the set with a fact created after begin, then hands it back.
    run = begin(s)
    _, added, _ = group_fact("四群新约定")
    s.mem("resident", "set", "--space", space, "--facts", "%d,%d" % (kept, added))
    s.mem("resident", "unlock", "--space", space)
    owned = s.core_set(space)
    ctx.equal("a choice of a fact created after begin is refused once the owner changed the group",
              held({"offered": [first], "selected": [added]}), [[owner], owned])
    run = begin(s)
    _, extra, _ = group_fact("四群再加一条")
    s.mem("resident", "set", "--space", space, "--facts", "%d,%d,%d" % (kept, added, extra))
    s.mem("resident", "unlock", "--space", space)
    owned = s.core_set(space)
    ctx.equal("a choice valid at begin is refused once the owner changed the group: it would drop the owner's facts",
              held({"offered": [first], "selected": [kept, first]}), [[owner], owned])
    run = begin(s)
    base = s.core_set(space)["revision"]
    # The owner holds the same list and hands it back: a round trip the run did not see.
    s.mem("resident", "set", "--space", space, "--facts", "%d,%d,%d" % (kept, added, extra))
    s.mem("resident", "unlock", "--space", space)
    owned = s.core_set(space)
    ctx.equal("an owner hold and a hand-back each move the set's revision, the list unchanged",
              owned["revision"], base + 2)
    ctx.equal("a choice valid at begin is refused after the owner's round trip",
              held({"offered": [first], "selected": [kept, first]}), [[owner], owned])
    run = begin(s)
    done = finish(s, run["run"], resident={space: {"offered": [first], "selected": [kept, first]}})
    ctx.equal("a group nobody changed takes the run's choice, considered through the last offered candidate",
              [done["resident"]["written"], s.core_set(space)["fact_ids"], s.core_set(space)["considered_through"]],
              [[owner], [kept, first], first])
    states.append({"event": "dream_finish resident", "refused": "owner_changed", "set": [kept, first]})


BOB = "00000000-0000-4000-8000-000000000025"


def requests(o, execution):
    return o.rows("SELECT r.request_json FROM model_requests r JOIN activations a ON a.id=r.activation"
                  " WHERE a.execution=? ORDER BY r.rowid", execution)


def shown_reads(ctx, s):
    """B1: what a turn's layers or a memory tool showed is recorded by fact and version, so erasing the fact by any
    path cleans each request that showed it and holds a late reply, whatever events the reader depended on."""
    o = s.o
    # An admin records an episode about Bob from her own group message; Bob has never spoken.
    o.op("person", "create", BOB)
    g = s.turn("记一下：Bob 上周搬家了。", "3068")
    moved = s.fact(g, {"kind": "person_group", "person": BOB, "space": s.space, "visibility": None, "entry": None},
                   "Bob 上周搬家", "episode", "2026-11-21")
    s.done(g)
    s.mem("episodes", "set-title", moved, "Bob 搬家")
    publish(s)
    shown = s.turn("群里最近有什么新鲜事？", "3068")
    ctx.check("the group's turn shows the episode about Bob, by its title",
              "Bob 搬家（fact:%d）" % moved in system(shown["wire"]))
    o.op("privacy", "forget", "forget-bob", BOB)
    ctx.equal("forgetting the person an episode is about erases it and cleans the request that showed it",
              [o.rows("SELECT status,title FROM memory_facts WHERE number=?", moved), requests(o, shown["execution"])],
              [[("erased", None)], [("{}",)]])
    reply(shown["q"], "迟到的回复")
    late = o.until(lambda: o.rows("SELECT t.state,t.response FROM model_attempts t JOIN model_requests r ON"
                                  " r.id=t.logical JOIN activations a ON a.id=r.activation WHERE a.execution=?"
                                  " AND t.state!='dispatched'", shown["execution"]))
    ctx.equal("a late reply to that request is held and nothing is resent",
              [late, s.model.wires.empty()], [[("response_held", None)], True])

    def later_event_of(writer):
        """An event the writer's execution depends on only after the reads, then erased: a fixture row stands
        for a read that execution made afterwards."""
        t = s.turn("顺便说一句。")
        s.done(t)
        fixture(s, ("INSERT INTO main_dependencies(execution,event) VALUES(?,?)", (writer["execution"], t["event"])))
        o.op("privacy", "erase", "erase-%d" % t["event"], o.actor, json.dumps([t["event"]]))

    w = s.turn("记一下：周末去看海。")
    sea = s.fact(w, person(o.actor), "周末去看海", "episode", "2026-11-22")
    s.done(w)
    # The new episode pushes the oldest out of Alice's window, so her row is written only with a comparison.
    publish(s, {label("private", s.alice): {"selected": [], "reason": "日常"}})
    r = s.turn("周末有什么安排？")
    ctx.check("the private turn shows the episode a Dream published", "（fact:%d）" % sea in system(r["wire"]))
    s.done(r)
    later_event_of(w)
    ctx.equal("erasing a later event of the version's writer erases the episode and cleans the request that showed it",
              [o.rows("SELECT status FROM memory_facts WHERE number=?", sea), requests(o, r["execution"])],
              [[("erased",)], [("{}",)]])
    # A memory tool's read goes through the same record: a plain fact neither layer shows.
    w = s.turn("记一下：车牌尾号是 68。")
    plate = s.fact(w, person(o.actor), "车牌尾号 68")
    s.done(w)
    t = s.turn("我的车牌是多少？")
    ctx.check("neither layer shows the plain fact", "（fact:%d）" % plate not in json.dumps(t["wire"], ensure_ascii=False))
    reply(t["q"], calls=[call("read-plate", "search_memory", {"fact_id": plate})])
    wire, q = o.wire(s.model)
    ctx.check("the memory tool's read reaches the next request", "车牌尾号 68" in json.dumps(wire, ensure_ascii=False))
    reply(q, "NO_REPLY")
    o.finished(t["event"])
    later_event_of(w)
    ctx.equal("a memory tool's read is cleaned the same way when the fact it read is erased",
              [o.rows("SELECT status FROM memory_facts WHERE number=?", plate), requests(o, t["execution"])],
              [[("erased",)], [("{}",), ("{}",)]])


def forgotten_owner(ctx, s):
    """One owner check for set, generate and apply: a forgotten person owns no row again, and a group owner is
    a group some entry names."""
    her = label("private", s.carol)
    s.o.op("privacy", "forget", "forget-carol", CAROL)
    ctx.equal("forgetting a person takes the person's row", s.row("private", s.carol), None)
    s.refused("an owner set in a forgotten person's chat is refused",
              "episodes", "set", "--entry", s.carol_entry, "--facts", "")
    s.refused("a plan for a forgotten person's chat is refused", "episodes", "generate", "--entry", s.carol_entry)
    s.refused("a resident set for a group no entry names is refused",
              "resident", "set", "--space", "no-such-group", "--facts", "")
    empty = {"base_revision": 0, "base_locked": False, "through": 0, "recent": [], "pool": [], "generated": [],
             "memorable": []}
    applied = s.mem("episodes", "apply", json.dumps({"plans": [dict(empty, owner=her),
                                                               dict(empty, owner="space:no-such-group")]}))
    ctx.equal("a plan for a forgotten person or a group no entry names is refused and writes no row",
              [[r["code"] for r in applied["rejected"]], applied["applied"], s.row("private", s.carol),
               s.row("space", "no-such-group")], [["owner_invalid", "owner_invalid"], [], None, None])


def migration(ctx, s):
    """Derived rows rebuild from the facts; IDs stay; forgotten content stays forgotten; an older reader refuses."""
    o = s.o
    t = s.turn("记一下：要忘掉的那件事")
    forgotten = s.fact(t, person(o.actor), "要忘掉的那件事", "episode", "2026-11-20")
    s.done(t)
    finish(s, begin(s)["run"])
    ctx.equal("the episode to forget has a title first", s.mem("episodes", "set-title", forgotten, "要忘掉的标题"),
              {"fact_id": forgotten, "title": "要忘掉的标题"})
    o.op("privacy", "erase", "erase-layers", o.actor, json.dumps([t["event"]]))
    ctx.equal("a forgotten episode leaves the index at once", forgotten in render(s)["window"], False)
    ctx.equal("a forgotten episode keeps no body or title",
              o.rows("SELECT f.status,f.title,(SELECT count(*) FROM memory_versions WHERE fact=f.id AND body IS NOT NULL)"
                     " FROM memory_facts f WHERE number=?", forgotten), [("erased", None, 0)])

    ctx.equal("a forgotten episode keeps no title pending publication",
              o.rows("SELECT prompt_before_title FROM memory_facts WHERE number=?", forgotten), [(None,)])

    def counted():
        return {"facts": o.rows("SELECT count(*) FROM memory_facts")[0][0],
                "versions": o.rows("SELECT count(*) FROM memory_versions")[0][0],
                "evidence": o.rows("SELECT count(*) FROM memory_evidence")[0][0],
                "ids_sha256": hashlib.sha256(json.dumps(o.rows("SELECT number,id,status FROM memory_facts ORDER BY number"))
                                             .encode()).hexdigest(),
                **{table: o.rows("SELECT count(*) FROM " + table)[0][0] for table in DERIVED}}

    before = counted()
    s.stop()
    # The last migration this checkout ships: the upgrade ends there, and the newer reader is one past it.
    shipped = max(int(p.name.split("_")[0]) for p in (ctx.root / "migrations").glob("[0-9]*_*.sql"))
    # The upstream downgrade by meaning: the derived tables, their triggers and the title column go;
    # the facts stay. Then this reader's upgrade runs again over that store.
    with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db:
        # DROP TABLE also removes triggers from later, independent features. Their migrations
        # still own live tables, so preserve only the hooks attached to the dropped tables.
        hooks = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name IN "
                           "('forget_upkeep_read','forget_profile_cites','forget_dream_profile',"
                           "'erase_terminal_run_memory','forget_drawing_memory','forget_drawing_memory_later')"
                           " ORDER BY rowid").fetchall()
        ctx.equal("all later redaction hooks are present before the downgrade", len(hooks), 6)
        db.executescript("DROP TRIGGER erase_prompt_title; DROP TRIGGER dream_fact_contested;"
                         " DROP TRIGGER dream_fact_resolved; DROP INDEX pending_memory_titles;"
                         " ALTER TABLE memory_facts DROP COLUMN prompt_before_title;"
                         " DELETE FROM _sqlx_migrations WHERE version IN(85,89,238);"
                         " DROP TABLE maintenance_dream_facts; DROP TABLE maintenance_dream_operations;"
                         " DROP TABLE maintenance_dream_runs;"
                         " DROP TRIGGER dream_fact_created; DROP TRIGGER dream_fact_changed;"
                         " DROP TRIGGER dream_operator_published; DROP TABLE memory_fact_state_events;"
                         " DELETE FROM _sqlx_migrations WHERE version=80;"
                         " DROP TRIGGER erase_profile_citations; DROP TRIGGER forget_profiles;"
                         " DROP TABLE memory_profile_versions; DROP TABLE memory_profiles;"
                         " DROP TABLE memory_prompt_members; DROP TABLE memory_space_members;"
                         " DELETE FROM _sqlx_migrations WHERE version=74;"
                         " DROP TRIGGER erase_memory_title; DROP TRIGGER forget_episode_index;"
                         " DROP TABLE memory_resident_sets; DROP TABLE memory_episode_indexes;"
                         " DROP TABLE memory_dream_audiences; DROP TABLE memory_dream_sets;"
                         " DROP TABLE memory_dream_runs; DROP TABLE memory_read_redactions;"
                         " DROP TABLE memory_reads; ALTER TABLE memory_facts DROP COLUMN title;"
                         " DELETE FROM _sqlx_migrations WHERE version=67;")
    ctx.equal("the upgrade runs again over the downgraded store", o.svc.command("migrate")["schema_version"], shipped)
    # 238 belongs entirely to maintenance_dream_runs and replays above. Restore the
    # 271 column and hooks for the unrelated tables this partial downgrade kept.
    with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db, db:
        sql = (ctx.root / "migrations/0271_overheard_drawings.sql").read_text()
        db.execute(sql[sql.index("ALTER TABLE memory_read_redactions"):sql.index("DROP TRIGGER")])
        for _, statement in hooks:
            db.execute(statement)
        ctx.equal("the upgraded store retains the later redaction hooks",
                  [db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
                   for name, _ in hooks], [(statement,) for _, statement in hooks])
    s.start()
    ctx.equal("the upgrade starts the read record empty", [o.rows("SELECT count(*) FROM " + table)[0][0]
                                                         for table in READS], [0, 0])
    upgraded = counted()
    ctx.equal("the upgrade keeps every fact, version, evidence row and original ID",
              {k: upgraded[k] for k in ("facts", "versions", "evidence", "ids_sha256")},
              {k: before[k] for k in ("facts", "versions", "evidence", "ids_sha256")})
    ctx.equal("the upgrade starts the derived tables empty", [upgraded[k] for k in DERIVED], [0] * len(DERIVED))
    plans = s.mem("episodes", "generate", "--all")
    # One member's plan is held back: the rows applied sit at the snapshot, the read watermark is still 0.
    held = sorted(s.members)[-1]
    rebuilt = s.mem("episodes", "apply", json.dumps({"plans": [p for p in plans["plans"]
                                                               if p["owner"] != label("private", held)]}))
    ctx.equal("every applied plan rebuilds its audience's index from the facts",
              [len(rebuilt["applied"]), rebuilt["rejected"], s.row("private", held)], [len(plans["plans"]) - 1, [], None])
    run = begin(s)
    finish(s, run["run"])
    ctx.equal("the next run finds the audience without a row from the read watermark, not from the rows' own",
              (s.row("private", held) or {}).get("recent"), s.members[held])
    # The group's episodes all carry private-chat evidence now, and Carol and Bob are forgotten.
    ctx.equal("the rebuild makes exactly the rows of the audiences that still show episodes",
              s.owners(), sorted([label("private", s.alice), label("private", ERIN)]
                                 + [label("private", m) for m in s.members] + s.later))
    retracted = {s.episodes[0], s.episodes[4]}
    mine = [n for _, n in sorted((d, n) for n, d in s.days.items() if n not in retracted)]
    ctx.equal("Alice's rebuilt row lists her last 15 episodes, no impression, and counts the rest by month",
              {k: s.row("private", s.alice)[k] for k in ("recent", "memorable", "months", "locked")},
              {"recent": mine[-15:], "memorable": [], "months": {"2026-11": len(mine) - 15}, "locked": False})
    ctx.equal("each member's rebuilt row lists the member's own episodes",
              [(s.row("private", m) or {}).get("recent") for m in sorted(s.members)],
              [s.members[m] for m in sorted(s.members)])
    rows = o.rows("SELECT recent,memorable FROM memory_episode_indexes")
    ctx.check("the rebuild never lists a forgotten episode",
              all(forgotten not in json.loads(r) and forgotten not in [m["fact_id"] for m in json.loads(m)]
                  for r, m in rows))
    ctx.equal("the rebuild restores no forgotten body",
              o.rows("SELECT count(*) FROM memory_versions v JOIN memory_facts f ON f.id=v.fact"
                     " WHERE f.number=? AND v.body IS NOT NULL", forgotten), [(0,)])
    after = counted()
    s.stop()
    newer = shipped + 1
    s.sql(("INSERT INTO _sqlx_migrations(version,description,success,checksum,execution_time)"
           f" VALUES({newer},'a newer reader',1,x'00',0)", ()))
    refused = o.svc.command("migrate", accepted=False, name="a reader that does not know an applied migration refuses the store")
    ctx.check("the refusal names the migration it does not know", str(newer) in refused)
    s.sql(("DELETE FROM _sqlx_migrations WHERE version=?", (newer,)))
    s.start()
    ctx.equal("the refused reader wrote nothing", counted(), after)
    return {"before": before, "after_upgrade": upgraded, "after_rebuild": after,
            "rebuilt_audiences": len(rebuilt["applied"]), "forgotten_fact": forgotten,
            "lost_on_downgrade": ["memory_resident_sets (owner choices)", "memory_episode_indexes (owner locks)",
                                  "memory_dream_runs", "memory_dream_audiences", "memory_dream_sets",
                                  "memory_facts.title", "memory_facts.prompt_before_title",
                                  "memory_reads (the facts each kept request showed: a later erasure of a fact"
                                  " cleans only requests kept after the upgrade)",
                                  "memory_read_redactions (which executions such an erasure cleaned)"],
            "refused_reader": {"unknown_version": newer, "wrote": False}}


def source_review(ctx):
    """The domain review: every pinned migration the card maps is the oracle's own blob."""
    review = json.loads((ctx.root / REVIEW).read_text(encoding="utf-8"))
    oracle = json.loads((ctx.root / "baseline/v4/delta-oracles/migration-semantic-map.json").read_text(encoding="utf-8"))
    pinned = {m["version"]: m["blob_sha"] for m in oracle["migrations"]}
    for item in review["migrations"]:
        raw = (ctx.root / "baseline/v4/delta-oracles/migrations" / item["file"]).read_bytes()
        blob = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
        ctx.equal("the reviewed %s is the pinned oracle blob" % item["file"], [blob, item["blob_sha"]],
                  [pinned[item["version"]], pinned[item["version"]]])
    ctx.equal("the review is read at the oracle's pin", review["pin"], oracle["a1"])
    ctx.check("every review item is verified or pending with its reason",
              all(i["status"] == "verified" or (i["status"] == "pending" and i.get("reason"))
                  for i in review["migrations"] + review["pulls"] + review["contracts"]))
    return review
