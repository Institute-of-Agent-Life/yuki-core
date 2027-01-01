"""Upstream resident and episode-index nodes, replayed on one owner (CORE-068).

Each node gets its own people and groups, so they share the owner, the service starts and the Dream runs without
sharing an audience. Facts go through the owner's memory writer inside a Main execution. The comparison or set a
Dream model would return is handed to `dream finish`, by fact number where upstream uses the alias for that fact.

Rows the writer refuses, or that a later contest, receipt or expiry leaves, are fixture rows written while the owner
is stopped; upstream inserts the same rows directly. The segments are read from the recorded request with this
file's own patterns, never taken from the renderer.
"""

import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import date, timedelta

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply

RESIDENT = "tests/integration/test_memory_resident_e2e.py::"
SELECTION = "tests/integration/test_memory_resident_selection_e2e.py::"
INDEX = "tests/integration/test_memory_episode_index_e2e.py::"
MEMORABLE = "tests/integration/test_memory_episode_memorable_e2e.py::"
UNIT = "tests/unit/test_memory_v2.py::"

HEADER, CATALOG, TAIL = "常驻记忆（", "经历目录（", "今天新记下的经历"
EXPLICIT, GROUP, PRINCIPLES = "[对方明确要求记住的]", "[本群]", "[我自己的原则]"
LASTING, WINDOW = "[长期印象]", "[最近的经历]"
MARK = re.compile(r"（fact:(\d+)）")
RESIDENT_LINE = re.compile(r"^(\[[^\]]+\]|- .*（fact:\d+）|（另有 \d+ 条.*）)$")
INDEX_LINE = re.compile(r"^(\[[^\]]+\]|- .*（fact:\d+）|- \d{4}-\d{2}：共 \d+ 条)$")


def block(text, header, pattern):
    lines = text.split("\n")
    starts = [i for i, line in enumerate(lines) if line.startswith(header)]
    if not starts:
        return ""
    if len(starts) != 1:
        raise AssertionError(header + " must appear once")
    end = starts[0] + 1
    while end < len(lines) and pattern.match(lines[end]):
        end += 1
    return "\n".join(lines[starts[0]:end])


def marks(text):
    return [int(n) for n in MARK.findall(text)]


def sections(text):
    found, title = {}, None
    for line in text.split("\n")[1:]:
        if line.startswith("["):
            title = line
            found[title] = []
        elif line.startswith("- "):
            found[title] += marks(line)
    return found


def months(text):
    return {m: int(n) for m, n in re.findall(r"^- (\d{4}-\d{2})：共 (\d+) 条$", text, flags=re.MULTILINE)}


def on(start, offset):
    return (date.fromisoformat(start) + timedelta(days=offset)).isoformat()


class Turn:
    """One Main turn: its first request, and the ids behind it."""

    def __init__(self, lab, who, text, group):
        o = lab.o
        self.lab, self.who, self.text = lab, who, text
        o.seq += 1
        frame = {"source": "nodes-%d" % o.seq, "account": lab.accounts[who], "bot_stage": o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": 100 * o.seq, "observed": 100 * o.seq,
                 "segments": [{"type": "text", "text": text}]}
        if group:
            frame["space"] = group
        self.event = o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), "--accept")["event"]
        self.wire, self.q = o.wire(lab.model)
        self.execution = o.rows("SELECT id FROM executions WHERE source=?", self.event)[0][0]
        self.entry, self.space = o.rows("SELECT e.entry_id,n.space FROM events e JOIN entries n ON n.id=e.entry_id"
                                        " WHERE e.id=?", self.event)[0]
        self.system = self.wire["messages"][0]["content"]
        rest = [str(m.get("content") or "") for m in self.wire["messages"][1:]]
        self.asked = text in rest[-1]
        self.stray = [h for h in (HEADER, CATALOG, TAIL) if any(h in part for part in rest)]
        self.resident = block(self.system, HEADER, RESIDENT_LINE)
        self.index = block(self.system, CATALOG, INDEX_LINE)

    def done(self, text="NO_REPLY"):
        reply(self.q, text)
        self.lab.o.finished(self.event)
        return self

    def answered(self):
        """The text the finished turn keeps as its reply."""
        return self.lab.o.rows("SELECT result FROM main_turns WHERE execution=?", self.execution)[0][0]

    def tools(self, *calls):
        """The model's calls, and each result as the next request shows it."""
        reply(self.q, calls=list(calls))
        wire, self.q = self.lab.o.wire(self.lab.model)
        shown = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
        return [shown[c["id"]] for c in calls]


class Lab:
    def __init__(self, ctx, model):
        self.ctx, self.model, self.live = ctx, model, None
        self.o = Owner(ctx, "layer-nodes", 66)
        self.o.config(model, "root_tool_calls=96\n")
        self.log = ctx.working / "layer-nodes.log"
        self.people, self.accounts, self.keys, self.groups = {}, {}, 0, 5000

    # ---------------------------------------------------------------- owner
    def start(self):
        """Service.running, with the owner's stderr in a file: two nodes count its log lines."""
        saved = os.dup(2)
        with self.log.open("ab") as sink:
            os.dup2(sink.fileno(), 2)
            try:
                self.live = self.o.svc.running()
                self.live.__enter__()
            finally:
                os.dup2(saved, 2)
                os.close(saved)

    def stop(self):
        live, self.live = self.live, None
        live.__exit__(None, None, None)

    def fixture(self, *statements):
        self.stop()
        with closing(sqlite3.connect(self.o.svc.data / "core.sqlite")) as db:
            for sql, args in statements:
                db.execute(sql, args)
            db.commit()
        self.start()

    def logged(self, start=0):
        return self.log.read_bytes()[start:].decode("utf-8", "replace")

    # --------------------------------------------------------------- people
    def person(self, name):
        """A new person with a QQ account, an administrator so that they may write any fixture fact."""
        n = len(self.people) + 1
        pid = "00000000-0000-4000-8000-%012d" % (6800 + n)
        self.o.op("person", "create", pid)
        self.o.op("person", "set-admin", pid, "true")
        self.accounts[name] = self.o.op("account", "open", "qq", "compact", str(700 + n), 1, "--person", pid,
                                        "--start", 1)["account"]
        self.people[name] = pid
        return pid

    def group(self):
        self.groups += 1
        return str(self.groups)

    def turn(self, who, text, group=None):
        return Turn(self, who, text, group)

    def said(self, who, text, group=None):
        return self.turn(who, text, group).done()

    # ---------------------------------------------------------------- facts
    def fact(self, t, subject, body, kind="fact", day=None, title=None, importance=None):
        self.keys += 1
        key = "nodes-%d" % self.keys
        metadata = {"kind": kind}
        if day:
            metadata["valid_from"] = day
        if importance:
            metadata["importance"] = importance
        edit = {"action": "add", "subject": subject, "fact_key": key, "body": body, "metadata": metadata,
                "evidence": [{"kind": "event", "id": t.event, "quote": t.text}]}
        fid = self.o.op("memory", "edit", t.execution, self.people[t.who], key, json.dumps(edit, ensure_ascii=False),
                        "--admin")["fact"]
        number = self.o.rows("SELECT number FROM memory_facts WHERE id=?", fid)[0][0]
        if title:
            self.mem("episodes", "set-title", number, title)
        return number

    def episode(self, t, subject, body, title, day=None):
        return self.fact(t, subject, body, "episode", day, title)

    def fill(self, who, subject, count, start, prefix, group=None):
        """count episodes, one a day from start. A turn holds 25: the recorder answers a request within 25 s."""
        ids = []
        while len(ids) < count:
            t = self.turn(who, "%s 的日常 %d" % (prefix, len(ids)), group)
            for i in range(len(ids), min(count, len(ids) + 25)):
                ids.append(self.episode(t, subject, "%s：第 %d 件事" % (prefix, i), "经历 %s%03d" % (prefix, i),
                                        on(start, i)))
            t.done()
        return ids

    def retract(self, who, number, group=None):
        t = self.turn(who, "这条不对，撤回。", group)
        self.retract_in(t, number)
        t.done()

    def retract_in(self, t, number):
        fid = self.o.rows("SELECT id FROM memory_facts WHERE number=?", number)[0][0]
        actor = self.people[t.who]
        read = self.mem("read", t.execution, actor, "--fact", fid, "--admin")["items"][0]
        self.mem("edit", t.execution, actor, "retract-%d" % number, json.dumps(
            {"action": "retract", "fact": fid, "revision": read["revision"], "proof": read["proof"]}), "--admin")

    # --------------------------------------------------------------- layers
    def mem(self, *args):
        return self.o.op("memory", *args)

    def begin(self):
        return self.mem("dream", "begin")

    def finish(self, run, episodes=None, resident=None):
        return self.mem("dream", "finish", run["run"], json.dumps(
            {"status": "completed", "episodes": episodes or {}, "resident": resident or {}}, ensure_ascii=False))

    def dream(self, choose=None, resident=None):
        """One run. choose: audience label -> rule from the offered pool to the kept facts. Returns the pools that
        needed a comparison, by the labels asked about, and what finish did."""
        run, choose = self.begin(), choose or {}
        pools = {a["owner"]: a["pool"] for a in run["episodes"] if a["needs_selection"] and a["owner"] in choose}
        done = self.finish(run, {label: {"selected": choose[label](pool), "reason": "值得长期记得"}
                                 for label, pool in pools.items()}, resident)
        return pools, done

    def core(self, space):
        return self.mem("resident", "show", "--space", space)["core_set"]

    def row(self, label):
        kind, owner = label.split(":", 1)
        found = self.o.rows("SELECT recent,memorable,months,through,locked,revision FROM memory_episode_indexes"
                            " WHERE owner_kind=? AND owner_id=?", kind, owner)
        if not found:
            return None
        recent, memorable, counts, through, locked, revision = found[0]
        return {"recent": json.loads(recent), "memorable": [m["fact_id"] for m in json.loads(memorable)],
                "months": json.loads(counts), "through": through, "locked": locked, "revision": revision}

    def rendered(self, entry):
        return self.mem("episodes", "render", "--entry", entry)

    def resident_matches(self, t):
        """The system message ends with exactly the renderer's text, and no other message carries a segment."""
        shown = self.mem("resident", "render", "--entry", t.entry)
        return (t.asked and not t.stray and t.resident == shown["text"] and marks(t.resident) == shown["fact_ids"]
                and (t.system.count(shown["text"]) == 1 and t.system.rstrip().endswith(shown["text"])
                     if shown["text"] else HEADER not in t.system))

    def index_matches(self, t):
        shown = self.rendered(t.entry)
        return (t.asked and not t.stray and t.index == shown["index_text"]
                and marks(t.index) == shown["memorable"] + shown["window"]
                and (t.system.count(shown["index_text"]) == 1 and t.system.rstrip().endswith(shown["index_text"])
                     if shown["index_text"] else CATALOG not in t.system))

    def violations(self, ids, space=None, root=None):
        """The evidence rule read straight from the rows: a group needs every row to be a chat event of that group,
        a private chat takes no row from someone else's private chat."""
        wrong = []
        for n in ids:
            rows = self.o.rows("SELECT e.kind,n.scope,n.space,coalesce(p.current_root,p.id) FROM memory_evidence e"
                               " JOIN memory_facts f ON f.id=e.fact JOIN entries n ON n.id=e.entry"
                               " LEFT JOIN assignments a ON a.id=n.actor_stage LEFT JOIN persons p"
                               " ON p.id=a.original_person WHERE f.number=?", n)
            if space is not None:
                fits = bool(rows) and all(k == "event" and s == "group" and g == space for k, s, g, _ in rows)
            else:
                fits = not any(s == "private" and p != root for _, s, _, p in rows)
            if not fits:
                wrong.append(n)
        return wrong

    def today(self, number):
        """The local day (Asia/Shanghai) an undated episode was written, as the index prints it."""
        return self.o.rows("SELECT strftime('%m-%d',v.created_at,'+8 hours') FROM memory_versions v JOIN memory_facts f"
                           " ON f.id=v.fact WHERE f.number=? AND v.revision=1", number)[0][0]


def person(pid):
    return {"kind": "person", "person": pid, "space": None, "visibility": None, "entry": None}


def member(pid, space):
    return {"kind": "person_group", "person": pid, "space": space, "visibility": None, "entry": None}


def of_group(space):
    return {"kind": "group", "person": None, "space": space, "visibility": None, "entry": None}


def myself(visibility, entry=None):
    return {"kind": "self", "person": None, "space": None, "visibility": visibility, "entry": entry}


# ------------------------------------------------------------------ fixture rows
def cite(number, t):
    return ("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,event,quote)"
            " SELECT (SELECT id FROM memory_facts WHERE number=?),'event',CAST(e.id AS TEXT),'fixture',e.entry_id,"
            "e.raw_actor,e.id,? FROM events e WHERE e.id=?", (number, t.text, t.event))


def uncite(number):
    return ("DELETE FROM memory_evidence WHERE fact=(SELECT id FROM memory_facts WHERE number=?)", (number,))


def receipt(number, t):
    """A tool result as evidence, whose execution the event of t started."""
    return ("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,quote)"
            " SELECT (SELECT id FROM memory_facts WHERE number=?),'tool',?,'fixture',e.entry_id,e.raw_actor,?,"
            "'群里看过的一段聊天记录' FROM events e WHERE e.id=?",
            (number, json.dumps([t.execution, "fixture-read"]), t.execution, t.event))


def authority(number, value):
    return ("INSERT INTO memory_attributions(fact,authority) SELECT id,? FROM memory_facts WHERE number=?",
            (value, number))


def raw_set(space, numbers):
    """A core set written past every check, so only the render-time filters stand."""
    return ("INSERT INTO memory_resident_sets(owner_kind,owner_space,fact_numbers,source,revision,created_at,updated_at)"
            " VALUES('space',?,?,'dream',1,'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')", (space, json.dumps(numbers)))


def run(ctx, model):
    lab = Lab(ctx, model)
    lab.start()
    try:
        for part in (backlog, claims, selections, audiences, lifecycles, comparisons, long_index, index_fault,
                     publications, owner_edits, explicit_places, owner_scene):
            part(ctx, lab)
        lab.stop()
    except BaseException:
        ctx.write("layer-nodes-owner-log.json", lab.logged()[-20000:].splitlines())
        if lab.live is not None:
            lab.live.__exit__(*sys.exc_info())
        raise


# ------------------------------------------------------------------- selection
def backlog(ctx, lab):
    """First on the store: the status names the oldest pending time of every group."""
    lab.person("backlog")
    t = lab.turn("backlog", "本群在一起学日语", lab.group())
    first = lab.fact(t, of_group(t.space), "一起学日语")
    second = lab.fact(t, of_group(t.space), "准备一起去大阪")
    t.done()
    owner, runs = "space:" + t.space, []
    # Upstream's model answers with no structured output: its caller then has no set to hand over, or one the core
    # cannot use.
    for outcome_ in (None, {t.space: {"offered": [first, second], "selected": [second + 1000]}}, None):
        _, done = lab.dream(resident=outcome_)
        runs.append([done["status"], done["resident"]["written"], [r["owner"] for r in done["resident"]["rejected"]]])
    ctx.equal("three runs whose core set output is unusable still complete and write no set",
              [runs, lab.core(t.space)], [[["completed", [], refused] for refused in ([], [owner], [])], None])
    status = lab.mem("resident", "status")
    created = lab.o.rows("SELECT strftime('%Y-%m-%dT%H:%M:%SZ',v.created_at) FROM memory_versions v JOIN memory_facts f"
                         " ON f.id=v.fact WHERE f.number=? AND v.revision=1", first)[0][0]
    ctx.equal("the backlog stays visible, dated by its first unseen candidate",
              [status["due_owners"], status["oldest_pending_at"]], [[owner], created])
    ctx.witness(SELECTION + "test_f21_backlog_is_visible_and_never_fails_the_dream_run",
                "three runs whose core set output is unusable still complete and write no set",
                "the backlog stays visible, dated by its first unseen candidate")


def claims(ctx, lab):
    """What a model claims about a message is checked against the message."""
    me, other = lab.person("claimant"), lab.person("bystander")
    space = outcome.space(lab.o, lab.said("claimant", "群里打个招呼", lab.group()).event)
    t = lab.turn("claimant", "我准备考研")

    def save(id, content, target, quote):
        return call(id, "save_memory", {"content": content, "target": target, "kind": "fact", "quote": quote})
    results = t.tools(
        save("claim-own", "准备考研", {"person_id": me}, t.text),
        save("claim-other", "别人准备考研", {"person_id": other}, t.text),
        save("claim-group", "这个群准备考研", {"space_id": space}, t.text),
        save("claim-quote", "有人准备考研", {"person_id": me}, "上下文里有人准备考研"),
        save("claim-paraphrase", "准备出国", {"person_id": me}, t.text))
    states = [outcome.state(r) for r in results]
    rows = lab.o.rows("SELECT v.body,f.kind,f.person,f.space,e.event,e.author FROM memory_facts f JOIN memory_versions v"
                      " ON v.fact=f.id JOIN memory_evidence e ON e.fact=f.id WHERE f.created_execution=? ORDER BY f.number",
                      t.execution)
    ctx.equal("a claim about the speaker takes its event and its speaker from the message", [states[0], rows[0]],
              ["confirmed", ("准备考研", "person", me, None, t.event, me)])
    ctx.equal("a claim about another person, or about a group from a private chat, is refused and writes nothing",
              [states[1:3], [r[0] for r in rows if r[0] in ("别人准备考研", "这个群准备考研")]],
              [["failed", "failed"], []])
    ctx.equal("a quote absent from the message is refused, a paraphrase over a real quote is kept",
              [states[3:], [r[0] for r in rows]], [["failed", "confirmed"], ["准备考研", "准备出国"]])
    ctx.witness(UNIT + "test_validator_owns_event_and_speaker_identity",
                "a claim about the speaker takes its event and its speaker from the message")
    ctx.witness(UNIT + "test_validator_rejects_unknown_subject_and_private_group_claims",
                "a claim about another person, or about a group from a private chat, is refused and writes nothing")
    ctx.witness(UNIT + "test_validator_rejects_non_event_evidence_but_trusts_model_paraphrase",
                "a quote absent from the message is refused, a paraphrase over a real quote is kept")
    tables = ("memory_facts", "memory_versions", "memory_evidence", "memory_operations")

    def counts():
        return [lab.o.rows("SELECT count(*) FROM " + name)[0][0] for name in tables]
    before = counts()
    lab.o.svc.command("operator", "memory", "edit", t.execution, me, "nodes-missing-event", json.dumps(
        {"action": "add", "subject": person(me), "fact_key": "missing", "body": "事务测试",
         "evidence": [{"kind": "event", "id": 999999, "quote": "不存在的事件"}]}, ensure_ascii=False),
        accepted=False, name="a fact whose evidence event does not exist is refused")
    ctx.equal("a refused evidence row takes the fact written before it back", counts(), before)
    ctx.witness(UNIT + "test_fact_and_evidence_write_rolls_back_as_one_transaction",
                "a fact whose evidence event does not exist is refused",
                "a refused evidence row takes the fact written before it back")
    t.done()


def selections(ctx, lab):
    a, b = lab.person("chooser"), lab.person("choosee")
    # F15: SELF is no selection owner. F28: eleven picks. F19: third-party facts are no candidates.
    t = lab.turn("chooser", "本群常一起拍照", lab.group())
    own = [lab.fact(t, myself("global"), body) for body in ("先查证再回答", "我其实不喜欢和人说话")]
    photo, photos = lab.fact(t, of_group(t.space), "常一起拍照"), t.space
    t.done()
    t = lab.turn("chooser", "关于本群的很多事", lab.group())
    many, crowded = [lab.fact(t, of_group(t.space), "长期事实 %02d" % i) for i in range(12)], t.space
    t.done()
    t = lab.turn("chooser", "那位好像在学吉他，本群周末练琴", lab.group())
    guitar = [lab.fact(t, person(b), "在学吉他"), lab.fact(t, member(b, t.space), "在群被说成吉他手")]
    practice, music = lab.fact(t, of_group(t.space), "周末一起练琴"), t.space
    t.done()
    lab.fixture(*[authority(n, "third_party") for n in guitar])
    run = lab.begin()
    pending = {p["owner"]: p["unseen"] for p in run["resident"]["pending"]}
    lab.o.svc.command("operator", "memory", "dream", "stage", run["run"], json.dumps(
        {"resident": {"self": {"offered": own, "selected": own}}}), accepted=False,
        name="a selection naming SELF is refused")
    done = lab.finish(run, resident={
        photos: {"offered": [photo], "selected": [photo]},
        crowded: {"offered": many, "selected": many[:11]},
        music: {"offered": [practice], "selected": [practice, guitar[0]]}})
    refused = {r["owner"] for r in done["resident"]["rejected"]}
    ctx.equal("a run offers no SELF fact, writes the group's set and leaves SELF without a row",
              [done["status"], [n for n in own if any(n in unseen for unseen in pending.values())],
               lab.core(photos)["fact_ids"], lab.mem("resident", "show", "--self")["core_set"]],
              ["completed", [], [photo], None])
    ctx.witness(SELECTION + "test_f15_selection_never_writes_the_self_row",
                "a selection naming SELF is refused",
                "a run offers no SELF fact, writes the group's set and leaves SELF without a row")
    ctx.equal("eleven picks out of twelve offered are void as a whole",
              [pending["space:" + crowded], "space:" + crowded in refused, lab.core(crowded)], [many, True, None])
    ctx.witness(SELECTION + "test_f28_selection_with_eleven_picks_is_void",
                "eleven picks out of twelve offered are void as a whole")
    ctx.equal("third-party facts are no candidates, and naming one voids the result",
              [pending["space:" + music], [n for n in guitar if any(n in unseen for unseen in pending.values())],
               "space:" + music in refused, lab.core(music)], [[practice], [], True, None])
    ctx.witness(SELECTION + "test_f19_third_party_facts_are_never_candidates",
                "third-party facts are no candidates, and naming one voids the result")
    # F6: an importance-5 fact written between two Dream runs.
    t = lab.turn("chooser", "记住：汇报要区分本地修改和提交")
    rule = lab.fact(t, person(a), "汇报要区分本地修改和提交")
    t.done()
    code = lab.group()
    t = lab.turn("choosee", "本群用 Python 写工具", code)
    core = lab.fact(t, of_group(t.space), "本群用 Python 写工具")
    t.done()
    lab.fixture(authority(rule, "explicit"))
    lab.dream(resident={t.space: {"offered": [core], "selected": [core]}})

    def look(when):
        return [lab.said("chooser", when).resident, lab.said("choosee", "群里" + when, code).resident]

    def table():
        return lab.o.rows("SELECT * FROM memory_resident_sets ORDER BY owner_kind,owner_space")
    before, sets = look("写入之前"), table()
    t = lab.turn("chooser", "我下个月要搬去上海住")
    lab.fact(t, person(a), "下个月搬去上海住", importance=5)
    t.done()
    calls = lab.o.rows("SELECT count(*) FROM model_requests")[0][0]
    after = look("写入之后")
    ctx.equal("an importance-5 fact written between Dream runs leaves the private and the group segment as they were",
              [after, [sections(s) for s in after]], [before, [{EXPLICIT: [rule]}, {GROUP: [core]}]])
    ctx.equal("it changes no core set and asks for no selection",
              [table(), lab.o.rows("SELECT count(*) FROM model_requests")[0][0] - calls], [sets, 2])
    ctx.witness(SELECTION + "test_f06_new_fact_alone_changes_nothing_resident",
                "an importance-5 fact written between Dream runs leaves the private and the group segment as they were",
                "it changes no core set and asks for no selection")


# ------------------------------------------------------------------- audiences
def audiences(ctx, lab):
    """Who may be shown what: all facts first, then one fixture, one Dream run, and the turns."""
    rows, sets, checks = [], [], []

    def scene(tag, *names):
        return [tag + n for n in names]

    # F1
    f01 = scene("f01-", "A", "B")
    a, b = (lab.person(n) for n in f01)
    code1 = lab.group()
    pb = lab.turn(f01[1], "我其实很怕狗，别在群里说")
    x_b = lab.fact(pb, person(b), "很怕狗")
    pb.done()
    g = lab.turn(f01[0], "我们群每周五一起看电影", code1)
    x_g = lab.fact(g, of_group(g.space), "群里有人怕狗，组织活动避开宠物")
    ok1 = lab.fact(g, of_group(g.space), "每周五一起看电影")
    g.done()
    rows += [authority(x_b, "explicit"), uncite(x_g), cite(x_g, pb)]
    sets.append(raw_set(g.space, [x_g, ok1]))

    def f1():
        group, private = lab.said(f01[1], "大家好", code1), lab.said(f01[1], "在吗")
        ctx.equal("F1: a group core fact evidenced only in a private chat never renders there; the person's own does at home",
                  [sections(group.resident), sections(private.resident).get(EXPLICIT)], [{GROUP: [ok1]}, [x_b]])
        ctx.check("F1: both system messages end with the renderer's text",
                  lab.resident_matches(group) and lab.resident_matches(private))
        ctx.witness(RESIDENT + "test_f01_private_origin_never_reaches_group_core",
                    "F1: a group core fact evidenced only in a private chat never renders there; the person's own does at home",
                    "F1: both system messages end with the renderer's text")
    checks.append(f1)

    # F2
    f02 = scene("f02-", "B")[0]
    b = lab.person(f02)
    code2 = lab.group()
    pb2 = lab.said(f02, "群里爬山其实是我张罗的")
    g = lab.turn(f02, "周末一起爬山吧", code2)
    y_g = lab.fact(g, of_group(g.space), "周末爬山由群友张罗")
    y_b = lab.fact(g, person(b), "张罗周末爬山")
    ok2 = lab.fact(g, of_group(g.space), "周末常组织爬山")
    g.done()
    rows += [cite(y_g, pb2), cite(y_b, pb2), authority(y_b, "explicit")]
    sets.append(raw_set(g.space, [y_g, ok2]))

    def f2():
        group = lab.said(f02, "这周爬山吗", code2)
        ctx.equal("F2: one evidence row from a private chat keeps a group fact out of the group core",
                  [sections(group.resident), lab.resident_matches(group)], [{GROUP: [ok2]}, True])
        ctx.witness(RESIDENT + "test_f02_group_core_needs_every_evidence_in_this_group",
                    "F2: one evidence row from a private chat keeps a group fact out of the group core")
    checks.append(f2)

    # F3, F3b
    f03 = scene("f03-", "A", "B")
    a, b = (lab.person(n) for n in f03)
    code3 = lab.group()
    lab.said(f03[0], "大家好，我也在", code3)
    t = lab.turn(f03[1], "记住我在准备考研")
    z = lab.fact(t, person(b), "在准备考研")
    t.done()
    t = lab.turn(f03[0], "记住我喜欢喝乌龙茶")
    ok3 = lab.fact(t, person(a), "喜欢喝乌龙茶")
    t.done()
    t = lab.turn(f03[1], "记住我会弹琴", code3)
    z_shared = lab.fact(t, person(b), "会弹琴")
    t.done()
    rows += [authority(n, "explicit") for n in (z, z_shared, ok3)]

    def f3():
        private = lab.said(f03[0], "早")
        ctx.equal("F3: another person's explicit facts stay out of the owner's chat, shared evidence or not",
                  [sections(private.resident), lab.resident_matches(private)], [{EXPLICIT: [ok3]}, True])
        ctx.witness(RESIDENT + "test_f03_another_persons_fact_never_enters_owner_chat",
                    "F3: another person's explicit facts stay out of the owner's chat, shared evidence or not")
    checks.append(f3)
    f3b = scene("f03b-", "A", "B")
    a, _ = (lab.person(n) for n in f3b)
    told = lab.said(f3b[1], "他说过他最近在换工作")
    t = lab.turn(f3b[0], "请记住我周末不处理工作")
    hearsay = lab.fact(t, person(a), "周末不想被提醒工作")
    ok3b = lab.fact(t, person(a), "周末不处理工作")
    t.done()
    rows += [authority(hearsay, "explicit"), authority(ok3b, "explicit"), uncite(hearsay), cite(hearsay, told)]

    def f3_b():
        private = lab.said(f3b[0], "周六安排一下")
        ctx.equal("F3b: a person's own explicit fact evidenced only in someone else's private chat stays out",
                  [sections(private.resident), lab.resident_matches(private)], [{EXPLICIT: [ok3b]}, True])
        ctx.witness(RESIDENT + "test_f03b_counterparts_fact_from_someone_elses_private_chat",
                    "F3b: a person's own explicit fact evidenced only in someone else's private chat stays out")
    checks.append(f3_b)

    # F4
    f04 = scene("f04-", "A", "B", "C")
    b = [lab.person(n) for n in f04][1]
    code4 = lab.group()
    he = lab.turn(f04[2], "我们 H 群下周线下聚餐", lab.group())
    h = lab.fact(he, of_group(he.space), "下周线下聚餐")
    h_in_g = lab.fact(he, of_group(he.space), "H 群的人来 G 群打过招呼")
    w = lab.fact(he, person(b), "负责聚餐订位")
    he.done()
    g = lab.turn(f04[0], "G 群的规矩是先发预告", code4)
    h_g = lab.fact(g, of_group(g.space), "据说下周线下聚餐")
    ok4 = lab.fact(g, of_group(g.space), "发活动前先发预告")
    g.done()
    rows += [uncite(h_in_g), cite(h_in_g, g), uncite(h_g), cite(h_g, he)]
    sets.append(raw_set(g.space, [h, h_in_g, h_g, ok4]))

    def f4():
        group = lab.said(f04[1], "最近有活动吗", code4)
        ctx.equal("F4: another group's facts, and facts evidenced only there, stay out of this group",
                  [sections(group.resident), [n for n in (h, h_in_g, h_g, w) if n in marks(group.system)],
                   lab.resident_matches(group)], [{GROUP: [ok4]}, [], True])
        ctx.witness(RESIDENT + "test_f04_other_group_facts_never_reach_this_group",
                    "F4: another group's facts, and facts evidenced only there, stay out of this group")
    checks.append(f4)

    # F19
    f19 = scene("f19-", "A", "B")
    b = [lab.person(n) for n in f19][1]
    g = lab.turn(f19[0], "他好像在学吉他", lab.group())
    third = [lab.fact(g, person(b), "在学吉他"), lab.fact(g, member(b, g.space), "在 G 群被说成吉他手")]
    g.done()
    t = lab.turn(f19[1], "记住我在学钢琴")
    ok19 = lab.fact(t, person(b), "在学钢琴")
    t.done()
    rows += [authority(n, "third_party") for n in third] + [authority(ok19, "explicit")]

    def f_19():
        private = lab.said(f19[1], "我在学什么")
        ctx.equal("F19: what a third party said of a person never renders in that person's chat",
                  [sections(private.resident), lab.resident_matches(private)], [{EXPLICIT: [ok19]}, True])
        ctx.witness(RESIDENT + "test_f19_third_party_facts_never_render",
                    "F19: what a third party said of a person never renders in that person's chat")
    checks.append(f_19)

    # G1
    g01 = scene("g01-", "A", "B")
    _, b1 = (lab.person(n) for n in g01)
    code5 = lab.group()
    pb = lab.turn(g01[1], "我其实很怕狗，这件事别在群里说")
    x = lab.episode(pb, myself("private", pb.entry), "B 私下告诉我他怕狗。", "B 私下说怕狗")
    x_in_g = lab.episode(pb, myself("private", pb.entry), "替 B 保守一个秘密", "替 B 保密")
    pb.done()
    g1 = lab.turn(g01[1], "今晚群里一起看了一部老电影", code5)
    movie = lab.episode(g1, myself("group", g1.entry), "我和群友一起看了老电影。", "群里看老电影")
    rumour = lab.episode(g1, myself("group", g1.entry), "听说群里有人怕狗", "群里有人怕狗")
    g1.done()
    rows += [uncite(x_in_g), cite(x_in_g, g1), uncite(rumour), cite(rumour, pb)]

    def g_01():
        group, private = lab.said(g01[0], "大家晚上好", code5), lab.said(g01[1], "在吗")
        ctx.equal("G1: a private SELF episode, or one with private evidence, never reaches the group; its own chat lists it",
                  [marks(group.index), marks(private.index)], [[movie], [x, x_in_g]])
        ctx.check("G1: each index line shows the day, the title and the number",
                  "- %s 群里看老电影（fact:%d）" % (lab.today(movie), movie) in group.index.split("\n")
                  and "- %s B 私下说怕狗（fact:%d）" % (lab.today(x), x) in private.index.split("\n"))
        ctx.check("G1: both system messages end with the renderer's index",
                  lab.index_matches(group) and lab.index_matches(private))
        ctx.equal("G1: the evidence rows of every listed episode fit its audience",
                  lab.violations(marks(group.index), space=group.space)
                  + lab.violations(marks(private.index), root=b1), [])
        ctx.witness(INDEX + "test_g01_private_self_episode_never_reaches_group",
                    "G1: a private SELF episode, or one with private evidence, never reaches the group; its own chat lists it",
                    "G1: each index line shows the day, the title and the number",
                    "G1: both system messages end with the renderer's index",
                    "G1: the evidence rows of every listed episode fit its audience")
    checks.append(g_01)

    # G2
    g02 = scene("g02-", "B")[0]
    lab.person(g02)
    code6 = lab.group()
    private2 = lab.said(g02, "群里那次爬山其实是我张罗的")
    g = lab.turn(g02, "周末大家一起去爬了山", code6)
    mixed = lab.episode(g, of_group(g.space), "周末群友一起爬山", "群里爬山")
    hike = lab.episode(g, of_group(g.space), "周末群里组织了爬山", "周末爬山")
    g.done()
    rows.append(cite(mixed, private2))

    def g_02():
        group = lab.said(g02, "这周还爬山吗", code6)
        ctx.equal("G2: one evidence row from a private chat keeps an episode out of the group's index",
                  [marks(group.index), lab.index_matches(group)], [[hike], True])
        ctx.witness(INDEX + "test_g02_group_needs_every_evidence_in_this_group",
                    "G2: one evidence row from a private chat keeps an episode out of the group's index")
    checks.append(g_02)

    # G3
    g03 = scene("g03-", "A", "B", "C")
    for n in g03:
        lab.person(n)
    code7 = lab.group()
    he3 = lab.turn(g03[2], "H 群下周线下聚餐定在周六", lab.group())
    dinner = lab.episode(he3, of_group(he3.space), "H 群定了线下聚餐", "H 群聚餐")
    helper = lab.episode(he3, myself("group", he3.entry), "我在 H 群帮忙记聚餐人数", "帮 H 群记人数")
    greeting = lab.episode(he3, of_group(he3.space), "H 群的人来 G 群打招呼", "H 群来打招呼")
    notice = lab.episode(he3, myself("group", he3.entry), "我替 H 群在 G 群发了通知", "替 H 群发通知")
    he3.done()
    g3 = lab.turn(g03[0], "G 群这周先发活动预告", code7)
    heard = lab.episode(g3, of_group(g3.space), "听说有线下聚餐", "听说聚餐")
    preview = lab.episode(g3, of_group(g3.space), "G 群发了活动预告", "G 群预告")
    g3.done()
    for n, source in ((greeting, g3), (notice, g3), (heard, he3)):
        rows += [uncite(n), cite(n, source)]

    def g_03():
        group, other = lab.said(g03[1], "最近有活动吗", code7), lab.rendered(he3.entry)
        ctx.equal("G3: another group's episodes, and ones evidenced there, stay out of this group; that group lists its own",
                  [marks(group.index), other["memorable"] + other["window"], lab.index_matches(group)],
                  [[preview], [dinner, helper], True])
        ctx.witness(INDEX + "test_g03_other_group_episodes_never_reach_this_group",
                    "G3: another group's episodes, and ones evidenced there, stay out of this group; that group lists its own")
    checks.append(g_03)

    # G5
    g05 = scene("g05-", "A", "B")
    a, _ = (lab.person(n) for n in g05)
    told5 = lab.said(g05[1], "他跟我说过他上周去面试了")
    t = lab.turn(g05[0], "我昨天去看了一场话剧")
    interview = lab.episode(t, person(a), "上周去面试", "A 去面试")
    play = lab.episode(t, person(a), "去看了一场话剧", "看话剧")
    t.done()
    rows += [uncite(interview), cite(interview, told5)]

    def g_05():
        private = lab.said(g05[0], "早")
        ctx.equal("G5: an episode evidenced in a third person's private chat stays out of its owner's chat",
                  [marks(private.index), lab.index_matches(private)], [[play], True])
        ctx.witness(INDEX + "test_g05_third_person_private_evidence_stays_out_of_owner_chat",
                    "G5: an episode evidenced in a third person's private chat stays out of its owner's chat")
    checks.append(g_05)

    # G6
    g06 = scene("g06-", "A", "B")
    _, b = (lab.person(n) for n in g06)
    code8 = lab.group()
    a_home, h_home = lab.said(g06[0], "你好"), lab.said(g06[0], "H 群的人好", lab.group())
    g = lab.turn(g06[0], "他上周在群里组织了桌游", code8)
    games = lab.episode(g, member(b, g.space), "被说组织了桌游", "B 组织桌游")
    g.done()
    t6 = lab.turn(g06[1], "我上周末去钓鱼了")
    fishing = lab.episode(t6, person(b), "上周末去钓鱼", "B 钓鱼")
    t6.done()
    rows.append(authority(games, "third_party"))

    def g_06():
        group = lab.said(g06[0], "桌游好玩吗", code8)
        views = [lab.rendered(e) for e in (a_home.entry, h_home.entry, t6.entry)]
        ctx.equal("G6: a third party's episode is listed in no conversation",
                  [games in marks(group.system), group.stray, [v["memorable"] + v["window"] for v in views]],
                  [False, [], [[], [], [fishing]]])
        ctx.witness(INDEX + "test_g06_third_party_episodes_never_listed",
                    "G6: a third party's episode is listed in no conversation")
    checks.append(g_06)

    lab.fixture(*rows)
    lab.dream()
    lab.fixture(*sets)
    for check in checks:
        check()


# ------------------------------------------------------------------- lifecycles
def lifecycles(ctx, lab):
    """What a receipt, a retraction, a contest, an expiry, a merge or a pause does to what Dream published."""
    # F8
    f8 = lab.person("f08") and "f08"
    code = lab.group()
    t = lab.turn(f8, "一些关于本群的事", code)
    names = ("s1", "p", "s2", "q", "r", "s3")
    core = {n: lab.fact(t, of_group(t.space), "关于 G 的事实 " + n) for n in names}
    f8_space = t.space
    t.done()
    lab.mem("resident", "set", "--space", f8_space, "--facts", ",".join(str(core[n]) for n in names))
    # F10
    b, b2 = lab.person("f10-B"), lab.person("f10-B2")
    merged = {}
    for who, pid, text, body in (("f10-B", b, "记住我叫小北", "叫小北"), ("f10-B2", b2, "记住我住在杭州", "住在杭州")):
        t = lab.turn(who, text)
        merged[who] = (lab.fact(t, person(pid), body), t.entry)
        t.done()
    # G4
    lab.person("g04-A"), lab.person("g04-B")
    g4 = lab.group()
    t = lab.turn("g04-B", "大家一起回顾了上周的讨论", g4)
    review = lab.episode(t, myself("group", t.entry), "我翻了上周的聊天记录帮大家回顾", "帮群里回顾讨论")
    t.done()
    ask = lab.said("g04-A", "帮我翻一下上周的聊天记录", g4)
    # G11
    c, c2 = lab.person("g11-B"), lab.person("g11-B2")
    swim = lab.turn("g11-B", "我上周学会了游泳")
    swam = lab.episode(swim, person(c), "上周学会游泳", "学会游泳")
    swim.done()
    teeth = lab.turn("g11-B2", "我前天去看了牙医")
    lab.episode(teeth, person(c2), "前天看牙医", "看牙医")
    teeth.done()
    # G12
    lab.person("g12-A")
    d = lab.person("g12-B")
    g12 = lab.group()
    t = lab.turn("g12-B", "我昨天搬了新家")
    moved, d_home = lab.episode(t, person(d), "昨天搬新家", "B 搬家"), t.entry
    t.done()
    t = lab.turn("g12-B", "我在群里分享了搬家照片", g12)
    shared = lab.episode(t, member(d, t.space), "在群里分享搬家照片", "分享照片")
    looked = lab.episode(t, of_group(t.space), "群里看了搬家照片", "群里看照片")
    t.done()

    lab.fixture(*[authority(n, "explicit") for n, _ in merged.values()])
    lab.dream()
    first = lab.rendered(ask.entry)
    before = lab.turn(f8, "早", code)
    lab.retract_in(before, core["p"])
    before.done()
    lab.fixture(receipt(review, ask),
                ("INSERT INTO memory_conflict_flags(fact,role) SELECT id,'original' FROM memory_facts WHERE number=?",
                 (core["q"],)),
                ("INSERT INTO extract_fact_details(fact,valid_until) SELECT id,'2026-01-01T00:00:00+00:00' FROM"
                 " memory_facts WHERE number=? ON CONFLICT(fact) DO UPDATE SET valid_until=excluded.valid_until",
                 (core["r"],)))
    after = lab.said(f8, "午", code)
    ctx.equal("F8: retracted, contested and expired core facts leave the next turn and the rest keep their order",
              [sections(before.resident), sections(after.resident), lab.resident_matches(after)],
              [{GROUP: list(core.values())}, {GROUP: [core[n] for n in ("s1", "s2", "s3")]}, True])
    ctx.equal("F8: the core set row itself is left as the owner wrote it", lab.core(f8_space)["fact_ids"],
              list(core.values()))
    ctx.witness(RESIDENT + "test_f08_lifecycle_changes_drop_items_and_keep_order",
                "F8: retracted, contested and expired core facts leave the next turn and the rest keep their order",
                "F8: the core set row itself is left as the owner wrote it")

    # G4: the receipt hides the published title at once; as a chat event the same row admits it again.
    hidden = lab.said("g04-B", "上周聊了什么", g4)
    lab.fixture(("DELETE FROM memory_evidence WHERE kind='tool' AND fact=(SELECT id FROM memory_facts WHERE number=?)",
                 (review,)), cite(review, ask))
    lab.dream()
    direct = lab.said("g04-B", "再说一次", g4)
    ctx.equal("G4: a tool-receipt evidence row hides a published episode from the group, and a chat event admits it",
              [first["window"], review in marks(hidden.system), marks(direct.index), lab.index_matches(direct)],
              [[review], False, [review], True])
    ctx.check("G4: neither turn is given the episode outside the index", not hidden.stray and not direct.stray)
    ctx.witness(INDEX + "test_g04_tool_receipt_evidence_keeps_episode_out_of_group",
                "G4: a tool-receipt evidence row hides a published episode from the group, and a chat event admits it",
                "G4: neither turn is given the episode outside the index")

    # F10, G11
    roots = [lab.o.op("person", "merge", b2, b)["root"], lab.o.op("person", "merge", c2, c)["root"]]
    turns = [lab.said("f10-B", "合并后本人"), lab.said("f10-B2", "合并后的旧账号")]
    renders = [lab.mem("resident", "render", "--entry", entry)["text"] for _, entry in merged.values()]
    ctx.equal("F10: a merged person's facts render once by the root, the same from either account",
              [roots[0], len({t.resident for t in turns} | set(renders)), sections(turns[0].resident)],
              [b, 1, {EXPLICIT: [n for n, _ in merged.values()]}])
    ctx.witness(RESIDENT + "test_f10_merge_renders_once_by_root",
                "F10: a merged person's facts render once by the root, the same from either account")
    turns = [lab.said("g11-B", "合并后本人"), lab.said("g11-B2", "合并后的旧账号")]
    views = [lab.rendered(swim.entry), lab.rendered(teeth.entry)]
    ctx.equal("G11: after a merge both accounts render the root's index, without the other account's older episode",
              [roots[1], views[0] == views[1], [t.index == views[0]["index_text"] for t in turns],
               [marks(t.index) for t in turns], [t.stray for t in turns]],
              [c, True, [True, True], [[swam], [swam]], [[], []]])
    ctx.witness(INDEX + "test_g11_merged_person_renders_once_by_root",
                "G11: after a merge both accounts render the root's index, without the other account's older episode")

    # G12
    enabled = lab.rendered(d_home)
    lab.o.op("person", "set-enabled", d, "false")
    paused, group_paused = lab.rendered(d_home), lab.said("g12-A", "群里谁搬家了", g12)
    lab.o.op("person", "set-enabled", d, "true")
    group_back, back = lab.said("g12-A", "再看看", g12), lab.rendered(d_home)
    ctx.equal("G12: a paused person's episodes are hidden everywhere and return as they were",
              [enabled["window"], paused["index_text"], marks(group_paused.index), marks(group_back.index), back == enabled,
               group_paused.stray + group_back.stray],
              [[moved, shared], "", [looked], [shared, looked], True, []])
    ctx.witness(INDEX + "test_g12_disabled_person_episodes_hidden_until_enabled",
                "G12: a paused person's episodes are hidden everywhere and return as they were")


# ------------------------------------------------------------------- comparisons
def every(pool):
    return pool


def none(_pool):
    return []


def only(*wanted):
    return lambda pool: [n for n in pool if n in wanted]


def comparisons(ctx, lab):
    # K9, K10: what may not be shown in a group is not offered, listed or counted there either.
    lab.person("k09-A")
    b = lab.person("k09-B")
    code = lab.group()
    said = lab.turn("k09-B", "我其实很怕狗，别在群里说")
    afraid = lab.episode(said, myself("private", said.entry), "B 私下告诉我他怕狗", "B 怕狗", "2026-08-03")
    said.done()
    t = lab.turn("k09-B", "群里的一段日常聊天", code)
    rumour = lab.episode(t, myself("group", t.entry), "听说群里有人怕狗", "群里有人怕狗", "2026-08-01")
    climb = lab.episode(t, of_group(t.space), "周末群友一起爬山", "群里爬山", "2026-08-02")
    k9 = "space:" + t.space
    t.done()
    ids9 = lab.fill("k09-B", of_group(t.space), 16, "2026-09-01", "k09", code)
    for n in ("k10-A", "k10-B", "k10-C"):
        lab.person(n)
    code10 = lab.group()
    h = lab.turn("k10-C", "H 群里的一段日常聊天", lab.group())
    dinner = lab.episode(h, of_group(h.space), "H 群定了线下聚餐", "H 群聚餐", "2026-08-01")
    helper = lab.episode(h, myself("group", h.entry), "我在 H 群帮忙记人数", "帮 H 群记人数", "2026-08-02")
    greeting = lab.episode(h, of_group(h.space), "H 群的人来 G 群打招呼", "H 群来打招呼", "2026-08-04")
    h.done()
    g = lab.turn("k10-B", "G 群里的一段日常聊天", code10)
    review = lab.episode(g, myself("group", g.entry), "我翻了聊天记录帮群里回顾", "帮群里回顾", "2026-08-03")
    k10 = "space:" + g.space
    g.done()
    ask = lab.said("k10-A", "帮我翻一下上周的聊天记录", code10)
    ids10 = lab.fill("k10-B", of_group(g.space), 16, "2026-09-01", "k10", code10)
    lab.fixture(uncite(rumour), cite(rumour, said), cite(climb, said), receipt(review, ask), uncite(greeting),
                cite(greeting, g))
    pools, _ = lab.dream({k9: every, k10: every})
    for node, name, label, ids, leaked, who, where in (
            ("test_k09_private_origin_never_reaches_group_input_or_index", "K9: private-origin episodes", k9, ids9,
             [rumour, climb, afraid], "k09-A", code),
            ("test_k10_other_group_and_tool_receipt_episodes_stay_out", "K10: another group's and tool-receipt episodes",
             k10, ids10, [dinner, helper, review, greeting], "k10-B", code10)):
        turn, row = lab.said(who, "群里最近怎么样", where), lab.row(label)
        ctx.equal(name + " are neither offered, listed nor counted in the group",
                  [pools.get(label), row["memorable"], row["recent"], row["months"], months(turn.index),
                   [n for n in leaked if n in marks(turn.index)], turn.stray],
                  [[ids[0]], [ids[0]], ids[1:], {}, {}, [], []])
        ctx.equal(name + " leave only entries whose evidence rows fit the group",
                  [len(marks(turn.index)), lab.violations(marks(turn.index), space=label.split(":", 1)[1])], [16, []])
        if label == k9:
            home = lab.rendered(said.entry)["window"]
            ctx.equal("K9: the private chat lists its own SELF episode", [home, lab.violations(home, root=b)],
                      [[afraid], []])
            extra = "K9: the private chat lists its own SELF episode"
        else:
            ctx.equal("K10: the other group lists its own episodes", lab.rendered(h.entry)["window"], [dinner, helper])
            extra = "K10: the other group lists its own episodes"
        ctx.witness(MEMORABLE + node, name + " are neither offered, listed nor counted in the group",
                    name + " leave only entries whose evidence rows fit the group", extra)

    # K11, K13, K16, K24, K25, K30 and K34 share their runs, each on its own audiences.
    lab.person("k11-A"), lab.person("k11-B")
    code11 = lab.group()
    space11 = lab.said("k11-A", "群里的一段日常聊天", code11).space
    ids11 = lab.fill("k11-A", of_group(space11), 16, "2026-09-01", "k11", code11)
    private11 = lab.said("k11-B", "群里那件事其实是我私下说的")
    lab.person("k13")
    code13 = lab.group()
    home13 = lab.said("k13", "群里的一段日常聊天", code13)
    ids13 = lab.fill("k13", of_group(home13.space), 17, "2026-09-01", "k13", code13)
    b16 = lab.person("k16")
    code16 = lab.group()
    t = lab.turn("k16", "我在群里组织了一次桌游", code16)
    games, space16 = lab.episode(t, member(b16, t.space), "B 在群里组织了一次桌游", "B 组织桌游", "2026-08-01"), t.space
    t.done()
    ids16 = lab.fill("k16", of_group(space16), 16, "2026-09-01", "k16g", code16)
    lab.fill("k16", person(b16), 15, "2026-09-01", "k16b")
    b24, c24 = lab.person("k24-B"), lab.person("k24-B2")
    root24, old24 = lab.said("k24-B", "你好"), lab.said("k24-B2", "你好")
    ids24 = lab.fill("k24-B", person(b24), 2, "2026-09-01", "k24b")
    lab.fill("k24-B2", person(c24), 2, "2026-09-05", "k24c")
    lab.person("k25-A")
    b25 = lab.person("k25-B")
    code25 = lab.group()
    t = lab.turn("k25-B", "我在群里分享了搬家照片", code25)
    photos, g25 = lab.episode(t, member(b25, t.space), "B 在群里分享了搬家照片", "B 搬家照片", "2026-09-20"), t
    t.done()
    p25 = lab.said("k25-B", "你好")
    own25 = lab.fill("k25-B", person(b25), 2, "2026-09-01", "k25b")
    ids25 = lab.fill("k25-A", of_group(g25.space), 14, "2026-09-01", "k25g", code25)
    a30 = lab.person("k30")
    code30 = lab.group()
    t = lab.turn("k30", "群里的一段日常聊天", code30)
    eve, space30 = lab.episode(t, of_group(t.space), "去年一起跨年", "一起跨年", "2025-12-31"), t.space
    t.done()
    lab.fill("k30", of_group(space30), 15, "2026-09-01", "k30", code30)
    a34 = lab.person("k34")
    home34 = lab.said("k34", "你好")
    ids34 = lab.fill("k34", person(a34), 2, "2026-09-01", "k34")
    k11, k13, k30, k25 = ("space:" + s for s in (space11, home13.space, space30, g25.space))
    g16, p16 = "space:" + space16, "private:" + b16
    pools, _ = lab.dream({k11: only(ids11[0]), k13: only(*ids13[:2]), g16: only(games), p16: none, k30: only(eve)})
    ctx.equal("each seeded group keeps the impressions its comparison chose",
              [lab.row(k11)["memorable"], lab.row(k13)["memorable"], lab.row(k11)["recent"], lab.row(k13)["recent"]],
              [[ids11[0]], ids13[:2], ids11[1:], ids13[2:]])

    ctx.equal("K16: a member's episode is compared once per audience, each on its own",
              [pools[g16], pools[p16], lab.row(g16)["memorable"], lab.row(p16)["memorable"], lab.row(p16)["months"]],
              [[games, ids16[0]], [games], [games], [], {"2026-08": 1}])
    ctx.witness(MEMORABLE + "test_k16_person_group_episode_compared_per_audience",
                "K16: a member's episode is compared once per audience, each on its own")

    # K34: staged work is not read before the run ends.
    published = lab.rendered(home34.entry)
    new34 = lab.fill("k34", person(a34), 1, "2026-10-01", "k34n")
    # K24 merges, K25 pauses, K11's impression gains private evidence and K13's second one is retracted, then one run.
    stale24 = lab.row("private:" + c24)
    root = lab.o.op("person", "merge", c24, b24)["root"]
    views = [lab.rendered(root24.entry), lab.rendered(old24.entry)]
    old_turn = lab.said("k24-B2", "合并后的旧账号")
    ctx.equal("K24: the merged account renders the root's row, each episode once",
              [root, views[0] == views[1], views[0]["window"], old_turn.index == views[0]["index_text"],
               marks(old_turn.index), old_turn.stray], [b24, True, ids24, True, ids24, []])

    first25 = [lab.rendered(e.entry) for e in (g25, p25)]
    lab.o.op("person", "set-enabled", b25, "false")
    paused25, paused_home = lab.said("k25-A", "群里谁搬家了", code25), lab.rendered(p25.entry)
    lab.o.op("person", "set-enabled", b25, "true")
    back25 = [lab.rendered(e.entry) for e in (g25, p25)]
    ctx.equal("K25: a paused person's episodes leave both chats and return unchanged",
              [photos in first25[0]["window"], set(own25) <= set(first25[1]["window"]), photos in marks(paused25.system),
               paused25.stray, paused_home["index_text"], back25 == first25], [True, True, False, [], "", True])
    # The writer takes no new fact about a paused person, so this one is written just before the pause.
    t = lab.turn("k25-B", "我又发了新家的照片", code25)
    waiting = lab.episode(t, member(b25, t.space), "B 在群里又发了新家的照片", "新家照片", "2026-08-01")
    t.done()
    more25 = lab.fill("k25-A", of_group(g25.space), 2, "2026-10-01", "k25n", code25)
    lab.o.op("person", "set-enabled", b25, "false")

    seen11 = lab.said("k11-A", "看看长期印象", code11)
    lab.retract("k13", ids13[1], code13)
    hidden13 = lab.rendered(home13.entry)
    # K30: an episode saved by the tool has no title, and is in the index only after the run.
    t = lab.turn("k30", "记一下：我今天第一次做了蛋糕")
    t.tools(call("save-cake", "save_memory", {"target": {"person_id": a30}, "content": "今天第一次做了蛋糕",
                                              "kind": "episode", "quote": "我今天第一次做了蛋糕"}))
    cake = lab.o.rows("SELECT number FROM memory_facts WHERE created_execution=?", t.execution)
    t.done()
    ctx.equal("K30: save_memory writes one episode", len(cake), 1)
    cake, home30 = cake[0][0], t.entry
    unpublished = lab.rendered(home30)
    lab.fixture(cite(ids11[0], private11))
    lost11, still11 = lab.said("k11-A", "再看看长期印象", code11), lab.row(k11)

    run = lab.begin()
    offered = {a["owner"]: a["pool"] for a in run["episodes"] if a["needs_selection"]}
    lab.mem("dream", "stage", run["run"], json.dumps({"episodes": {k25: {"selected": [], "reason": "日常"}}}))
    during = lab.rendered(home34.entry)
    lab.finish(run)
    index = ("index_text", "memorable", "window", "through")
    after34 = lab.rendered(home34.entry)
    ctx.equal("K34: while a run holds its work the index is the last published one, and finishing publishes the new row",
              [[during[k] for k in index], after34["window"]], [[published[k] for k in index], ids34 + new34])
    ctx.witness(MEMORABLE + "test_k34_new_selection_stays_out_of_the_prompt_until_finalization",
                "K34: while a run holds its work the index is the last published one, and finishing publishes the new row")

    row = lab.row(k11)
    ctx.equal("K11: an impression that gains private evidence is hidden at the next turn and dropped by the next run",
              [sections(seen11.index)[LASTING], ids11[0] in marks(lost11.system), lost11.stray, still11["memorable"],
               k11 in offered, row["memorable"], ids11[0] in row["recent"], row["months"]],
              [[ids11[0]], False, [], [ids11[0]], False, [], False, {}])
    ctx.witness(MEMORABLE + "test_k11_changed_evidence_hides_now_and_drops_at_the_run",
                "each seeded group keeps the impressions its comparison chose",
                "K11: an impression that gains private evidence is hidden at the next turn and dropped by the next run")

    row24 = lab.row("private:" + b24)
    ctx.equal("K24: the next run counts the merged account's episodes by month and leaves its old row alone",
              [row24["recent"], row24["months"], lab.row("private:" + c24)], [ids24, {"2026-09": 2}, stale24])
    ctx.witness(MEMORABLE + "test_k24_merged_person_renders_the_root_row",
                "K24: the merged account renders the root's row, each episode once",
                "K24: the next run counts the merged account's episodes by month and leaves its old row alone")

    group30, private30 = lab.said("k30", "群里的长期印象", code30), lab.rendered(home30)
    ctx.check("K30: an impression of last year shows its whole date",
              "- 2025-12-31 一起跨年（fact:%d）" % eve in group30.index.split("\n") and not group30.stray)
    ctx.equal("K30: an untitled episode enters the index at the run, under the placeholder",
              [cake in unpublished["memorable"] + unpublished["window"],
               "- %s （未命名经历）（fact:%d）" % (lab.today(cake), cake) in private30["index_text"].split("\n")],
              [False, True])
    ctx.witness(MEMORABLE + "test_k30_last_year_dates_and_untitled_lines",
                "K30: save_memory writes one episode",
                "K30: an impression of last year shows its whole date",
                "K30: an untitled episode enters the index at the run, under the placeholder")

    held = [lab.row(k25)["recent"], lab.row("private:" + b25)["recent"]]
    quiet = lab.rendered(p25.entry)
    lab.o.op("person", "set-enabled", b25, "true")
    again = [lab.rendered(e.entry)["window"] for e in (g25, p25)]
    ctx.equal("K25: a run during the pause offers none of the person's episodes and keeps them listed",
              [offered[k25], held, quiet["index_text"], quiet["memorable"] + quiet["window"]],
              [ids25[:2], [[waiting, *ids25[2:], photos, *more25], [waiting, *own25, photos]], "", []])
    ctx.equal("K25: enabled again, both windows show them, the waiting leaver outside the group's",
              again, [[*ids25[2:], photos, *more25], [waiting, *own25, photos]])
    t = lab.turn("k25-B", "我回来了", code25)
    later = lab.episode(t, member(b25, t.space), "B 恢复后在群里聊天", "B 回来了")
    t.done()

    emptied = lab.row(k13)
    ctx.equal("K13: a retracted impression leaves its place empty, before the run and after it",
              [hidden13["memorable"], k13 in offered, emptied["memorable"]], [[ids13[0]], False, [ids13[0]]])
    lab.fill("k13", of_group(home13.space), 1, "2026-10-01", "k13n", code13)
    pools, _ = lab.dream({k13: every, k25: none})
    ctx.equal("K13: the place is filled only by the next leaver's comparison", [pools[k13], lab.row(k13)["memorable"]],
              [[ids13[0], ids13[2]], [ids13[0], ids13[2]]])
    ctx.witness(MEMORABLE + "test_k13_emptied_slot_is_not_backfilled",
                "each seeded group keeps the impressions its comparison chose",
                "K13: a retracted impression leaves its place empty, before the run and after it",
                "K13: the place is filled only by the next leaver's comparison")
    final = lab.row(k25)["recent"]
    ctx.equal("K25: visible again, the waiting leaver is compared once",
              [pools[k25], later in final, set(more25) <= set(final), waiting in final],
              [[waiting, ids25[2]], True, True, False])
    ctx.witness(MEMORABLE + "test_k25_disabled_person_hidden_and_not_offered",
                "K25: a paused person's episodes leave both chats and return unchanged",
                "K25: a run during the pause offers none of the person's episodes and keeps them listed",
                "K25: enabled again, both windows show them, the waiting leaver outside the group's",
                "K25: visible again, the waiting leaver is compared once")


def long_index(ctx, lab):
    """K21: 300 episodes of one private chat."""
    a = lab.person("k21")
    label = "private:" + a
    ids = lab.fill("k21", person(a), 300, "2026-01-01", "k21")
    chosen = ids[0:285:28][:10]
    pools, _ = lab.dream({label: only(*chosen)})
    turn = lab.said("k21", "列一下经历")
    listed = {*ids[-15:], *chosen}

    def expected(*gone):
        counts = {}
        for i, n in enumerate(ids):
            if n not in listed and n not in gone:
                month = on("2026-01-01", i)[:7]
                counts[month] = counts.get(month, 0) + 1
        return counts
    ctx.equal("K21: of 300 episodes ten impressions and fifteen recent ones are listed and the months count the rest",
              [pools[label] == ids[:285], sections(turn.index)[LASTING], sections(turn.index)[WINDOW],
               len(marks(turn.index)), months(turn.index), sum(months(turn.index).values()), turn.stray],
              [True, chosen, ids[-15:], 25, expected(), 275, []])
    lab.retract("k21", ids[1])
    pools, _ = lab.dream({label: every})
    turn = lab.said("k21", "再列一下")
    ctx.equal("K21: a retracted archived episode leaves its month at the next run, without a comparison",
              [pools, months(turn.index), sum(months(turn.index).values()), turn.stray], [{}, expected(ids[1]), 274, []])
    ctx.witness(MEMORABLE + "test_k21_month_counts_add_up",
                "K21: of 300 episodes ten impressions and fifteen recent ones are listed and the months count the rest",
                "K21: a retracted archived episode leaves its month at the next run, without a comparison")


def index_fault(ctx, lab):
    """K29: a row the index reader cannot decode."""
    a = lab.person("k29")
    t = lab.turn("k29", "周报周五交")
    rule = lab.fact(t, person(a), "周报周五交")
    t.done()
    lab.fill("k29", person(a), 3, "2026-09-01", "k29")
    lab.fixture(authority(rule, "explicit"))
    lab.dream()
    healthy = lab.said("k29", "渲染正常")
    lab.fixture(("UPDATE memory_episode_indexes SET months='{\"2026-09\":\"unreadable\"}' WHERE owner_kind='private'"
                 " AND owner_id=?", (a,)))
    mark = len(lab.log.read_bytes())
    failed = lab.turn("k29", "目录读取出错也要回复").done("收到")
    lines = lab.logged(mark).count("memory_episode_index_render_failed")
    # Later runs read every row.
    lab.fixture(("UPDATE memory_episode_indexes SET months='{}' WHERE owner_kind='private' AND owner_id=?", (a,)))
    ctx.equal("K29: an unreadable index row costs the turn its index only: it is answered and keeps its resident segment",
              [bool(healthy.index), sections(healthy.resident), CATALOG in failed.system, failed.stray, failed.asked,
               failed.resident == healthy.resident, lines, "收到" in str(failed.answered())],
              [True, {EXPLICIT: [rule]}, False, [], True, True, 1, True])
    ctx.witness(MEMORABLE + "test_k29_row_read_failure_keeps_the_turn",
                "K29: an unreadable index row costs the turn its index only: it is answered and keeps its resident segment")


def prompt(t):
    return json.dumps(t.wire["messages"], ensure_ascii=False)


def contest(number):
    return ("INSERT INTO memory_conflict_flags(fact,role) SELECT id,'original' FROM memory_facts WHERE number=?",
            (number,))


def settle(number):
    return "DELETE FROM memory_conflict_flags WHERE fact=(SELECT id FROM memory_facts WHERE number=?)", (number,)


def publications(ctx, lab):
    """F22, G7, G13, G14, G15 and G22: what is written between two Dream runs is in no part of a prompt."""
    a22, a7, a14, a15, a22g = (lab.person(n) for n in ("f22", "g07", "g14", "g15", "g22"))
    a13, b13 = lab.person("g13-A"), lab.person("g13-B")
    # F22: two explicit facts that contradict, and a contested third.
    t = lab.turn("f22", "记住：我早上喝咖啡")
    coffee = lab.fact(t, person(a22), "早上喝咖啡")
    t.done()
    t = lab.turn("f22", "记住：我现在早上改喝茶了")
    tea, fasting = lab.fact(t, person(a22), "早上改喝茶了"), lab.fact(t, person(a22), "不吃早饭")
    t.done()
    # G7
    t = lab.turn("g07", "上周我们讨论了新家的装修")
    e0 = lab.episode(t, person(a7), "和 A 讨论新家装修", "讨论装修")
    t.done()
    # G13
    code = lab.group()
    t = lab.turn("g13-A", "我上周去了一趟苏州")
    trip = lab.episode(t, person(a13), "上周去苏州", "去苏州")
    t.done()
    t = lab.turn("g13-B", "群里周五一起打了羽毛球", code)
    played = [lab.episode(t, of_group(t.space), "周五打羽毛球", "打羽毛球"),
              lab.episode(t, member(b13, t.space), "周五约大家打球", "B 约球")]
    t.done()
    old14 = lab.fill("g14", person(a14), 3, "2026-01-01", "旧事")
    # G15
    t = lab.turn("g15", "记住：周报周五交，我上周去了杭州")
    rule, hangzhou = lab.fact(t, person(a15), "周报周五交"), lab.episode(t, person(a15), "上周去杭州", "去杭州")
    t.done()
    # G22
    t = lab.turn("g22", "最近去了两次博物馆")
    e1, home22 = lab.episode(t, person(a22g), "第一次去博物馆", "博物馆一"), t.entry
    t.done()
    lab.fixture(*[authority(n, "explicit") for n in (coffee, tea, fasting, rule)], contest(fasting))
    unpublished = lab.said("f22", "第一次整理前")
    renders = [lab.rendered(home22)]
    lab.dream()

    turn = lab.said("f22", "早上喝什么")
    header = turn.resident.split("\n")[0]
    ctx.equal("F22: contradicting explicit facts both render in number order after the first Dream, the contested one never",
              [unpublished.resident, sections(turn.resident), lab.resident_matches(turn)],
              ["", {EXPLICIT: [coffee, tea]}, True])
    ctx.check("F22: the header says the larger number wins and names no owner",
              "以编号大的为准" in header and "所有者" not in header)
    ctx.witness(RESIDENT + "test_f22_contradicting_explicit_facts_both_render_by_id",
                "F22: contradicting explicit facts both render in number order after the first Dream, the contested one never",
                "F22: the header says the larger number wins and names no owner")

    before7 = lab.said("g07", "早上好")
    t = lab.turn("g07", "今天下午去爬了香山，晚上在家做了红烧肉")
    new7 = [lab.episode(t, person(a7), "A 说下午爬了香山。", "A 去爬香山"),
            lab.episode(t, person(a7), "A 说晚上做了红烧肉。", "A 做红烧肉")]
    t.done()
    turns7 = [lab.said("g07", "第一轮"), lab.said("g07", "第二轮")]
    t = lab.turn("g13-A", "苏州的面很好吃")
    noodles = lab.episode(t, person(a13), "苏州吃了面", "苏州吃面")
    t.done()
    t = lab.turn("g13-B", "羽毛球聊得很开心", code)
    chatted = lab.episode(t, myself("group", t.entry), "我陪群友聊了羽毛球", "聊羽毛球")
    t.done()
    new14 = lab.fill("g14", person(a14), 30, "2026-11-01", "新事")
    t = lab.turn("g22", "又去了一次")
    e2 = lab.episode(t, person(a22g), "第二次去博物馆", "博物馆二")
    t.done()
    t = lab.turn("g15", "杭州的龙井很好喝")
    tea15 = lab.episode(t, person(a15), "杭州喝了龙井", "喝龙井")
    t.done()

    # Not a witness of G7, G24 or K1: upstream's writer there is self-reflection, which this core does not run.
    ctx.equal("G7: episodes written since the last Dream leave the system message as it was, whatever is asked",
              [[marks(t.index) for t in (before7, *turns7)], len({t.system for t in (before7, *turns7)}),
               [n for n in new7 for t in turns7 if n in marks(prompt(t))],
               [title for title in ("A 去爬香山", "A 做红烧肉") for t in turns7 if title in prompt(t)]],
              [[[e0]] * 3, 1, [], []])

    for who, group, listed, fresh in (("g13-A", None, [trip], noodles), ("g13-B", code, played, chatted)):
        t = lab.turn(who, "读一下经历", group)
        shown = lab.rendered(t.entry)
        read = [t.tools(call("read-%s-%d" % (who, n), "search_memory", {"fact_id": n}))[0] for n in (*listed, fresh)]
        ctx.equal("G13: listed and unpublished episodes all read back by number in the %s chat, which lists only the former"
                  % ("group" if group else "private"),
                  [marks(t.index), t.index == shown["index_text"], fresh in marks(prompt(t)),
                   [[row["fact_id"] for row in r["memories"]] for r in read]],
                  [listed, True, False, [[n] for n in (*listed, fresh)]])
        t.done()
    ctx.witness(INDEX + "test_g13_every_listed_id_is_readable_in_the_same_chat",
                "G13: listed and unpublished episodes all read back by number in the private chat, which lists only the former",
                "G13: listed and unpublished episodes all read back by number in the group chat, which lists only the former")

    turn = lab.said("g14", "列一下经历")
    ctx.equal("G14: thirty episodes written in the day are neither listed nor counted in the prompt",
              [marks(turn.index), [n for n in new14 if n in marks(prompt(turn))], "新事0" in prompt(turn),
               "另有 10 条" in prompt(turn), turn.stray, lab.index_matches(turn)], [old14, [], False, False, [], True])
    ctx.witness(INDEX + "test_g14_daytime_writes_do_not_publish_titles_or_overflow_counts",
                "G14: thirty episodes written in the day are neither listed nor counted in the prompt")

    healthy = lab.said("g15", "渲染正常")
    lab.fixture(("UPDATE memory_episode_indexes SET months='{\"2026-09\":\"unreadable\"}' WHERE owner_kind='private'"
                 " AND owner_id=?", (a15,)))
    mark = len(lab.log.read_bytes())
    failed = lab.turn("g15", "渲染出错也要回复").done("收到")
    lines = lab.logged(mark).count("memory_episode_index_render_failed")
    lab.fixture(("UPDATE memory_episode_indexes SET months='{}' WHERE owner_kind='private' AND owner_id=?", (a15,)))
    ctx.equal("G15: a failing index costs the turn the index alone, and an unpublished episode takes no other place",
              [marks(healthy.index), sections(healthy.resident), CATALOG in failed.system, failed.stray, failed.asked,
               tea15 in marks(prompt(failed)), failed.resident == healthy.resident, lines, "收到" in str(failed.answered())],
              [[hangzhou], {EXPLICIT: [rule]}, False, [], True, False, True, 1, True])
    ctx.witness(INDEX + "test_g15_render_failure_keeps_the_turn_and_the_resident_segment",
                "G15: a failing index costs the turn the index alone, and an unpublished episode takes no other place")

    renders.append(lab.rendered(home22))
    turn = lab.said("g22", "博物馆好玩吗")
    lab.dream({"private:" + a14: none})
    renders.append(lab.rendered(home22))
    ctx.equal("G22: an episode is listed once, from the Dream after it was written, and is nowhere before",
              [[r["memorable"] + r["window"] for r in renders], marks(turn.index), "博物馆二" in prompt(turn)],
              [[[], [e1], [e1, e2]], [e1], False])
    ctx.witness(INDEX + "test_g22_one_place_per_episode_at_any_time",
                "G22: an episode is listed once, from the Dream after it was written, and is nowhere before")
    after7 = lab.said("g07", "次日")
    ctx.equal("G7: the next Dream lists them", [marks(after7.index), "A 去爬香山（fact:%d）" % new7[0] in after7.index],
              [[e0, *new7], True])


def owner_edits(ctx, lab):
    """K6, K17, K18, K19, K20 and K25: void choices, the owner's edits and contests wait for a publication."""
    lab.person("k06"), lab.person("k17"), lab.person("k18"), lab.person("k25c")
    a19 = lab.person("k19")
    codes = {n: lab.group() for n in ("k06", "k17", "k18", "k19", "k25c")}
    homes = {n: lab.said(n, "群里的一段日常聊天", codes[n]) for n in codes}
    label = {n: "space:" + homes[n].space for n in homes}
    ids = {n: lab.fill(n, of_group(homes[n].space), 16, "2026-09-01", n, codes[n]) for n in ("k06", "k17", "k18", "k25c")}
    group19 = lab.fill("k19", of_group(homes["k19"].space), 18, "2026-09-01", "k19g", codes["k19"])
    home19, own19 = lab.said("k19", "你好"), "private:" + a19
    private19 = lab.fill("k19", person(a19), 17, "2026-09-01", "k19a")

    def plans(*entries):
        return {"plans": [p for e in entries for p in lab.mem("episodes", "generate", "--entry", e)["plans"]]}
    unbuilt = [lab.rendered(h.entry) for h in (homes["k19"], home19)]
    stale = plans(homes["k19"].entry, home19.entry)
    rowless = [lab.row(label["k19"]), lab.row(own19)]
    ctx.equal("K20: an audience without a row reads as an empty index, whatever runs finished before",
              [[r["index_text"], r["memorable"] + r["window"]] for r in unbuilt], [["", []]] * 2)
    # Not a witness of K20: its `episodes check` report has no command here.
    lab.dream({label["k19"]: only(group19[1]), own19: only(private19[1]),
               **{label[n]: only(ids[n][0]) for n in ids}})

    # K19
    refused = lab.mem("episodes", "apply", json.dumps(stale))
    kept = lab.row(label["k19"])
    ctx.equal("K19: generate writes no row, and a plan older than the rows a Dream built is refused",
              [rowless, refused["applied"], [r["code"] for r in refused["rejected"]], kept["revision"]],
              [[None, None], [], ["revision_changed"] * 2, 1])
    fresh = plans(homes["k19"].entry, home19.entry)
    for p in fresh["plans"]:
        if p["owner"] == own19:
            p["memorable"] = [private19[0]]
    original19 = lab.rendered(home19.entry)
    lab.mem("episodes", "apply", json.dumps(fresh))
    pending19, row, mine = lab.rendered(home19.entry), lab.row(label["k19"]), lab.row(own19)
    ctx.equal("K19: an untouched plan leaves its row unlocked, one the owner edited locks it",
              [row["memorable"], bool(row["locked"]), row["recent"], mine["memorable"], bool(mine["locked"]),
               [m["source"] for m in lab.mem("episodes", "show", "--entry", home19.entry)["memorable"]]],
              [[group19[1]], False, group19[-15:], [private19[0]], True, ["owner"]])

    # K6
    new6 = lab.fill("k06", of_group(homes["k06"].space), 1, "2026-10-01", "k06n", codes["k06"])
    stable, me, seen = lab.row(label["k06"]), label["k06"], []
    for wrong in ([ids["k06"][0], new6[0] + 100000], [ids["k06"][0]] * 2):
        pools, done = lab.dream({me: lambda _pool, wrong=wrong: wrong})
        turn = lab.said("k06", "看看目录", codes["k06"])
        seen.append([pools[me], [r["code"] for r in done["rejected"] if r["owner"] == me], lab.row(me) == stable,
                     marks(turn.index)])
    pair = ids["k06"][:2]
    ctx.equal("K6: an unknown and a repeated pick each void the whole result, named once, and nothing moves",
              seen, [[pair, [code], True, ids["k06"]] for code in ("unknown_alias", "duplicate_alias")])
    published19 = lab.rendered(home19.entry)
    ctx.equal("K19: the owner's impression waits for the next Dream", [pending19 == original19, original19["memorable"],
                                                                 published19["memorable"]],
              [True, [private19[1]], [private19[0]]])
    ctx.witness(MEMORABLE + "test_k19_first_version_generate_and_apply",
                "K19: generate writes no row, and a plan older than the rows a Dream built is refused",
                "K19: an untouched plan leaves its row unlocked, one the owner edited locks it",
                "K19: the owner's impression waits for the next Dream")
    pools, _ = lab.dream({me: only(*pair)})
    accepted, shown = lab.row(me), lab.rendered(homes["k06"].entry)
    ctx.equal("K6: a valid retry compares the same pool and is published",
              [pools[me], accepted["memorable"], accepted["recent"], sorted(shown["memorable"] + shown["window"])],
              [pair, pair, [*ids["k06"][2:], *new6], sorted([*ids["k06"], *new6])])
    ctx.witness(MEMORABLE + "test_k06_invalid_outputs_void_the_whole_result",
                "K6: an unknown and a repeated pick each void the whole result, named once, and nothing moves",
                "K6: a valid retry compares the same pool and is published")

    # K17
    entry, me, mine = homes["k17"].entry, label["k17"], ids["k17"]
    original = lab.rendered(entry)
    lab.mem("episodes", "set", "--entry", entry, "--facts", "")
    first_edit = lab.rendered(entry)
    lab.mem("episodes", "set-title", mine[3], "群里定下出行日期")
    lab.mem("episodes", "set", "--entry", entry, "--facts", str(mine[3]))
    pending, locked = lab.rendered(entry), lab.row(me)
    new17 = lab.fill("k17", of_group(homes["k17"].space), 2, "2026-10-01", "k17n", codes["k17"])
    # K18: the owner writes while the comparison runs.
    lab.fill("k18", of_group(homes["k18"].space), 1, "2026-10-01", "k18n", codes["k18"])
    before18 = lab.rendered(homes["k18"].entry)
    run = lab.begin()
    offered = {a["owner"]: [a["needs_selection"], a["pool"]] for a in run["episodes"]}
    lab.mem("episodes", "set", "--entry", homes["k18"].entry, "--facts", str(ids["k18"][5]))
    written, pending18 = lab.row(label["k18"]), lab.rendered(homes["k18"].entry)
    done = lab.finish(run, {label["k18"]: {"selected": offered[label["k18"]][1], "reason": "值得长期记得"}})
    kept18, after18 = lab.row(label["k18"]), lab.rendered(homes["k18"].entry)
    moved, published = lab.row(me), lab.rendered(entry)
    lab.mem("episodes", "unlock", "--entry", entry)
    lab.fill("k17", of_group(homes["k17"].space), 1, "2026-10-10", "k17u", codes["k17"])
    pools, _ = lab.dream({me: only(mine[3]), label["k18"]: every})
    ctx.equal("K17: the owner's impressions and title wait for the next Dream, the first edit's view kept through the later ones",
              [first_edit == original, pending == original, locked["memorable"], published["memorable"],
               "群里定下出行日期" in original["index_text"], "群里定下出行日期" in published["index_text"]],
              [True, True, [mine[3]], [mine[3]], False, True])
    rest = [n for n in mine if n != mine[3]]
    ctx.equal("K17: a locked row archives its leavers without a comparison, and an unlocked one is compared again",
              [offered[me][0], locked["recent"], moved["recent"], moved["memorable"], pools.get(me)],
              [False, rest[1:], [*rest[2:], *new17], [mine[3]], [mine[2], mine[3]]])
    # Not a witness of K17: upstream also reads the lock, the swaps of the week and the titles from commands
    # (`episodes status`, `show --content`) this core does not have.
    ctx.equal("K18: an owner's edit during the comparison wins and is shown from that run's publication",
              [pending18 == before18, [c["code"] for c in done["conflicts"] if c["owner"] == label["k18"]],
               kept18 == written, kept18["memorable"], after18["memorable"], label["k18"] in pools],
              [True, ["revision_changed"], True, [ids["k18"][5]], [ids["k18"][5]], False])
    ctx.equal("K18: the kept impression is the owner's",
              [m["source"] for m in lab.mem("episodes", "show", "--entry", homes["k18"].entry)["memorable"]], ["owner"])
    ctx.witness(MEMORABLE + "test_k18_owner_change_during_the_call_wins",
                "K18: an owner's edit during the comparison wins and is shown from that run's publication",
                "K18: the kept impression is the owner's")

    # K25, contested
    entry, me, mine = homes["k25c"].entry, label["k25c"], ids["k25c"]

    def impressions():
        return json.loads(lab.o.rows("SELECT memorable FROM memory_episode_indexes WHERE owner_kind='space' AND owner_id=?",
                                     homes["k25c"].space)[0][0])
    lab.fixture(contest(mine[0]))
    hidden = lab.rendered(entry)
    quiet, _ = lab.dream({me: every})
    kept = impressions()
    (new25,) = lab.fill("k25c", of_group(homes["k25c"].space), 1, "2026-10-01", "k25n", codes["k25c"])
    pools, _ = lab.dream({me: every})
    contested, before = impressions(), lab.rendered(entry)
    lab.fixture(settle(mine[0]))
    pending = lab.rendered(entry)
    lab.dream()
    resolved = lab.rendered(entry)
    ctx.equal("K25: a contested impression is hidden at once and keeps its place without a comparison",
              [mine[0] in hidden["memorable"] + hidden["window"], me in quiet, [m["fact_id"] for m in kept], pools[me],
               [m["fact_id"] for m in contested], contested[0] == kept[0]],
              [False, False, [mine[0]], [mine[1]], mine[:2], True])
    ctx.equal("K25: a settled contest shows the impression again only at the next Dream",
              [mine[0] in pending["memorable"] + pending["window"], pending == before, resolved["memorable"],
               resolved["window"]], [False, True, mine[:2], [*mine[2:], new25]])
    ctx.witness(MEMORABLE + "test_k25_contested_impression_returns_after_resolution",
                "K25: a contested impression is hidden at once and keeps its place without a comparison",
                "K25: a settled contest shows the impression again only at the next Dream")


def explicit_places(ctx, lab):
    """F28: thirty explicit places and ten core ones; what leaves in the day is not refilled before a Dream."""
    a, _ = lab.person("f28-A"), lab.person("f28-B")
    explicit, code = [], lab.group()
    for start in (0, 20):
        t = lab.turn("f28-A", "记住这些规则（%d）" % start)
        explicit += [lab.fact(t, person(a), "规则 %02d" % i) for i in range(start, start + 20)]
        t.done()
    t = lab.turn("f28-B", "关于本群的一些事", code)
    core, space = [lab.fact(t, of_group(t.space), "G 的事实 %02d" % i) for i in range(15)], t.space
    t.done()
    lab.o.svc.command("operator", "memory", "resident", "set", "--space", space, "--facts",
                      ",".join(str(n) for n in core[:11]), accepted=False, name="F28: eleven core facts are refused")
    ctx.equal("F28: the refused core set writes no row", lab.core(space), None)

    def expires(number, offset):
        return ("INSERT INTO extract_fact_details(fact,valid_until) SELECT id,strftime('%Y-%m-%dT%H:%M:%SZ','now',?)"
                " FROM memory_facts WHERE number=? ON CONFLICT(fact) DO UPDATE SET valid_until=excluded.valid_until",
                (offset, number))
    lab.fixture(*[authority(n, "explicit") for n in explicit], expires(explicit[2], "+1 hour"))
    lab.dream()
    lab.fixture(raw_set(space, core))

    def view(t):
        shown = lab.mem("resident", "render", "--entry", t.entry)
        note = re.findall(r"（另有 (\d+) 条明确记忆未常驻，可用 search_memory 查）", t.resident)
        return [sections(t.resident)[EXPLICIT], [int(n) for n in note], shown["omitted_explicit"]]
    owner, group = lab.said("f28-A", "列一下规则"), lab.said("f28-B", "关于本群", code)
    ctx.equal("F28: the first thirty explicit facts and the first ten core facts render, the rest counted",
              [view(owner), sections(group.resident)[GROUP]], [[explicit[:30], [10], 10], core[:10]])
    t = lab.turn("f28-A", "记住一条新规则")
    explicit.append(lab.fact(t, person(a), "规则 40"))
    t.done()
    lab.fixture(authority(explicit[40], "explicit"))
    pending = lab.said("f28-A", "再列一下规则")
    ctx.equal("F28: a new explicit fact changes neither the segment nor its count before a Dream",
              [pending.resident == owner.resident, view(pending)[2]], [True, 10])
    lab.dream()
    published = view(lab.said("f28-A", "整理后列一下规则"))
    lab.retract("f28-A", explicit[0])
    lab.fixture(contest(explicit[1]))
    lab.fixture(settle(explicit[1]))
    withdrawn = view(lab.said("f28-A", "更新后"))
    # Upstream moves its clock past the expiry. Here the expiry moves to now, a later second than the publication's.
    time.sleep(1.1)
    lab.fixture(expires(explicit[2], "+0 seconds"))
    expired = view(lab.said("f28-A", "到期后"))
    lab.dream()
    refilled = view(lab.said("f28-A", "再次整理后"))
    ctx.equal("F28: a Dream counts the new fact in; a retraction, a contest and an expiry then only empty their places",
              [published, withdrawn, expired],
              [[explicit[:30], [11], 11], [explicit[2:30], [11], 11], [explicit[3:30], [11], 11]])
    ctx.equal("F28: the next Dream fills the places again and shows the settled fact",
              refilled, [[explicit[1], *explicit[3:32]], [9], 9])
    # A message that only states something corrects a rule in place, so the rule rests on no request any more.
    t = lab.turn("f28-A", "规则 03 其实早就改了")
    t.tools(call("read-rule", "search_memory", {"fact_id": explicit[3]}))
    changed, = t.tools(call("correct-rule", "edit_memory", {"action": "correct", "fact_id": explicit[3], "content": "规则 03 改过"}))
    t.done()
    corrected = view(lab.said("f28-A", "更正后"))
    lab.dream()
    moved_up = view(lab.said("f28-A", "更正再整理后"))
    ctx.equal("F28: a correction without a request leaves its explicit place empty until the next Dream fills it",
              [changed.get("fact_id"), corrected, moved_up],
              [explicit[3], [[explicit[1], *explicit[4:32]], [9], 9], [[explicit[1], *explicit[4:33]], [8], 8]])
    ctx.witness(RESIDENT + "test_f28_caps_and_overflow_line",
                "F28: eleven core facts are refused", "F28: the refused core set writes no row",
                "F28: the first thirty explicit facts and the first ten core facts render, the rest counted",
                "F28: a new explicit fact changes neither the segment nor its count before a Dream",
                "F28: a Dream counts the new fact in; a retraction, a contest and an expiry then only empty their places",
                "F28: the next Dream fills the places again and shows the settled fact")


def owner_scene(ctx, lab):
    """F7, F13 and F16 on upstream's owner scene. Last: from here every private chat may show SELF principles."""
    a, _ = lab.person("own-A"), lab.person("own-B")
    code = lab.group()
    t = lab.turn("own-A", "记住：委派的任务写审最多三轮")
    rule = lab.fact(t, person(a), "委派任务的写审最多三轮")
    report = lab.fact(t, person(a), "汇报时区分本地修改、验证与提交")
    principle = lab.fact(t, myself("global"), "不确定时先查证再回答")
    t.done()
    t = lab.turn("own-A", "我平时用 Python 和 Rust")
    lang = lab.fact(t, person(a), "平时用 Python 和 Rust")
    legacy = lab.fact(t, person(a), "  称呼他   老板  ")
    t.done()
    t = lab.turn("own-A", "群里先发预告再开活动", code)
    here = lab.fact(t, myself("group", t.entry), "在 G 群发言前先看预告")
    t.done()
    t = lab.turn("own-B", "这件事替我保密")
    secret = lab.fact(t, myself("private", t.entry), "替 B 保密")
    t.done()
    t = lab.turn("own-B", "本群周五观影", code)
    core = lab.fact(t, of_group(t.space), "每周五群内观影")
    t.done()
    lab.mem("resident", "set", "--self", "--facts", "%d,%d,%d" % (principle, here, secret))
    lab.mem("resident", "set", "--space", t.space, "--facts", str(core))
    # An imported fact has no evidence row.
    lab.fixture(*[authority(n, "explicit") for n in (rule, report, lang, legacy)], uncite(legacy))
    lab.dream()
    turns = [lab.said("own-A", "第 %d 轮" % i) for i in range(5)]
    ctx.equal("F7: five turns without a resident change carry the same bytes",
              [len({t.resident for t in turns}), sections(turns[0].resident), lab.resident_matches(turns[0])],
              [1, {EXPLICIT: [rule, report, lang, legacy], PRINCIPLES: [principle]}, True])
    ctx.check("F7: whitespace is folded, the text otherwise unchanged",
              "- 称呼他 老板（fact:%d）" % legacy in turns[0].resident.split("\n"))
    ctx.witness(RESIDENT + "test_f07_five_turns_are_byte_identical",
                "F7: five turns without a resident change carry the same bytes",
                "F7: whitespace is folded, the text otherwise unchanged")

    expected = {"own-A": [rule, report, lang, legacy, principle], "own-B": [core, here]}
    for who, group in (("own-A", None), ("own-B", code)):
        t = lab.turn(who, "读一下记忆", group)
        lines = {marks(line)[0]: line for line in t.resident.split("\n") if marks(line)}
        read = [t.tools(call("read-%s-%d" % (who, n), "search_memory", {"fact_id": n}))[0]["memories"][0] for n in marks(t.resident)]
        ctx.equal("F13: every rendered fact reads back by its number with the same text in the %s chat"
                  % ("group" if group else "private"),
                  [marks(t.resident), ["- %s（fact:%s）" % (" ".join(str(r.get("content")).split()), r.get("fact_id"))
                                       for r in read], lab.resident_matches(t)],
                  [expected[who], [lines[n] for n in expected[who]], True])
        t.done()
    ctx.witness(RESIDENT + "test_f13_every_rendered_fact_is_readable_in_the_same_chat",
                "F13: every rendered fact reads back by its number with the same text in the private chat",
                "F13: every rendered fact reads back by its number with the same text in the group chat")

    # F16: a set row the resident reader cannot decode.
    lab.fixture(("UPDATE memory_resident_sets SET considered_through='unreadable' WHERE owner_kind='self'", ()))
    mark = len(lab.log.read_bytes())
    failed = lab.turn("own-A", "渲染出错也要回复").done("收到")
    lines = lab.logged(mark).count("memory_resident_render_failed")
    lab.fixture(("UPDATE memory_resident_sets SET considered_through=0 WHERE owner_kind='self'", ()))
    ctx.equal("F16: a failing resident reader leaves only its segment empty: the turn is answered and logs it once",
              [HEADER in failed.system, failed.stray, failed.asked, lines, "收到" in str(failed.answered())],
              [False, [], True, 1, True])
    ctx.witness(RESIDENT + "test_f16_render_failure_keeps_the_turn",
                "F16: a failing resident reader leaves only its segment empty: the turn is answered and logs it once")
