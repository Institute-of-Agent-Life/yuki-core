"""Upstream 4.2.1 scenes for person profiles and evidence chains, replayed on one owner.

Each function takes its persons and groups fresh, gives the candidate the inputs of the upstream test it names and
compares the values that test compares, then witnesses the node. Events come in through ingress (recorded without a
turn where upstream only seeds them), facts through the memory writer, profiles through Dream proposals or the
owner's control methods. Raw SQL stands only where upstream writes its own tables directly, or for a state no
writer here produces; each such place says so. The profile model's replies are scripted: nothing is paid.
"""

import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tests.harness import outcome
from tests.harness.compact import Owner
from tests.peers.chat.recorder import Recorder

LOOKUP = "tests/integration/test_memory_evidence_lookup_e2e.py::"
STORE = "tests/integration/test_memory_profiles_e2e.py::"
CLI = "tests/integration/test_memory_profiles_cli_e2e.py::"
TURNS = "tests/integration/test_memory_profiles_turns_e2e.py::"
TOPICS = "tests/integration/test_memory_recall_topics_e2e.py::"
IDENTITY = "tests/unit/test_memory_operation_identity.py::"
MUTATION = "tests/unit/test_memory_mutation.py::"
PUBLIC, PRIVATE, MEMBERS = "[对方·公共画像]", "[对方·私聊画像]", "[群成员画像]"
TOPIC_LINE = "- 可查话题："
UNKNOWN = "00000000-0000-4000-8000-000000000000"
RECEIPT = "回执里看到的一段虚构内容"


def run(ctx, scene):
    """Every scene on a second owner, `scene` being the case's own Scene class."""
    o = Owner(ctx, "nodes", 67)
    s = scene(ctx, o)
    with Recorder() as model:
        s.model = model
        o.config(model, "root_tool_calls=96\n")
        try:
            s.start()
            s.op("person", "set-admin", o.actor, "true")
            s.acct[o.actor] = o.user
            c = Cast(ctx, s)
            for part in (receipts_counted, no_evidence, read_authorization, versions, lock, available, void_replies,
                         owner_race, bad_topics, flexible_text, pinned_store, pinned_cli, dream_members, person_sets,
                         operation_replay, concurrent_operation, duplicate_request, mentioned_subject,
                         merged_cleanup, stable_prefix, topics_render, topic_drops, rollback_without_topics):
                part(ctx, c)
            s.stop()
        finally:
            s.end()
    ctx.write("profile-upstream-nodes.json", {"nodes": sorted(ctx.upstream), "turns": s.requests})


def signature(facts):
    return hashlib.sha256(",".join(map(str, sorted(facts))).encode()).hexdigest()


def row(section, text, *facts):
    """An entry as a version stores it."""
    return {"section": section, "text": text, "fact_ids": list(facts)}


def said(entries, topics=(), **more):
    """The profile model's raw reply; entries and topics cite f_N, the N-th offered fact."""
    return {"entries": [{"section": a, "text": b, "facts": c} for a, b, c in entries],
            "topics": [{"text": a, "facts": b} for a, b in topics], "reason": "更新", **more}


def head(turn):
    return turn["wire"]["messages"][0]["content"]


def blocks(turn):
    """Profile section title -> its lines, read from the system message."""
    found, title = {}, None
    for line in head(turn).split("\n"):
        if line.startswith("[") or not line.strip():
            title = line if line in (PUBLIC, PRIVATE, MEMBERS) else None
            if title:
                found[title] = []
        elif title:
            found[title].append(line)
    return found


def topic_lines(turn):
    return {title: [x for x in lines if x.startswith(TOPIC_LINE)] for title, lines in blocks(turn).items()}


class Cast:
    """Fresh persons and groups, seeded messages, and facts written by a person's own turn."""

    def __init__(self, ctx, s):
        self.ctx, self.s, self.o, self.people, self.groups, self.writers = ctx, s, s.o, 0, 0, {}

    def person(self, name):
        self.people += 1
        who = "00000000-0000-4000-8000-0000000001%02d" % self.people
        self.o.op("person", "create", who, "--name", name)
        self.s.acct[who] = self.o.op("account", "open", "qq", "compact", str(5000 + self.people), 1, "--person", who,
                                     "--start", 1)
        return who

    def group(self):
        self.groups += 1
        return json.dumps(["qq", "compact", str(4000 + self.groups)], separators=(",", ":"))

    def say(self, who, text, group=None, kind="message", account=None):
        """One observed message that starts no turn."""
        o = self.o
        o.seq += 1
        frame = {"source": "nodes-%d" % o.seq, "account": account or self.s.acct[who]["account"],
                 "bot_stage": o.bot["assignment"], "reply_bot": "100", "kind": kind, "occurred": 100 * o.seq,
                 "observed": 100 * o.seq, "segments": [{"type": "text", "text": text}]}
        if group:
            frame["space"] = json.loads(group)[2]
        event = o.op("ingress", "record", json.dumps(frame, ensure_ascii=False))["event"]
        return {"kind": "event", "id": event, "quote": text}

    def writer(self, who):
        """The person's own private turn, under which the memory writer runs for them."""
        if who not in self.writers:
            t = self.s.turn("开始聊天。", None, who)
            self.s.done(t)
            self.writers[who] = t
        return self.writers[who]

    def fact(self, about, body, *evidence, by=None):
        by = by or about
        return self.s.fact(self.writer(by), about, body, evidence=list(evidence), admin=by != about)

    def id(self, number):
        return self.o.rows("SELECT id FROM memory_facts WHERE number=?", number)[0][0]

    def confirm(self, number, evidence, by):
        """A later evidence row on an existing fact, through the memory writer."""
        t, fact = self.writer(by), self.id(number)
        read = self.o.op("memory", "read", t["execution"], by, "--fact", fact)["items"][0]
        owner = self.o.rows("SELECT person FROM memory_facts WHERE id=?", fact)[0][0]
        self.s.keys += 1
        self.o.op("memory", "edit", t["execution"], by, "confirm-%d" % self.s.keys, json.dumps(
            {"action": "metadata", "fact": fact, "revision": read["revision"], "proof": read["proof"], "fields": {},
             "body": None, "confidence": None, "evidence": [evidence]}, ensure_ascii=False),
            *([] if owner == by else ["--admin"]))

    def mark(self, number, authority):
        """The fact's authority, as the mutation service sets it."""
        self.s.sql(("INSERT INTO memory_attributions(fact,authority) VALUES(?,?)", (self.id(number), authority)))

    def show(self, who, audience="public"):
        return self.s.read("memory.profile.show", {"person_id": who, "audience": audience, "content": True})

    def stored(self, who, audience="public"):
        """Version, signature, attempted and lock of the stored profile row."""
        rows = self.o.rows("SELECT version,signature,attempted_at,locked FROM memory_profiles WHERE person=? AND audience=?",
                           who, audience)
        return rows[0] if rows else None

    def history(self, who, audience="public"):
        return [(v, source, json.loads(entries), json.loads(topics), reason, run)
                for v, source, entries, topics, reason, run in self.o.rows(
                    "SELECT version,source,entries,topics,reason,run FROM memory_profile_versions WHERE person=? AND"
                    " audience=? ORDER BY version", who, audience)]

    def tables(self, *people):
        """The profile tables of these persons, whole."""
        marks = ",".join("?" * len(people))
        return [self.o.rows("SELECT * FROM %s WHERE person IN(%s) ORDER BY person,audience,version" % (t, marks), *people)
                for t in ("memory_profiles", "memory_profile_versions")]

    def begin(self):
        return self.s.mem("dream", "begin")

    def propose(self, run, who, base, audience="public", **given):
        """One proposal against the facts available now: a profile, or the model's raw responses."""
        sig = self.show(who, audience)["available"]["signature"]
        return self.s.stage(run["run"], [{"person_id": who, "audience": audience, "base_version": base,
                                          "signature": sig, **given}])["profiles"][0]

    def drafted(self, run, who, base, entries, topics=(), reason="更新"):
        return self.propose(run, who, base, profile={"entries": entries, "topics": list(topics), "reason": reason})

    def dream(self):
        run = self.begin()
        return self.s.finish(run["run"])

    def members(self, group):
        return self.s.read("memory.profile.members", {"space": group})

    def apply(self, who, audience, version, entries, topics=(), reason="owner edit"):
        return self.s.write("memory.profile.apply", {"person_id": who, "audience": audience, "expected_version": version,
                                                     "entries": entries, "topics": list(topics), "reason": reason})

    def control(self, method, **body):
        return self.s.write("memory.profile." + method, body)

    def code(self, method, **body):
        """The refusal text of one owner write."""
        ok, text = self.s.attempt("control", "write", "memory.profile." + method,
                                  json.dumps(dict(body, request_id=self.s.request()), ensure_ascii=False))
        return "accepted" if ok else str(text)

    def turn(self, who, text, group=None):
        t = self.s.turn(text, group, who)
        self.s.done(t)
        return t

    def lookup(self, who, number, group=None):
        """One real turn whose scripted model calls search_memory(fact_id): the one memory it reads back, or the
        refusal."""
        t = self.s.turn("按编号回查 %d" % number, group, who)
        found = self.s.tool(t, "lookup-%d" % self.o.seq, "search_memory", {"fact_id": number})
        self.s.done(t)
        if "error" in found:
            return found
        (memory,) = found["memories"]
        return memory

    def receipt(self, who, target, group=None):
        """A tool result of a turn this person's message triggered, as evidence."""
        t = self.s.turn("帮我查一下。", group, who)
        (found,) = self.s.tool(t, "receipt-%d" % self.o.seq, "search_memory", {"fact_id": target})["memories"]
        self.s.done(t)
        operation = outcome.effect(self.o, t["execution"], "receipt-%d" % self.o.seq)
        return {"kind": "tool", "execution": t["execution"], "operation": operation, "quote": found["content"]}


# ------------------------------------------------------------------ search_memory(fact_id)

def receipts_counted(ctx, c):
    a, b, g = c.person("Ann"), c.person("Bea"), c.group()
    c.say(a, "大家好。", g)
    said_in_g = c.say(b, "我养了两只猫", g)
    other = c.fact(b, RECEIPT, said_in_g)
    private, group = c.receipt(b, other), c.receipt(b, other, g)
    r = c.fact(b, "家里有两只猫", said_in_g, private, group)
    shown = [c.lookup(a, r, g), c.lookup(b, r)]
    ctx.equal("nodes: tool receipts of a private and a group turn are counted, never shown, in the group and the"
              " subject's private chat",
              [[x.get("evidence"), x.get("evidence_hidden"), RECEIPT in json.dumps(x, ensure_ascii=False)] for x in shown],
              [[[{"event_id": said_in_g["id"], "excerpt": "我养了两只猫"}], 2, False]] * 2)
    ctx.witness(LOOKUP + "test_h25_tool_receipt_evidence_is_only_counted",
                "nodes: tool receipts of a private and a group turn are counted, never shown, in the group and the"
                " subject's private chat")


def no_evidence(ctx, c):
    a, b, g = c.person("Ann"), c.person("Bea"), c.group()
    c.say(a, "大家好。", g)
    n = c.fact(b, "生日在三月", c.say(b, "我生日在三月", g))
    c.mark(n, "explicit")
    # The memory writer here takes no fact without a source; an older or imported row has none.
    c.s.sql(("DELETE FROM memory_evidence WHERE fact=?", (c.id(n),)))
    shown = [c.lookup(a, n, g), c.lookup(b, n)]
    ctx.equal("nodes: an explicit fact without evidence rows reads with an empty list and no hidden count",
              [[x.get("content"), x.get("evidence"), "evidence_hidden" in x] for x in shown], [["生日在三月", [], False]] * 2)
    ctx.witness(LOOKUP + "test_h25_fact_without_evidence_rows",
                "nodes: an explicit fact without evidence rows reads with an empty list and no hidden count")


def read_authorization(ctx, c):
    a, b, stranger, g = c.person("Ann"), c.person("Bea"), c.person("Cai"), c.group()
    event = c.say(a, "我最近在读三体", g)
    c.say(b, "大家好。", g)
    c.say(stranger, "你好。", c.group())
    n = c.fact(a, "最近在读三体", event)
    refused, shown = c.lookup(stranger, n), c.lookup(b, n, g)
    ctx.equal("nodes: a fact of someone who shares no group stays unreadable by its number, as memory_not_found",
              [refused.get("error"), "三体" in json.dumps(refused, ensure_ascii=False)], ["memory_not_found", False])
    ctx.equal("nodes: the same fact in the shared group shows its event", [e["event_id"] for e in shown["evidence"]],
              [event["id"]])
    ctx.witness(LOOKUP + "test_h25_read_authorization_is_unchanged",
                "nodes: a fact of someone who shares no group stays unreadable by its number, as memory_not_found",
                "nodes: the same fact in the shared group shows its event")


# ------------------------------------------------------------------ profile versions, locks, eligibility

def versions(ctx, c):
    b, g = c.person("Bea"), c.group()
    g1 = c.say(b, "我周末常去爬山，也爱拍照", g)
    f1, f2 = c.fact(b, "周末常去爬山", g1), c.fact(b, "爱拍风景照", g1)
    # The owner's write checks what the private profile may cite, so its line rests on a private fact.
    own = c.fact(b, "在学琴", c.say(b, "我在学琴"))
    first = [row("兴趣", "周末常去爬山", f1)]
    second = [*first, row(None, "爱拍风景照", f2)]
    run = c.begin()
    v1 = c.drafted(run, b, 0, first, reason="首版")
    v2 = c.drafted(run, b, 1, second, reason="加入拍照")
    snapshot = c.tables(b)
    stale = c.drafted(run, b, 1, first, reason="旧")
    untouched = c.tables(b) == snapshot
    same = c.drafted(run, b, 2, second, reason="不变")
    kept = c.stored(b)
    turned = c.drafted(run, b, 2, second[::-1], reason="调序")
    back = c.control("rollback", person_id=b, audience="public", expected_version=3, version=1)
    locked = c.drafted(run, b, 4, second, reason="锁定期间")
    c.s.finish(run["run"])
    c.s.retract(c.writer(b), f1)
    c.dream()
    program = c.stored(b)
    private = c.apply(b, "private", 0, [row(None, "在学琴", own)], reason="私人")
    opened = c.control("unlock", person_id=b, audience="public")
    c.control("unlock", person_id=b, audience="private")
    run = c.begin()
    c.propose(run, b, 1, audience="private", profile=None)
    c.s.finish(run["run"])
    history = c.history(b)
    ctx.equal("nodes: each changed write appends a version, an unchanged one none, and an old base or a lock refuses",
              [[v1.get("version"), v1.get("written")], [v2.get("version"), v2.get("written")], stale.get("code"), untouched,
               [same.get("version"), same.get("written")], [turned.get("version"), turned.get("written")],
               [back["version"], back["locked"]], locked.get("code")],
              [[1, True], [2, True], "version_changed", True, [2, False], [3, True], [4, True], "locked"])
    ctx.equal("nodes: an unchanged write still stores the signature it considered", kept[:2], (2, signature([f1, f2])))
    ctx.equal("nodes: the program's removal is a version of its own on a locked profile, and unlocking writes none",
              [program[0], program[3], opened["version"], opened["locked"]], [5, 1, 5, False])
    ctx.equal("nodes: history holds every version in order with its source, content and run",
              [[h[:3] for h in history], history[0][5] is not None, history[3][5]],
              [[(1, "dream", first), (2, "dream", second), (3, "dream", second[::-1]), (4, "owner", first),
                (5, "program", [])], True, None])
    ctx.equal("nodes: the private profile keeps its own versions and attempt",
              [private["version"], c.stored(b, "private")[0], c.stored(b, "private")[2] is not None], [1, 1, True])
    ctx.equal("nodes: earlier versions are the same rows after every later write",
              [r for r in c.tables(b)[1] if "public" in r][:2], snapshot[1])
    ctx.witness(STORE + "test_h12_h23_h33_versions_append_compare_and_lock",
                "nodes: each changed write appends a version, an unchanged one none, and an old base or a lock refuses",
                "nodes: an unchanged write still stores the signature it considered",
                "nodes: the program's removal is a version of its own on a locked profile, and unlocking writes none",
                "nodes: history holds every version in order with its source, content and run",
                "nodes: the private profile keeps its own versions and attempt",
                "nodes: earlier versions are the same rows after every later write")


def lock(ctx, c):
    b, g = c.person("Bea"), c.group()
    g1 = c.say(b, "我爱下围棋，也爱喝茶", g)
    f1, f2 = c.fact(b, "爱下围棋", g1), c.fact(b, "爱喝茶", g1)
    first = [row(None, "爱下围棋", f1)]
    second = [*first, row(None, "爱喝茶", f2)]
    run = c.begin()
    c.drafted(run, b, 0, first, reason="首版")
    held = c.control("lock", person_id=b, audience="public")
    during = c.tables(b)
    refused = c.drafted(run, b, 1, second, reason="加入喝茶")
    after = c.tables(b)
    unknown = c.code("lock", person_id=UNKNOWN, audience="public")
    opened = c.control("unlock", person_id=b, audience="public")
    written = c.drafted(run, b, 1, second, reason="加入喝茶")
    c.s.finish(run["run"])
    ctx.equal("nodes: a lock keeps Dream's write out and changes nothing else until the owner unlocks",
              [[held["locked"], held["version"]], refused.get("code"), after == during, "unknown_person" in unknown,
               [opened["locked"], opened["version"]], [written.get("written"), written.get("version")],
               [h[0] for h in c.history(b)]],
              [[True, 1], "locked", True, True, [False, 1], [True, 2], [1, 2]])
    ctx.witness(CLI + "test_cli_h24_h35_lock_keeps_dream_out_until_unlock",
                "nodes: a lock keeps Dream's write out and changes nothing else until the owner unlocks")


def available(ctx, c):
    a, b, g, h = c.o.actor, c.person("Bea"), c.group(), c.group()  # a is the administrator, as upstream's A
    c.say(a, "大家好。", g)
    b1 = c.say(b, "我在偷偷学大提琴")
    g1 = c.say(b, "我周末常去爬山", g)
    h1 = c.say(b, "我是做前端开发的", h)
    a1 = c.say(a, "B 说过他想换个城市生活")

    def member(body):
        """A fact about b as a member of g, which no profile may cite."""
        c.s.keys += 1
        t = c.writer(a)
        fact = c.o.op("memory", "edit", t["execution"], a, "member-%d" % c.s.keys, json.dumps(
            {"action": "add", "subject": {"kind": "person_group", "person": b, "space": g, "visibility": None, "entry": None},
             "fact_key": "member-%d" % c.s.keys, "body": body, "evidence": [g1]}, ensure_ascii=False), "--admin")["fact"]
        return c.o.rows("SELECT number FROM memory_facts WHERE id=?", fact)[0][0]
    ids = {"person_group": member("在 G 群张罗活动")}
    in_group, in_private = c.receipt(b, ids["person_group"], g), c.receipt(b, ids["person_group"])
    for name, body, evidence in [
            ("group", "周末常去爬山", [g1]), ("other_group", "做前端开发", [h1]), ("mixed", "周末爬山，也在学琴", [g1, b1]),
            ("own_private", "在学大提琴", [b1]), ("no_evidence", "喜欢别人叫他小北", [b1]),
            ("explicit_group", "请叫他北哥", [g1]), ("explicit_private", "早上别发消息", [b1]),
            ("explicit_none", "生日不用提醒", [b1]), ("third_party", "据说养了一只猫", [g1]), ("contested", "不喝咖啡", [g1]),
            ("episode", "上周在群里讲了个笑话", [g1]), ("receipt_group", "常分享摄影作品", [g1, in_group]),
            ("receipt_only_group", "收藏胶片相机", [in_group]), ("own_receipt", "最近在练指法", [in_private])]:
        ids[name] = c.fact(b, body, *evidence)
    ids["foreign"] = c.fact(b, "想换个城市", g1, a1, by=a)
    ids["a_group"] = c.fact(a, "也爱爬山", g1)
    for name in ("explicit_group", "explicit_private", "explicit_none"):
        c.mark(ids[name], "explicit")
    c.mark(ids["third_party"], "third_party")
    # Upstream's own direct writes: rows without evidence, a contested flag, a kind.
    c.s.sql(*[("DELETE FROM memory_evidence WHERE fact=?", (c.id(ids[n]),)) for n in ("no_evidence", "explicit_none")],
            ("INSERT INTO memory_conflict_flags(fact,role) VALUES(?,'original')", (c.id(ids["contested"]),)),
            ("INSERT INTO extract_fact_details(fact,kind) VALUES(?,'episode') ON CONFLICT(fact) DO UPDATE SET kind='episode'",
             (c.id(ids["episode"]),)))

    def now():
        return [c.show(b, audience)["available"] for audience in ("public", "private")]

    def sets(public, private):
        return [{"facts": len(names), "signature": signature([ids[n] for n in names])} for names in (public, private)]
    public = ["group", "other_group", "mixed", "explicit_group", "receipt_group"]
    private = ["own_private", "no_evidence", "own_receipt"]
    ctx.equal("nodes: the public set needs a direct group event and no foreign private row, the private set only own"
              " private rows or none", now(), sets(public, private))
    c.confirm(ids["own_private"], g1, b)
    ctx.equal("nodes: a private fact later said in a group moves to the public set", now(),
              sets([*public, "own_private"], ["no_evidence", "own_receipt"]))
    c.confirm(ids["group"], a1, a)
    c.s.sql(("DELETE FROM memory_evidence WHERE fact=?", (c.id(ids["other_group"]),)))
    ctx.equal("nodes: a later foreign private row takes a fact out of both sets, and one that lost its rows turns private",
              now(), sets(["mixed", "explicit_group", "receipt_group", "own_private"],
                          ["no_evidence", "own_receipt", "other_group"]))
    ctx.witness(STORE + "test_h01_h02_h05_h06_h31_h32_h34_available_facts_follow_evidence",
                "nodes: the public set needs a direct group event and no foreign private row, the private set only own"
                " private rows or none",
                "nodes: a private fact later said in a group moves to the public set",
                "nodes: a later foreign private row takes a fact out of both sets, and one that lost its rows turns private")


# ------------------------------------------------------------------ the profile model's replies

def void_replies(ctx, c):
    b, g = c.person("Bea"), c.group()
    g1 = c.say(b, "我周末爬山，平时写代码，喜欢猫", g)
    p1, p2 = c.fact(b, "周末常去爬山", g1), c.fact(b, "平时写代码", g1)
    seen, attempts = [], []
    for facts, replies in ((["f_99"], 1), ([], 2), (["f_1", "f_1"], 1)):
        run = c.begin()
        bad = said([(None, "周末爬山", facts)])
        result = c.propose(run, b, 0, responses=[bad] * replies)
        c.s.finish(run["run"])
        version, sig, attempted, _ = c.stored(b)
        seen.append([result.get("code"), version, sig])
        attempts.append(attempted)
        time.sleep(1.1)  # attempts are stored to the second
    ctx.equal("nodes: an unknown alias, an empty citation and a repeated alias each void the whole profile",
              seen, [["unknown_alias", 0, None], ["schema_validation", 0, None], ["duplicate_alias", 0, None]])
    ctx.check("nodes: each void call moves only the attempt time", attempts == sorted(set(attempts)) and None not in attempts)

    def dream(base, entries):
        run = c.begin()
        result = c.propose(run, b, base, responses=[said(entries)])
        c.s.finish(run["run"])
        return result.get("written"), c.stored(b)[:2], c.show(b)["entries"]
    lines = [("兴趣", "周末常去爬山", ["f_1"]), ("做事方式", "平时写代码", ["f_2"])]
    stored = [row("兴趣", "周末常去爬山", p1), row("做事方式", "平时写代码", p2)]
    written = dream(0, lines)
    p3 = c.fact(b, "喜欢猫", g1)
    unchanged = dream(1, lines)
    p4 = c.fact(b, "爱喝美式", g1)
    turned = dream(1, lines[::-1])
    ctx.equal("nodes: an unchanged echo writes no version but settles the new facts, and a reorder writes one",
              [written, unchanged, turned],
              [(True, (1, signature([p1, p2])), stored), (False, (1, signature([p1, p2, p3])), stored),
               (True, (2, signature([p1, p2, p3, p4])), stored[::-1])])
    ctx.witness(TURNS + "test_h10_h11_h12_void_outputs_unchanged_and_reordered",
                "nodes: an unknown alias, an empty citation and a repeated alias each void the whole profile",
                "nodes: each void call moves only the attempt time",
                "nodes: an unchanged echo writes no version but settles the new facts, and a reorder writes one")


def owner_race(ctx, c):
    b, g = c.person("Bea"), c.group()
    g1 = c.say(b, "我周末常去爬山，也爱拍照", g)
    hike = c.fact(b, "周末常去爬山", g1)
    run = c.begin()
    c.propose(run, b, 0, responses=[said([(None, "周末常去爬山", ["f_1"])])])
    c.s.finish(run["run"])
    photo = c.fact(b, "爱拍风景照", g1)

    def offered(run):
        return [d for d in run["profiles"]["due"] if d["person_id"] == b and d["audience"] == "public"]
    run = c.begin()
    (read,) = offered(run)  # what the model call was given, before the owner writes
    owner = c.apply(b, "public", 1, [row(None, "周末爬山，也拍照", hike, photo)], reason="owner rollback to v1")
    late = c.s.stage(run["run"], [{"person_id": b, "audience": "public", "base_version": read["version"],
                                   "signature": read["signature"], "responses": [said([(None, "爱拍风景照", ["f_2"])])]}])
    c.s.finish(run["run"])
    after = c.show(b)
    c.fact(b, "爱喝乌龙茶", g1)
    run = c.begin()
    while_locked = offered(run)
    c.s.finish(run["run"])
    c.control("unlock", person_id=b, audience="public")
    run = c.begin()
    again = offered(run)
    c.propose(run, b, 2, responses=[said([(None, "周末爬山，也拍照", ["f_1", "f_2"])], reason="不变")])
    c.s.finish(run["run"])
    final = c.show(b)
    ctx.equal("nodes: an owner's write during the model call wins over the call's late result",
              [owner["version"], late["profiles"][0].get("code"), after["version"], after["locked"],
               [e["text"] for e in after["entries"]]], [2, "version_changed", 2, True, ["周末爬山，也拍照"]])
    ctx.equal("nodes: a locked profile is offered to no call until it is unlocked, then settles without a version",
              [while_locked, len(again), final["version"], final["locked"], final["signature"]],
              [[], 1, 2, False, final["available"]["signature"]])
    ctx.witness(TURNS + "test_h33_h35_owner_change_during_call_and_lock",
                "nodes: an owner's write during the model call wins over the call's late result",
                "nodes: a locked profile is offered to no call until it is unlocked, then settles without a version")


def topic_base(c, b, g):
    """B: two public facts on one group message, and one private-only fact."""
    g1 = c.say(b, "我周末常去爬山，最近在玩塞尔达", g)
    return {"hike": c.fact(b, "周末常去爬山", g1), "zelda": c.fact(b, "最近在玩塞尔达", g1),
            "exam": c.fact(b, "在准备考研", c.say(b, "我在准备考研"))}


HIKE = ("兴趣", "周末常去爬山", ["f_1"])
EXAM = ("身份", "在准备考研", ["f_1"])


def bad_topics(ctx, c):
    for case, topics in [("unknown_alias-topics0-unknown_alias", [("考研", ["f_99"])]),
                         ("reference_alias-topics1-reference_alias", [("考研", ["ref_1"])]),
                         ("duplicate_topic-topics2-duplicate_topic", [("塞尔达", ["f_2"]), ("塞尔达", ["f_1"])]),
                         ("empty_topic-topics3-empty_topic", [(" ", ["f_2"])])]:
        b, g = c.person("Bea"), c.group()
        facts = topic_base(c, b, g)
        run = c.begin()
        result = c.propose(run, b, 0, responses=[said([HIKE], topics)])
        c.propose(run, b, 0, audience="private", responses=[said([EXAM])])
        c.s.finish(run["run"])
        version, sig, attempted, _ = c.stored(b)
        name = "nodes: a bad topic keeps the verified entry pending: " + case.split("-")[0]
        ctx.equal(name, [result.get("code"), [h[:4] for h in c.history(b)], version, sig, attempted is not None],
                  [None, [(1, "dream", [row("兴趣", "周末常去爬山", facts["hike"])], [])], 1, None, True])
        ctx.witness(TOPICS + "test_t3_bad_topics_keep_verified_entries_pending[%s]" % case, name)


def flexible_text(ctx, c):
    for label, reason in [("None", {"reason": None}), ("", {"reason": ""}), ("\\u597d", {"reason": "好"})]:
        b, g = c.person("Bea"), c.group()
        event = c.say(b, "喜欢围棋和旅行", g)
        first = c.fact(b, "喜欢围棋", event)
        reply = said([("旅行路线", "长" * 60 + "\n路线", ["f_1"])],
                     [("旅行路线中的围棋社团%d" % i, ["f_1"]) for i in range(5)], **reason)
        if label == "None":
            del reply["reason"]
        run = c.begin()
        c.propose(run, b, 0, responses=[reply])
        c.s.finish(run["run"])
        before = c.show(b)
        shown = head(c.turn(b, "最近呢", g))
        second = c.fact(b, "喜欢旅行", event)
        run = c.begin()
        c.propose(run, b, 1, responses=[{"entries": [{"text": "喜欢旅行", "facts": ["f_2"]},
                                                     {"text": "不存在", "facts": ["f_777"]}]}])
        pending = c.show(b)
        c.propose(run, b, pending["version"], responses=[{"entries": []}])
        omitted = c.show(b)
        c.propose(run, b, pending["version"], responses=[{"entries": [], "topics": []}])
        c.s.finish(run["run"])
        final = c.show(b)
        kind = {"None": "no", "": "an empty"}.get(label, "a short")
        name = "nodes: with %s reason, " % kind
        long = row("旅行路线", "长" * 60 + " 路线", first)
        ctx.equal(name + "long text and five topics are stored and reach the group's prompt",
                  [before["signature"], before["entries"], len(before["topics"]),
                   "[旅行路线] " + "长" * 60 + " 路线" in shown, before["topics"][4]["text"] in shown],
                  [signature([first]), [long], 5, True, True])
        ctx.equal(name + "a bad source keeps its usable peer, the topics and the old signature",
                  [pending["signature"], pending["topics"], pending["entries"]],
                  [before["signature"], before["topics"], [long, row(None, "喜欢旅行", second)]])
        ctx.equal(name + "omitted topics clear nothing, and only an explicit empty pair clears the profile",
                  [omitted["entries"], final["entries"], final["topics"], final["signature"]],
                  [pending["entries"], [], [], signature([first, second])])
        ctx.witness(TURNS + "test_h10_flexible_text_pending_sources_and_omitted_topics[%s]" % label,
                    name + "long text and five topics are stored and reach the group's prompt",
                    name + "a bad source keeps its usable peer, the topics and the old signature",
                    name + "omitted topics clear nothing, and only an explicit empty pair clears the profile")


# ------------------------------------------------------------------ member lists

def speak(c, group, **counts):
    for who, count in counts.values():
        for i in range(count):
            c.say(who, "第 %d 句" % i, group)


def pinned_store(ctx, c):
    a, b, b2, d, e = (c.person(n) for n in ("Ann", "Bea", "Bix", "Cai", "Dov"))
    g, h = c.group(), c.group()
    c.o.op("person", "merge", b2, b)
    c.dream()  # the window starts here
    speak(c, g, b=(b, 3), a=(a, 2), d=(d, 1))
    speak(c, h, e=(e, 1))
    written = c.dream()["profiles"]["members"]["written"]
    lists = [c.members(x)["members"] for x in (g, h)]
    pinned = c.control("pin", space=g, persons=[d, b2])
    refused = {code: c.code("pin", space=g, persons=persons) for code, persons in [
        ("too_many_members", [a, b, d, e] * 2), ("duplicate_member", [b, b2]), ("unknown_person", [UNKNOWN]),
        ("no_members", [])]}
    speak(c, g, a=(a, 2))
    speak(c, h, b=(b, 2), e=(e, 1))
    second = c.dream()["profiles"]["members"]["written"]
    held = c.members(g)
    opened = c.control("unpin", space=g)
    speak(c, g, a=(a, 1))
    third = c.dream()["profiles"]["members"]["written"]
    ctx.equal("nodes: Dream writes the lists of the groups that spoke, ranked", [sorted(written), lists],
              [sorted([g, h]), [[b, a, d], [e]]])
    ctx.equal("nodes: a pin naming a merged account stores its root, in the owner's order",
              [pinned["members"], pinned["source"]], [[d, b], "owner"])
    ctx.equal("nodes: a pin of too many, of one root twice, of nobody known or of nobody is refused by its code",
              {code: code in text for code, text in refused.items()}, dict.fromkeys(refused, True))
    ctx.equal("nodes: a pinned list survives Dream, unpinning keeps it, and the next Dream replaces it",
              [second, held["members"], held["source"], opened["members"], opened["source"], third,
               c.members(g)["members"], c.members(h)["members"]],
              [[h], [d, b], "owner", [d, b], "dream", [g], [a], [b, e]])
    ctx.witness(STORE + "test_h13_h15_h16_h26_member_lists",
                "nodes: Dream writes the lists of the groups that spoke, ranked",
                "nodes: a pin naming a merged account stores its root, in the owner's order",
                "nodes: a pin of too many, of one root twice, of nobody known or of nobody is refused by its code",
                "nodes: a pinned list survives Dream, unpinning keeps it, and the next Dream replaces it")


def pinned_cli(ctx, c):
    a, b, b2, d, e = (c.person(n) for n in ("Ann", "Bea", "Bix", "Cai", "Dov"))
    g, h = c.group(), c.group()
    for who in (a, b, d):
        c.say(who, "大家好。", g)
    c.o.op("person", "merge", b2, b)
    empty = c.members(g)

    def rows():
        return c.o.rows("SELECT * FROM memory_space_members ORDER BY space,position")
    pinned = c.control("pin", space=g, persons=[d, b2])
    before = rows()
    refused = {code: c.code("pin", space=space, persons=persons) for code, space, persons in [
        ("duplicate_member", g, [b, b2]), ("unknown_person", g, [UNKNOWN]), ("too_many_members", g, [a, b, d, e, a, b]),
        ("unknown_space", "missing-space", [a])]}
    unchanged = rows() == before
    c.dream()
    speak(c, g, a=(a, 1))
    speak(c, h, e=(e, 2), d=(d, 1))
    dream = c.dream()["profiles"]["members"]["written"]
    held, others = c.members(g), c.members(h)
    opened = c.control("unpin", space=g)
    speak(c, g, a=(a, 1))
    run = c.begin()
    recomputed = c.s.finish(run["run"])["profiles"]["members"]["written"]
    final = c.members(g)
    ctx.equal("nodes: the member command shows no list, pins roots, and a refused pin changes no list",
              [empty["members"], empty["source"], pinned["members"], pinned["source"],
               {code: code in text for code, text in refused.items()}, unchanged],
              [[], None, [d, b], "owner", dict.fromkeys(refused, True), True])
    ctx.equal("nodes: Dream leaves the pinned list alone until the unpin command hands it back",
              [dream, held["members"], others["members"], opened["members"], opened["source"], recomputed,
               final["members"], final["run"]],
              [[h], [d, b], [e, d], [d, b], "dream", [g], [a], run["run"]])
    ctx.witness(CLI + "test_cli_h16_members_pin_and_unpin",
                "nodes: the member command shows no list, pins roots, and a refused pin changes no list",
                "nodes: Dream leaves the pinned list alone until the unpin command hands it back")


def dream_members(ctx, c):
    a, b, b2, d, e, f, k = (c.person(n) for n in ("Ann", "Bea", "Bix", "Cai", "Dov", "Eli", "Fay"))
    g, h = c.group(), c.group()
    c.dream()
    c.say(b, "大家好。", g)
    c.say(d, "大家好。", h)
    c.dream()
    opening = [c.members(x)["members"] for x in (g, h)]
    c.o.op("person", "merge", b2, b)
    c.o.op("person", "set-enabled", k, "false")
    speak(c, g, b=(b, 3), b2=(b2, 2), a=(a, 4), d=(d, 4), e=(e, 3), f=(f, 1), k=(k, 6))
    for i in range(7):  # Yuki's own messages in the group
        c.say(None, "Yuki 的第 %d 句回复" % i, g, kind="echo", account=c.o.bot["account"])
    c.dream()
    counted = [c.members(x)["members"] for x in (g, h)]
    c.control("pin", space=g, persons=[d])
    speak(c, g, b=(b, 9))
    c.dream()
    pinned = c.members(g)["members"]
    c.control("unpin", space=g)
    speak(c, g, d=(d, 2), a=(a, 1))
    c.dream()
    ctx.equal("nodes: messages count under the root, ties go by root ID, and neither Yuki nor a disabled person is listed",
              [opening, counted], [[[b], [d]], [[b, *sorted([a, d]), e, f], [d]]])
    ctx.equal("nodes: a pin holds, a quiet group keeps its list, and who stopped speaking leaves at the next Dream",
              [pinned, [c.members(x)["members"] for x in (g, h)]], [[d], [[d, a], [d]]])
    ctx.witness(TURNS + "test_h13_h15_h16_h21_h26_member_lists_from_dream",
                "nodes: messages count under the root, ties go by root ID, and neither Yuki nor a disabled person is listed",
                "nodes: a pin holds, a quiet group keeps its list, and who stopped speaking leaves at the next Dream")


def person_sets(ctx, c):
    b, g = c.person("Bea"), c.group()
    c.say(b, "大家好。", g)
    refused = ""
    with closing(sqlite3.connect(c.o.svc.data / "core.sqlite")) as db:
        try:
            db.execute("INSERT INTO memory_resident_sets(owner_kind,source,created_at,updated_at)"
                       " VALUES('person','dream','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')")
        except sqlite3.IntegrityError as error:
            refused = str(error)
        db.rollback()
    ok, text = c.s.attempt("memory", "resident", "show", "--space", g, "--person", b)
    ctx.equal("nodes: no person core set can be stored, and the resident command takes no --person",
              ["CHECK constraint failed" in refused, ok, "--person" in str(text),
               c.o.rows("SELECT count(*) FROM memory_resident_sets WHERE owner_kind NOT IN('space','self')")],
              [True, False, True, [(0,)]])
    ctx.witness(STORE + "test_h22_person_core_sets_are_gone_from_the_runtime",
                "nodes: no person core set can be stored, and the resident command takes no --person")


# ------------------------------------------------------------------ original memory operations

def tea(b, event, body="喜欢茶"):
    return json.dumps({"action": "add", "subject": {"kind": "person", "person": b, "space": None, "visibility": None,
                                                    "entry": None},
                       "fact_key": "preference:tea", "body": body, "metadata": {"category": "preference"},
                       "evidence": [event]}, ensure_ascii=False)


def edits(c, t):
    """How many memory operations this execution holds."""
    return c.o.rows("SELECT count(*) FROM memory_operations WHERE execution=?", t["execution"])[0][0]


def operation_replay(ctx, c):
    b = c.person("Bea")
    event, t = c.say(b, "喜欢茶"), c.writer(b)

    def mutate(key, body):
        return c.s.attempt("memory", "edit", t["execution"], b, key, body)
    first, second = mutate("original:create:first", tea(b, event)), mutate("original:create:second", tea(b, event))
    ctx.check("nodes: two operations with equal content are two facts",
              first[0] and second[0] and first[1]["fact"] != second[1]["fact"])
    fact = first[1]["fact"]
    read = c.o.op("memory", "read", t["execution"], b, "--fact", fact)["items"][0]
    gone = mutate("original:invalidate", json.dumps({"action": "retract", "fact": fact, "revision": read["revision"],
                                                     "proof": read["proof"]}))

    def status():
        return c.o.rows("SELECT status FROM memory_facts WHERE id=?", fact)[0][0]
    after = status()
    replay = mutate("original:create:first", tea(b, event))
    ctx.equal("nodes: replaying an operation returns its original receipt and revives nothing",
              [gone[0], after, replay, status()], [True, "retracted", first, "retracted"])
    conflict = mutate("original:create:first", tea(b, event, "喜欢咖啡"))
    ctx.equal("nodes: the same operation with another payload is refused, and three receipts remain",
              [conflict[0], "original operation arguments conflict" in str(conflict[1]), edits(c, t)], [False, True, 3])
    ctx.witness(IDENTITY + "test_operation_replay_is_distinct_from_equal_content_and_later_actions",
                "nodes: two operations with equal content are two facts",
                "nodes: replaying an operation returns its original receipt and revives nothing",
                "nodes: the same operation with another payload is refused, and three receipts remain")


def together(c, t, b, key, bodies):
    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        return list(pool.map(lambda body: c.s.attempt("memory", "edit", t["execution"], b, key, body), bodies))


def concurrent_operation(ctx, c):
    b = c.person("Bea")
    event, t = c.say(b, "喜欢茶"), c.writer(b)
    bodies = [tea(b, event), tea(b, event, "喜欢咖啡")]
    results = together(c, t, b, "original:concurrent:create", bodies)
    winner = next((i for i, r in enumerate(results) if r[0]), 0)
    loser = results[1 - winner]
    replay = c.s.attempt("memory", "edit", t["execution"], b, "original:concurrent:create", bodies[winner])
    kept = c.o.rows("SELECT v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision"
                    " WHERE f.person=?", b)
    ctx.equal("nodes: of two payloads racing for one operation one commits, the other is refused, and a replay returns"
              " the winner's receipt",
              [results[winner][0], loser[0], "original operation arguments conflict" in str(loser[1]), replay, kept,
               edits(c, t)],
              [True, False, True, results[winner], [(("喜欢茶", "喜欢咖啡")[winner],)], 1])
    ctx.witness(IDENTITY + "test_concurrent_original_operation_rejects_a_different_payload[False]",
                "nodes: of two payloads racing for one operation one commits, the other is refused, and a replay returns"
                " the winner's receipt")


def duplicate_request(ctx, c):
    b = c.person("Bea")
    event, t = c.say(b, "记住我喜欢爵士乐"), c.writer(b)
    first, second = together(c, t, b, "concurrent-same-request", [tea(b, event, "喜欢爵士乐")] * 2)
    ctx.equal("nodes: two concurrent copies of one request commit once and share its receipt",
              [first[0], first == second, c.o.rows("SELECT count(*) FROM memory_facts WHERE person=?", b), edits(c, t)],
              [True, True, [(1,)], 1])
    ctx.witness(MUTATION + "test_concurrent_duplicate_requests_commit_once",
                "nodes: two concurrent copies of one request commit once and share its receipt")


def mentioned_subject(ctx, c):
    speaker, member, g = c.person("Ann"), c.person("鬼頭桃菜"), c.group()
    c.say(member, "大家好。", g)
    for text in ("江环是@鬼頭桃菜，你记错了", "@鬼頭桃菜是江环，这次请按这个主体纠正"):
        o, s = c.o, c.s
        o.seq += 1
        frame = {"source": "nodes-%d" % o.seq, "account": s.acct[speaker]["account"], "bot_stage": o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "occurred": 100 * o.seq, "observed": 100 * o.seq,
                 "space": json.loads(g)[2],
                 "segments": [{"type": "text", "text": text},
                              {"type": "mention", "label": "@鬼頭桃菜", "account": s.acct[member]["account"]}]}
        event = o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), "--accept")["event"]
        wire, q = o.wire(s.model)
        s.requests += 1
        t = {"event": event, "wire": wire, "q": q}
        saved = s.tool(t, "mention-%d" % o.seq, "save_memory",
                       {"content": "江环是鬼頭桃菜", "target": {"person_id": member}, "group": outcome.space(o, event),
                        "quote": text})
        s.done(t)
        name = "nodes: the mentioned member is the subject, by a third party, when the text reads " + text
        ctx.equal(name, o.rows("SELECT f.kind,f.person,a.authority FROM memory_facts f JOIN memory_attributions a ON"
                               " a.fact=f.id WHERE f.number=?", saved.get("fact_id")),
                  [("person_group", member, "third_party")])
        ctx.witness(MUTATION + "test_mentioned_subject_is_not_rejected_by_chinese_word_order[%s]"
                    % text.encode("unicode_escape").decode(), name)


# ------------------------------------------------------------------ what a turn's prompt shows

def merged_cleanup(ctx, c):
    b, b2, g = c.person("Bea"), c.person("Bix"), c.group()
    job = c.fact(b, "是程序员", c.say(b, "我是程序员", g))
    go = c.fact(b2, "爱下围棋", c.say(b2, "我爱下围棋", g))
    c.apply(b, "public", 0, [row(None, "是程序员", job)], reason="合并前")
    c.apply(b2, "public", 0, [row(None, "爱下围棋", go)], reason="合并前")
    c.o.op("person", "merge", b2, b)
    c.dream()
    turn = c.turn(b, "合并后的 Dream 之后")
    ctx.equal("nodes: Dream's cleanup after a merge writes neither the root's profile nor the merged account's own",
              [[h[:3] for h in c.history(p)] for p in (b, b2)],
              [[(1, "owner", [row(None, "是程序员", job)])], [(1, "owner", [row(None, "爱下围棋", go)])]])
    ctx.equal("nodes: the root's private chat then shows only the root's own public profile", blocks(turn),
              {PUBLIC: ["- 是程序员（fact:%d）" % job]})
    ctx.witness(TURNS + "test_h19_cleanup_leaves_the_root_and_the_merged_row_alone",
                "nodes: Dream's cleanup after a merge writes neither the root's profile nor the merged account's own",
                "nodes: the root's private chat then shows only the root's own public profile")


def stable_prefix(ctx, c):
    a, b, e, g = c.person("Ann"), c.person("Bea"), c.person("Eli"), c.group()
    g1 = c.say(b, "我周末常去爬山", g)
    hike = c.fact(b, "周末常去爬山", g1)
    run = c.begin()
    c.propose(run, b, 0, responses=[said([("兴趣", "周末常去爬山", ["f_1"])])])
    c.s.finish(run["run"])
    first = c.turn(a, "第一轮", g)
    speak(c, g, e=(e, 6), b=(b, 1))
    c.fact(b, "养了两只猫", g1)
    second = c.turn(a, "第二轮", g)
    c.s.retract(c.writer(b), hike)
    third, fourth = c.turn(a, "第三轮", g), c.turn(a, "第四轮", g)
    listed = c.members(g)["members"]
    run = c.begin()
    c.propose(run, b, 1, responses=[said([("兴趣", "养了两只猫", ["f_1"])])])
    c.s.finish(run["run"])
    fifth = c.turn(a, "第五轮", g)
    ctx.equal("nodes: new speakers, a changed rank and a new fact leave the system prompt as it was until Dream",
              [head(first) == head(second), "周末常去爬山" in "".join(blocks(first).get(MEMBERS, [])), e in listed],
              [True, True, False])
    ctx.equal("nodes: a fact becoming unavailable changes the next prompt once",
              [head(third) == head(first), MEMBERS in blocks(third), head(third) == head(fourth)], [False, False, True])
    ctx.equal("nodes: the next Dream changes the prompt again",
              [head(fifth) == head(fourth), "养了两只猫" in "".join(blocks(fifth).get(MEMBERS, []))], [False, True])
    ctx.witness(TURNS + "test_h14_system_prefix_changes_once_a_day",
                "nodes: new speakers, a changed rank and a new fact leave the system prompt as it was until Dream",
                "nodes: a fact becoming unavailable changes the next prompt once",
                "nodes: the next Dream changes the prompt again")


def dream_topics(c, b, base, *topics, exam=None):
    run = c.begin()
    c.propose(run, b, base, responses=[said([HIKE], topics)])
    if exam is not None:
        c.propose(run, b, exam, audience="private", responses=[said([EXAM], [("考研", ["f_1"])])])
    return c.s.finish(run["run"])


def topics_render(ctx, c):
    a, b, other, g = c.person("Ann"), c.person("Bea"), c.person("Cai"), c.group()
    c.say(other, "大家好。", g)
    topic_base(c, b, g)
    dream_topics(c, b, 0, ("塞尔达", ["f_2"]), exam=0)
    private, group, stranger = c.turn(b, "最近怎么样"), c.turn(a, "群里谁玩游戏", g), c.turn(other, "在吗")
    c.fact(b, "养了两只猫", c.say(b, "我养了两只猫", g))
    private2, group2 = c.turn(b, "还在吗"), c.turn(a, "群里还有谁", g)
    dream_topics(c, b, 1, ("塞尔达", ["f_2"]), ("养猫", ["f_3"]))
    after = c.turn(a, "群里最近", g)
    ctx.equal("nodes: each profile's topics show under its own title and stay in its scope",
              [topic_lines(private), topic_lines(group), "考研" in "".join(blocks(group).get(MEMBERS, [])), blocks(stranger)],
              [{PUBLIC: [TOPIC_LINE + "塞尔达"], PRIVATE: [TOPIC_LINE + "考研"]}, {MEMBERS: [TOPIC_LINE + "塞尔达"]}, False, {}])
    ctx.check("nodes: topics stand in the system message and in no other message",
              all(TOPIC_LINE in head(t) and "可查话题" not in json.dumps(t["wire"]["messages"][1:], ensure_ascii=False)
                  for t in (private, group, after)))
    ctx.equal("nodes: only Dream changes the topics a prompt shows",
              [head(private) == head(private2), head(group) == head(group2), topic_lines(after)],
              [True, True, {MEMBERS: [TOPIC_LINE + "塞尔达、养猫"]}])
    rule = json.loads((ctx.root / "fixtures/memory/v4-grounding.json").read_text(encoding="utf-8"))["text"]
    ctx.equal("nodes: the grounding rule names the topics and stands in the system message",
              ["可查话题" in rule, head(private).count(rule)], [True, 1])
    ctx.witness(TOPICS + "test_t1_t2_topics_render_at_system_end_change_only_at_dream_and_stay_in_scope",
                "nodes: each profile's topics show under its own title and stay in its scope",
                "nodes: topics stand in the system message and in no other message",
                "nodes: only Dream changes the topics a prompt shows",
                "nodes: the grounding rule names the topics and stands in the system message")


def topic_drops(ctx, c):
    a, b, g = c.person("Ann"), c.person("Bea"), c.group()
    facts = topic_base(c, b, g)
    dream_topics(c, b, 0, ("塞尔达", ["f_2"]), exam=0)
    before = c.turn(a, "群里谁玩游戏", g)
    c.s.retract(c.writer(b), facts["zelda"])
    after = c.turn(a, "群里还玩吗", g)
    c.dream()
    public = c.history(b)
    ctx.equal("nodes: a topic whose fact became unavailable leaves the next prompt, and its entry stays",
              [topic_lines(before), blocks(after)[MEMBERS][1:]],
              [{MEMBERS: [TOPIC_LINE + "塞尔达"]}, ["- [兴趣] 周末常去爬山（fact:%d）" % facts["hike"]]])
    ctx.equal("nodes: Dream's cleanup then drops the topic in a program version with the same entries",
              [public[-1][1], public[-1][3], public[-1][2] == public[-2][2]], ["program", [], True])
    ctx.witness(TOPICS + "test_t4_unavailable_topic_drops_at_render_and_cleanup",
                "nodes: a topic whose fact became unavailable leaves the next prompt, and its entry stays",
                "nodes: Dream's cleanup then drops the topic in a program version with the same entries")


def rollback_without_topics(ctx, c):
    a, b, g = c.person("Ann"), c.person("Bea"), c.group()
    topic_base(c, b, g)
    run = c.begin()
    c.propose(run, b, 0, responses=[said([HIKE])])
    c.s.finish(run["run"])
    dream_topics(c, b, 1, ("塞尔达", ["f_2"]))
    before = c.turn(a, "群里谁玩游戏", g)
    back = c.control("rollback", person_id=b, audience="public", expected_version=2, version=1)
    pending = c.turn(a, "群里还玩吗", g)
    # Only those who spoke since the last Dream are listed as members.
    c.say(b, "我也在", g)
    c.dream()
    after = c.turn(a, "现在呢", g)
    last = c.history(b)[-1]
    ctx.equal("nodes: a rollback to a version without topics keeps none of the newer version's topics",
              [back["written"], last[1], last[3]], [True, "owner", []])
    ctx.equal("nodes: the prompt keeps the published topics until Dream publishes the rollback",
              [topic_lines(before), head(pending) == head(before), topic_lines(after)],
              [{MEMBERS: [TOPIC_LINE + "塞尔达"]}, True, {MEMBERS: []}])
    ctx.witness(TOPICS + "test_t8_rollback_to_a_version_without_topics_drops_the_current_topics",
                "nodes: a rollback to a version without topics keeps none of the newer version's topics",
                "nodes: the prompt keeps the published topics until Dream publishes the rollback")
