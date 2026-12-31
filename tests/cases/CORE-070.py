"""Exercise the Rust lexical reader and Dream partitioning without a provider, then upstream's own recall
tests: ranking, listing, long queries, native vectors and the document worker, against loopback peers."""

import json
import math
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing
from tests.harness.compact import Owner, call, reply
from tests.harness.memory_recall import Embeddings, World, group, names, space_id, vectors
from tests.peers.chat.recorder import Recorder


def run(ctx):
    pin = json.loads((ctx.root / "fixtures/retrieval/main-ranking.json").read_bytes())
    o = Owner(ctx, "rank-main", 22)
    stranger = str(uuid.uuid4())
    with o.svc.running():
        o.op("person", "create", stranger)
        ex = o.op("ingress", "claim", o.human("recall leaves"))["execution"]
        o.op("model", "root", ex, 20, 100000)

    def insert(db, i, subject, body, title=None):
        key = f"fixture-{i}"
        db.execute(
            "INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status,title) VALUES(?,'person',?,'subject',?,?,'active',?)",
            (key, subject, key, ex, title),
        )
        db.execute(
            "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,0.8,?)",
            (key, body, ex),
        )

    path = o.svc.data / "core.sqlite"
    with closing(sqlite3.connect(path)) as db:
        insert(db, 1, o.actor, "竹叶 青春")
        insert(db, 2, o.actor, "竹叶")
        insert(db, 3, o.actor, "叶")
        insert(db, 4, o.actor, "tailneedle 20260508 56000 778899001122")
        insert(db, 5, o.actor, "记录", "茶山之旅")
        db.execute("INSERT INTO person_names VALUES(?,?)", (o.actor, "阿星"))
        db.commit()

    def get(key, query):
        return o.op("memory", "retrieve", ex, o.actor, key, query, "--limit", "10")

    def ids(result):
        return sorted(r["fact_id"] for r in result["items"])

    with o.svc.running():
        before = get("leaves-before", "竹叶")
    with closing(sqlite3.connect(path)) as db:
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        for i in range(6, 106):
            insert(db, i, stranger, "竹叶 青春")
        db.commit()
        delta = db.execute("PRAGMA page_count").fetchone()[0] - pages
        size = db.execute("PRAGMA page_size").fetchone()[0]
    with o.svc.running():
        after = get("leaves-after", "竹叶")
        ctx.equal("private rows have zero influence on candidate scores", after, before)
        ctx.equal("phrase discards lone unigrams", ids(after), [1, 2])
        ctx.check("IDF uses only the two readable matching documents", all(
            math.isclose(r["lexical_score"], 1.36 * math.log(2), abs_tol=1e-12)
            for r in after["items"]
        ))
        ctx.equal("one character remains searchable", ids(get("unigram", "叶")), [1, 2, 3])
        long_query = " ".join(f"unknown{i}" for i in range(30)) + ' "tailneedle"'
        ctx.equal("last batch retains a long query match", ids(get("tail", long_query)), [4])
        ctx.equal("episode title participates in lookup", ids(get("title", "茶山之旅")), [5])
        ctx.equal("person aliases enter the readable candidate pool", ids(get("name", "阿星")), [1, 2, 3, 4, 5])
        numbers = get("numbers", "20260508 56000 778899001122")
        ctx.equal("date amount and order number survive lookup", ids(numbers), [4])
        graph = o.op("memory", "dream", "neighbors", ex, o.actor)
        adjacency = graph["neighbors"]
        ctx.equal("Dream groups only the authorized partition", sorted(adjacency), list("12345"))
        ctx.check("Dream shares a symmetric nonzero lexical edge", adjacency["1"]["2"] == adjacency["2"]["1"] > 0)
    ctx.write("domain-source-review.json", pin)
    ctx.write("candidate-acl-idf.json", {"before": before, "after": after})
    ctx.write("retrieval-resource-delta.json", {"extra_private_rows": 100, "database_growth_bytes": delta * size})
    orders = semantic(ctx)
    lexical(ctx)
    documents(ctx)
    retries(ctx)
    return {"source": pin["source_commit"], "phrase": after, "numbers": numbers, "graph": graph, "ranking": orders}


NODES = "tests/integration/test_search_memory_ranking_e2e.py::"
RETRIEVAL = "tests/unit/test_memory_retrieval.py::"
VEC1 = "tests/unit/test_memory_vec1.py::"
LONG_QUERY = "tests/integration/test_memory_long_query_e2e.py::test_long_query_and_alias"
CLAIMS = "tests/unit/test_embedding_claim_boundaries.py::"
QUERY_VECTOR = (1.0, 0.0, 0.0, 0.0)
NAME = "北川"
OLD_GROUP_NAME, GROUP_NAME = "旧茶社", "咖啡同好群"
TAILS = ["壶口瀑布", "tournier", "北川", "水壶"]


def cosine(value):
    return (value, math.sqrt(1 - value * value), 0.0, 0.0)


# Upstream's ranking scenes: (name, owner, content, cosine to the query, importance).
RANKING = {
    "S1": (["塞尔达"], [
        ("zelda", "B", "最近在玩塞尔达", 0.30, 3), ("game", "G", "周末一起打游戏机", 0.90, 3),
        ("console", "B", "想换一台新主机", 0.85, 3), ("handheld", "A", "通勤路上玩掌机", 0.80, 3),
        ("arcade", "G", "群里约去电玩城", 0.75, 3), ("rpg", "B", "喜欢角色扮演游戏", 0.70, 3)]),
    "S2": ([NAME + " 咖啡"], [
        ("coffee_b", "B", "每天早上喝咖啡", 0.30, 3), ("coffee_a", "A", "喜欢喝咖啡", 0.50, 3),
        ("tea", "A", "下午常喝奶茶", 0.90, 3), ("drink", "G", "群里聚会爱点饮料", 0.85, 3),
        ("juice", "A", "早餐配橙汁", 0.80, 3), ("water", "G", "大家都说要多喝水", 0.75, 3)]),
    "S3": ([NAME + " 的 猫"], [
        ("noise_cat", "G", "楼下的猫粮的价格涨了", 0.50, 5), ("noise_de", "G", "我的手机的壳是蓝的", 0.50, 5),
        ("cat_b", "B", "养了一只橘猫", 0.50, 3), ("coffee_b", "B", "每天早上喝咖啡", 0.20, 3)]),
    "S4": (["周末去哪", "爱吃火锅"], [
        ("hike", "B", "喜欢爬山徒步", 0.95, 3), ("overtime", "B", "周末要加班", 0.20, 3),
        ("sleep", "A", "周末睡懒觉", 0.20, 3), ("clean", "G", "周末大扫除", 0.20, 3),
        ("movie", "B", "爱看科幻电影", 0.60, 3), ("exact", "B", "爱吃火锅", 0.10, 2)]),
    "S7": (["B站"], [
        ("bilibili", "B", "常在B站看番", 0.30, 3), ("bus", "A", "每天坐公交到站", 0.90, 3),
        ("blog", "G", "群里有人做了个人网站", 0.85, 3), ("bike", "A", "骑车去地铁站", 0.80, 3),
        ("bakery", "G", "车站旁边新开了面包店", 0.75, 3)]),
    "S8": (["咖啡"], [("coffee_b", "B", "每天早上喝咖啡", 0.10, 3)]
           + [("member_%d" % i, "B@G", "群里第%d次聊到周末安排" % i, 0.5, 5) for i in range(55)]),
}


def semantic(ctx):
    """Upstream's ranking scenes and Vec1 tests on one hybrid owner. Each scene has its own people and group, so
    no scene reads another's facts; every query embeds to the same vector, and each fact holds its own cosine."""
    w = World(ctx, "recall-semantic")
    o = w.o
    with Recorder("/v1/embeddings") as peer, Recorder() as model, Embeddings(
        peer, lambda inputs: ({"error": {"message": "documents are fixed here"}}, 0, 400)
        if any(t.startswith("Kind: ") for t in inputs) else vectors([QUERY_VECTOR] * len(inputs))) as provider:
        scenes, executions = {}, {}
        with o.svc.running():
            for n, key in enumerate(RANKING):
                w.person("A" + key, "阿岚")
                w.person("B" + key, NAME)
                scenes[key] = group(800 + n)
                named = [w.say(who + key, "群里随便聊聊", scenes[key]) for who in "BA"]
            source = w.claim("me")
            # Vec1: `near` shares a group with `reader`, `far` with nobody.
            for label in ("reader", "near", "far", "own", "eight", "nobody", "dated"):
                w.person(label)
            shared, other = group(901), group(902)
            w.say("reader", "同群", shared)
            membership = w.say("near", "同群", shared)
            w.say("far", "别的群", other)
            for label in ("reader", "own", "eight", "nobody", "dated"):
                executions[label] = w.claim(label)
        w.hybrid(peer, 4)
        with o.svc.running():
            profile = o.op("memory", "vector-status")["profile"]
        w.write(*[("UPDATE events SET envelope=json_set(envelope,'$.group_name','咖啡同好群') WHERE id=?", (e,)) for e in named])
        ids = {}
        for key, (_, rows) in RANKING.items():
            owners = {"A": {"person": w.id("A" + key)}, "B": {"person": w.id("B" + key)},
                      "G": {"kind": "group", "space": scenes[key]},
                      "B@G": {"kind": "person_group", "person": w.id("B" + key), "space": scenes[key]}}
            ids[key] = w.facts(source, {name: {**owners[owner], "body": body, "importance": importance, "vector": cosine(c)}
                                        for name, owner, body, c, importance in rows}, profile)
        there, across = (1.0, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0)
        blank = {"category": "profile"}
        native = w.facts(source, {
            "near": {"person": w.id("near"), "body": "fact 0", "vector": there, **blank},
            "far": {"person": w.id("far"), "body": "fact 1", "vector": there, **blank},
            "reader": {"person": w.id("reader"), "body": "fact 2", "vector": across, **blank},
            "own": {"person": w.id("own"), "body": "fact 3", "vector": (0.8, 0.6, 0.0, 0.0), **blank},
            **{"eight%d" % i: {"person": w.id("eight"), "body": "fact 1%d" % i, "vector": there, **blank} for i in range(8)},
            **{key: {"person": w.id("dated"), "body": "camera " + key, "vector": there, "valid_from": at,
                     "importance": 5 if key == "old" else 3, **blank}
               for key, at in (("old", "2026-08-01T00:00:00Z"), ("inside", "2026-09-08T16:00:00Z"),
                               ("end", "2026-09-09T16:00:00Z"), ("unknown", None))}}, profile)
        o.config(model, binding=False)

        def top(execution, label, *flags):
            # The first native call builds the index a page at a time and says so until it is whole.
            for _ in range(200):
                found = w.retrieve(execution, label, "qqqq", "--backend", "vec1", "--candidates", 1, "--limit", 1, *flags)
                if found.get("status") != "index_building":
                    return found
            raise AssertionError("the native index never finished building")

        orders = {}
        with o.svc.running():
            for key, (queries, _) in RANKING.items():
                event = w.say("A" + key, "帮我想想 " + queries[0], accept=True)
                seen = w.searches(model, event, {"q%d" % i: {"query": q} for i, q in enumerate(queries)})
                orders[key] = [names(seen["q%d" % i], ids[key]) for i in range(len(queries))]
            ctx.write("ranking-orders.json", orders)
            ctx.equal("S1 a fact holding the exact topic word ranks above semantically closer ones", orders["S1"][0][0], "zelda")
            s2 = orders["S2"][0]
            ctx.check("S2 the named person's fact without the name is in the top four, above the closest other fact",
                      "coffee_b" in s2[:4] and "tea" in s2 and s2.index("coffee_b") < s2.index("tea"))
            ctx.equal("S3 single characters do not count beside a word", orders["S3"][0][0], "cat_b")
            ctx.check("S4 a strongly semantic fact stays in the top four beside three common-word matches",
                      "hike" in orders["S4"][0][:4])
            ctx.equal("S5 a fact whose content is the query comes first", orders["S4"][1][0], "exact")
            ctx.equal("S7 a mixed-script word stays one term", orders["S7"][0][0], "bilibili")
            ctx.check("S8 a group's name is not the subject name of facts about its members", "coffee_b" in orders["S8"][0][:4])

            alone = top(executions["own"], "own", "--explain")
            ctx.equal("the native top one is taken among the readable facts, not cut from the nearest of everyone's",
                      (names(alone, native), alone["authorized"], alone["covered"]), (["own"], 1, 1))
            ctx.check("the native scan itself is limited to the readable facts", any("PI" in line for line in alone["semantic_eqp"]))
            before = top(executions["reader"], "reader")
            ctx.equal("a member of a shared group is a native candidate", names(before, native), ["near"])
            o.op("privacy", "erase", "leave-group", w.id("near"), json.dumps([membership]))
            after = top(executions["reader"], "reader")
            ctx.equal("once the shared group is gone the next readable fact is the native candidate, with no reindex",
                      names(after, native), ["reader"])
            full = top(executions["eight"], "eight")
            ctx.equal("a bounded native candidate set is approximate, not a missing vector",
                      (full["approximate"], full["authorized"], full["covered"], full["partial_failure"], full["provider_failure"]),
                      (True, 8, 8, False, False))
            empty = top(executions["nobody"], "nobody")
            ctx.equal("a person with no memory has no candidates and nothing to cover",
                      (empty["items"], empty["authorized"], empty["covered"]), ([], 0, 0))
            dated = w.retrieve(executions["dated"], "dated", "qqqq", "--candidates", 1, "--limit", 1, *DAY)
            ctx.equal("the time window filters vectors before the candidate limit",
                      (names(dated, native), dated["authorized"], dated["covered"]), (["inside"], 1, 1))
        w.write(("DELETE FROM fact_vectors WHERE fact=(SELECT id FROM memory_facts WHERE number=?)", (native["eight0"],)))
        with o.svc.running():
            lacking = top(executions["eight"], "eight")
            ctx.equal("a missing vector is reported beside the approximation", (lacking["approximate"], lacking["authorized"],
                      lacking["covered"], lacking["partial_failure"]), (True, 8, 7, True))
        queries = [i for _, i in provider.requests if not i[0].startswith("Kind: ")]
        ctx.check("the ranking queries were embedded by the provider", all(
            [q.casefold()] in queries for wanted, _ in RANKING.values() for q in wanted))
    embedded = "the ranking queries were embedded by the provider"
    for node, *found in (
        ("test_s1_exact_topic_word_beats_semantically_closer_facts", "S1 a fact holding the exact topic word ranks above semantically closer ones"),
        ("test_s2_named_person_fact_without_the_name_reaches_the_top_four",
         "S2 the named person's fact without the name is in the top four, above the closest other fact"),
        ("test_s3_single_character_matches_do_not_count_beside_a_word", "S3 single characters do not count beside a word"),
        ("test_s4_s5_semantic_hit_stays_and_exact_match_first",
         "S4 a strongly semantic fact stays in the top four beside three common-word matches",
         "S5 a fact whose content is the query comes first"),
        ("test_s7_mixed_script_word_stays_one_term", "S7 a mixed-script word stays one term"),
        ("test_s8_group_name_is_not_the_subject_name_of_member_facts",
         "S8 a group's name is not the subject name of facts about its members"),
    ):
        ctx.witness(NODES + node, embedded, *found)
    ctx.witness(VEC1 + "test_current_authorization_filters_inside_native_top_k",
                "the native top one is taken among the readable facts, not cut from the nearest of everyone's",
                "the native scan itself is limited to the readable facts")
    ctx.witness(VEC1 + "test_native_candidates_follow_current_historical_membership_without_reindex",
                "a member of a shared group is a native candidate",
                "once the shared group is gone the next readable fact is the native candidate, with no reindex")
    ctx.witness(VEC1 + "test_candidate_approximation_is_distinct_from_missing_vectors",
                "a bounded native candidate set is approximate, not a missing vector",
                "a missing vector is reported beside the approximation")
    ctx.witness(VEC1 + "test_empty_profile_has_no_candidates_and_reports_missing_index_coverage",
                "a person with no memory has no candidates and nothing to cover")
    return orders


DAY = ("--start", "2026-09-09T00:00:00+08:00", "--end", "2026-09-10T00:00:00+08:00")


def listing(ctx, w, model, source, home, events):
    """search_memory without a query, in a group as one of its members and as Yuki herself."""
    o, me, other, stranger = w.o, w.o.actor, w.id("other"), w.id("stranger")
    mine = {"person": me, "category": "test"}
    here = {"category": "test", "space": home}
    rows = {
        "astronomy": {**mine, "body": "喜欢天文", "importance": 5, "valid_from": "2026-10-01T00:00:00Z"},
        "photographer": {**here, "kind": "person_group", "person": me, "body": "在本群负责摄影", "importance": 4, "confidence": 0.9},
        "cat": {**mine, "body": "养了一只猫", "importance": 3, "confidence": 0.9, "valid_from": "2026-11-01T00:00:00Z"},
        "japanese": {**mine, "body": "在学日语", "importance": 2, "confidence": 0.9},
        "old_tea": {**mine, "body": "旧：喜欢茶", "importance": 5},
        "withdrawn": {**mine, "body": "撤回：住在北京", "importance": 5},
        "movie_night": {**here, "kind": "group", "body": "每周五群内观影", "importance": 3},
        "self_global": {"kind": "self", "visibility": "global", "category": "test", "body": "我喜欢下雨天", "importance": 2},
        "self_group": {"kind": "self", "visibility": "group", "entry": w.entry(events["group"]), "category": "test",
                       "body": "我答应过本群周末分享歌单", "importance": 4},
        "self_private": {"kind": "self", "visibility": "private", "entry": w.entry(events["private"]), "category": "test",
                         "body": "私聊里答应替他保密", "importance": 5},
    }
    # Stored with the least important first, so an order by age or by number would differ from upstream's.
    facts = w.facts(source, dict(sorted(rows.items(), key=lambda r: r[1]["importance"])))
    fact = {name: o.rows("SELECT id FROM memory_facts WHERE number=?", n)[0][0] for name, n in facts.items()}
    w.write(("UPDATE memory_facts SET status='retracted' WHERE id IN(?,?)", (fact["old_tea"], fact["withdrawn"])),
            ("INSERT INTO memory_equivalences VALUES(?,?,1,1,?,'superseded')", (fact["old_tea"], fact["astronomy"], source)))
    with o.svc.running():
        space = space_id(o, events["group"])
        event = w.say("me", "看看你都记得什么", home, accept=True)
        person = {"target": {"person_id": me}}
        r = w.searches(model, event, {
            "person": person, "space": {"target": {"space_id": space}}, "self": {"target": {"self": True}},
            "empty_person": {"target": {"person_id": other}}, "stranger": {"target": {"person_id": stranger}},
            "all_default_limit": {}, "all": {"limit": 100}, "person_page": {**person, "limit": 2},
            "since_only": {"since": "2026-10-15T00:00:00+08:00", "limit": 100},
            "person_until": {**person, "until": "2026-10-15T00:00:00Z"},
            "blank_query": {"query": "   ", "target": {"space_id": space}}, "query": {"query": "天文"},
            "fact_id_conflict": {"fact_id": facts["astronomy"], "target": {"self": True}},
            "unknown_key": {**person, "subject": "x"}})
        ctx.write("listing.json", {"facts": facts, "replies": r})
        readable = ["astronomy", "photographer", "self_group", "cat", "movie_night", "japanese", "self_global"]

        def listed(key):
            return names(r[key], facts), r[key]["exhaustive"], r[key].get("truncated")
        ctx.equal("a listing is ordered by importance, then confidence", listed("person"),
                  (["astronomy", "photographer", "cat", "japanese"], True, None))
        ctx.equal("a listing without a target holds every readable fact", listed("all"), (readable, True, None))
        ctx.equal("a listing returns four memories by default and says there are more", listed("all_default_limit"), (readable[:4], False, True))
        ctx.equal("a listing keeps the limit it was given", listed("person_page"), (["astronomy", "photographer"], False, True))
        ctx.equal("a group target lists that group's memories, with a blank query too",
                  [names(r[k], facts) for k in ("space", "blank_query")], [["movie_night"]] * 2)
        ctx.equal("a group turn lists global and this group's own SELF memories only", names(r["self"], facts), ["self_group", "self_global"])
        ctx.equal("a person without memories lists nothing, and that is all", (r["empty_person"]["memories"], r["empty_person"]["exhaustive"]), ([], True))
        ctx.equal("a listing keeps its time window", [names(r[k], facts) for k in ("since_only", "person_until")], [["cat"], ["astronomy"]])
        ctx.equal("a query finds the fact in the shape a listing gives it", r["query"]["memories"], r["person"]["memories"][:1])
        confirmed = r["query"]["memories"][0].pop("last_confirmed_at")
        ctx.equal("a memory is shown with its scope, kind, weight, status, owner and time", r["query"]["memories"][0], {
            "fact_id": facts["astronomy"], "scope": "person", "kind": "fact", "content": "喜欢天文", "importance": 5,
            "confidence": 0.8, "status": "active", "person_id": me, "occurred_at": "2026-10-01T00:00:00+00:00"})
        ctx.check("a memory says when it was last confirmed, with its offset", confirmed.endswith("+00:00"))
        ctx.equal("a refused listing names its reason", [r[k].get("error") for k in ("stranger", "fact_id_conflict", "unknown_key")],
                  ["permission_denied", "invalid_arguments", "tool_input_validation_failed"])
        hidden = {facts[k] for k in ("old_tea", "withdrawn", "self_private")}
        ctx.check("no listing shows a superseded, withdrawn or other scene's memory", not any(
            row["fact_id"] in hidden for v in r.values() for row in v.get("memories", [])))

        o.op("main", "register", "self", "recall-self", w.entry(events["group"]))
        execution = o.op("main", "trigger", "recall-self", "list-1", json.dumps({"text": "回顾"}))["execution"]
        r = w.answers(model, {"space": {"target": {"space_id": space}}, "person_in_space": person,
                              "self": {"target": {"self": True}}, "all": {"limit": 100}, "page": {"limit": 1},
                              "group_number": {"fact_id": facts["movie_night"]}, "member_number": {"fact_id": facts["photographer"]}}, last="done")
        o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='completed'", execution))
        ctx.write("listing-self.json", r)
        ctx.equal("a SELF turn lists its group, a member inside that group, and its own memories",
                  [names(r[k], facts) for k in ("space", "person_in_space", "self")],
                  [["movie_night"], ["photographer"], ["self_group", "self_global"]])
        ctx.equal("a SELF turn without a target lists its group's and its own memories", listed("all"),
                  (["self_group", "movie_night", "self_global"], True, None))
        ctx.equal("a SELF turn's page says there is more", listed("page"), (["self_group"], False, True))
        ctx.equal("a SELF turn reads its group's memory by number, and a member's only by naming the member",
                  [r[k].get("error") for k in ("group_number", "member_number")], [None, "memory_not_found"])
    ctx.witness("tests/integration/test_search_memory_listing_e2e.py::test_self_execution_listing_keeps_current_group_scope",
                "a SELF turn lists its group, a member inside that group, and its own memories",
                "a SELF turn without a target lists its group's and its own memories",
                "a SELF turn's page says there is more")


def lexical(ctx):
    """Upstream's listing, long-query and lexical retrieval tests on one owner with no embedding route."""
    w = World(ctx, "recall-lexical")
    o = w.o
    home, away, mathclub, elsewhere = group(701), group(702), group(711), group(712)
    with Recorder() as model:
        execution = {}
        with o.svc.running():
            for label in ("other", "stranger", "fan", "twin", "dated", "student"):
                w.person(label)
            for i, tail in enumerate(TAILS):
                w.person("asks%d" % i)
                w.person("same%d" % i)
            events = {"group": w.say("me", "早上好", home), "private": w.say("me", "私聊"),
                      "away": w.say("other", "别的群", away), "other_private": w.say("other", "另一个私聊")}
            w.say("other", "早上好", home)
            renamed = [w.say("fan", "数学", mathclub) for _ in range(2)]
            namesake = w.say("twin", "数学", elsewhere)
            source = w.claim("me")
            for label in ("fan", "dated", "student", *("asks%d" % i for i in range(len(TAILS)))):
                execution[label] = w.claim(label)
        o.config(model, "root_tool_calls=64\n", binding=False)
        listing(ctx, w, model, source, home, events)

        w.retire()
        quiet = {"body": "Yuki 喜欢认真讨论记忆架构", "kind": "self", "category": "self_preference"}
        both = {"category": "profile"}
        facts = w.facts(source, {
            "global": {**quiet, "visibility": "global"},
            "private": {**quiet, "visibility": "private", "entry": w.entry(events["private"])},
            "other_private": {**quiet, "visibility": "private", "entry": w.entry(events["other_private"])},
            "group": {**quiet, "visibility": "group", "entry": w.entry(events["group"])},
            "other_group": {**quiet, "visibility": "group", "entry": w.entry(events["away"])},
            "zhang": {**both, "person": w.id("fan"), "body": "喜欢数学竞赛", "key": "hobby:math"},
            "twin": {**both, "person": w.id("twin"), "body": "喜欢数学竞赛", "key": "hobby:math"},
            "first_group": {**both, "kind": "group", "space": mathclub, "body": "群里讨论数学竞赛", "key": "topic:math"},
            "second_group": {**both, "kind": "group", "space": elsewhere, "body": "群里讨论数学竞赛", "key": "topic:math"},
            "member": {**both, "kind": "person_group", "person": w.id("fan"), "space": mathclub, "body": "在本群喜欢数学竞赛", "key": "member:math"},
            "member_elsewhere": {**both, "kind": "person_group", "person": w.id("fan"), "space": elsewhere,
                                 "body": "在另一个群喜欢数学竞赛", "key": "member:math"},
            "city": {**both, "person": w.id("fan"), "body": "住在杭州", "key": "city"},
            "twin_city": {**both, "person": w.id("twin"), "body": "住在杭州", "key": "city"},
            **{key: {**both, "person": w.id("dated"), "body": "camera " + key, "key": "camera-" + key, "valid_from": at,
                     "importance": 5 if key == "old" else 3}
               for key, at in (("old", "2026-08-01T00:00:00Z"), ("inside", "2026-09-08T16:00:00Z"),
                               ("end", "2026-09-09T16:00:00Z"), ("unknown", None))},
            **{who + str(i): {**both, "person": w.id(who + str(i)), "body": "武夷山" if tail == NAME else tail, "key": key}
               for i, tail in enumerate(TAILS) for who, key in (("asks", "travel"), ("same", "another"))}})
        w.write(("INSERT INTO person_names VALUES(?,?)", (w.id("asks%d" % TAILS.index(NAME)), NAME)),
                *[("UPDATE events SET envelope=json_set(envelope,'$.group_name',?) WHERE id=?", (name, event))
                  for name, event in ((OLD_GROUP_NAME, renamed[0]), (GROUP_NAME, renamed[1]), (GROUP_NAME, namesake))])
        with o.svc.running():
            retrieval(ctx, w, model, facts, execution, home)
            long_queries(ctx, w, model, facts, execution)
        w.write(("DROP TABLE memory_retrieval_fts", ()))
        with o.svc.running():
            refused = o.svc.command("operator", "memory", "retrieve", execution["fan"], w.id("fan"), "no-index", "任意查询",
                                    accepted=False)
            ctx.check("a search without its index is refused by a stable code, and does not scan instead",
                      "memory_index_unavailable" in refused and "住在杭州" not in refused)
    ctx.witness(RETRIEVAL + "test_missing_fts_surfaces_stable_error_instead_of_full_scan",
                "a search without its index is refused by a stable code, and does not scan instead")


def retrieval(ctx, w, model, facts, execution, home):
    o = w.o
    ask = {"self": {"query": "认真讨论记忆架构", "target": {"self": True}, "limit": 8}}
    for name, space, wanted in (("private", None, ["global", "private"]), ("group", home, ["global", "group"])):
        r = w.searches(model, w.say("me", "你喜欢什么", space, accept=True), ask)
        ctx.equal("a %s scene finds global and its own SELF memories only" % name, sorted(names(r["self"], facts)), wanted)
    ctx.witness(RETRIEVAL + "test_self_retrieval_hard_filters_global_and_current_visibility",
                *("a %s scene finds global and its own SELF memories only" % n for n in ("private", "group")))

    found = w.retrieve(execution["fan"], "fan", "数学竞赛")
    ctx.equal("a search finds the person's, their group's and their in-group facts, never another person's or group's",
              sorted(names(found, facts)), ["first_group", "member", "zhang"])
    ctx.witness(RETRIEVAL + "test_lexical_search_hard_filters_people_groups_and_person_groups",
                "a search finds the person's, their group's and their in-group facts, never another person's or group's")

    ctx.equal("a group's current name finds that group's facts, not its members' facts there nor a group of the same name"
              " the reader is not in",
              [names(w.retrieve(execution["fan"], "fan", name), facts) for name in (GROUP_NAME, OLD_GROUP_NAME)],
              [["first_group"], []])

    ctx.equal("a two-character query stays inside the subject", names(w.retrieve(execution["fan"], "fan", "杭州"), facts), ["city"])
    ctx.equal("query syntax in the text is only text, and stays inside the subject",
              names(w.retrieve(execution["fan"], "fan", '杭州" OR * (秘密) NEAR'), facts), ["city"])
    ctx.witness(RETRIEVAL + "test_short_query_and_unsafe_symbols_stay_inside_subject",
                "a two-character query stays inside the subject",
                "query syntax in the text is only text, and stays inside the subject")

    day = {"since": "2026-09-09T00:00:00+08:00", "until": "2026-09-10T00:00:00+08:00"}
    for query, why in (("camera", "word"), ("c", "single character")):
        inside = w.retrieve(execution["dated"], "dated", query, "--candidates", 1, "--limit", 1, *DAY)
        ctx.equal("the time window filters a %s query before the candidate limit" % why, names(inside, facts), ["inside"])
    bad = {"date_only": {"since": "2026-09-09"}, "not_a_time": {"since": "invalid"}, "number": {"until": 20260909},
           "reversed": {"since": "2026-09-10T00:00:00Z", "until": "2026-09-09T00:00:00Z"},
           "empty": {"since": "2026-09-10T00:00:00Z", "until": "2026-09-10T00:00:00Z"}}
    r = w.searches(model, w.say("dated", "相机", accept=True), {
        "page": {**day, "limit": 1}, "search": {**day, "query": "camera", "limit": 1}, "all": {"limit": 100}, "word": {"query": "inside"}, **bad})
    ctx.equal("the time window filters a listing before its limit", [names(r[k], facts) for k in ("page", "search")], [["inside"]] * 2)
    ctx.equal("without a query every readable fact is listed, with one only what matches it",
              [sorted(names(r[k], facts)) for k in ("all", "word")], [["end", "global", "inside", "old", "unknown"], ["inside"]])
    ctx.equal("a time without its offset, or an empty or reversed window, is refused",
              {k: r[k].get("ok") for k in bad}, dict.fromkeys(bad, False))
    ctx.witness(RETRIEVAL + "test_strict_time_filters_before_candidate_limits",
                "the time window filters a word query before the candidate limit",
                "the time window filters a single character query before the candidate limit",
                "the time window filters a listing before its limit",
                "the time window filters vectors before the candidate limit",
                "without a query every readable fact is listed, with one only what matches it",
                "a time without its offset, or an empty or reversed window, is refused")

    ex, who = execution["student"], w.id("student")
    event = o.rows("SELECT source FROM executions WHERE id=?", ex)[0][0]
    said = [{"kind": "event", "id": event, "quote": "记忆检索"}]
    fact = o.op("memory", "edit", ex, who, "plan", json.dumps({
        "action": "add", "subject": {"kind": "person", "person": who}, "fact_key": "education:plan", "body": "准备考研", "evidence": said}))["fact"]
    ctx.equal("a fact is found before it is corrected", [i["fact"] for i in w.retrieve(ex, "student", "准备考研")["items"]], [fact])
    row = o.op("memory", "read", ex, who, "--fact", fact)["items"][0]
    o.op("memory", "edit", ex, who, "work", json.dumps({
        "action": "correct", "fact": fact, "revision": row["revision"], "proof": row["proof"], "body": "决定直接工作"}))
    ctx.equal("a corrected fact is no longer found by its old text", w.retrieve(ex, "student", "准备考研")["items"], [])
    ctx.equal("a corrected fact is found by its new text",
              [i["text"] for i in w.retrieve(ex, "student", "直接工作")["items"]], ["决定直接工作"])
    ctx.witness(RETRIEVAL + "test_superseded_fact_is_physically_indexed_but_not_retrieved",
                "a fact is found before it is corrected", "a corrected fact is no longer found by its old text",
                "a corrected fact is found by its new text")
    grounded(ctx, w, model, ex)


def grounded(ctx, w, model, ex):
    """A memory read by its number: the row a search shows, with the evidence this chat may see."""
    o, who = w.o, w.id("student")
    content = ("observatory history " * 45).strip()
    event = w.say("student", content)
    fact = o.op("memory", "edit", ex, who, "observatory", json.dumps({
        "action": "add", "subject": {"kind": "person", "person": who}, "fact_key": "history:observatory", "body": content,
        "evidence": [{"kind": "event", "id": event, "quote": "observatory history"}]}))["fact"]
    ((number,),) = o.rows("SELECT number FROM memory_facts WHERE id=?", fact)
    calls = {"search": {"query": "observatory"}, "single": {"fact_id": number}, "mixed": {"fact_id": number, "query": "x"}}
    turn = w.say("student", "observatory", accept=True)
    first, q = o.wire(model)
    reply(q, calls=[call(key, "search_memory", args) for key, args in calls.items()])
    second, q = o.wire(model)
    r = {m["tool_call_id"]: json.loads(m["content"]) for m in second["messages"] if m.get("tool_call_id") in calls}
    reply(q, "")
    o.finished(turn)
    ctx.write("grounded-read.json", {"event": event, "replies": r})
    (memory,) = r["search"]["memories"]
    ctx.equal("a searched memory keeps its whole content and its number", (memory["content"], memory["fact_id"]), (content, number))
    ctx.check("a searched memory holds no alias, internal or null field, nor a rule about how to read it",
              not {"ok", "memory_ref", "evidence_state", "memory_grounding_policy", "proof", "revision"} & {*r["search"], *memory}
              and None not in memory.values())
    ctx.equal("a memory read by its number is the row a search shows, with the evidence this chat may see", r["single"],
              {"memories": [{**memory, "evidence": [{"event_id": event, "excerpt": "observatory history"}]}]})
    ctx.equal("a number given with a query is refused as invalid arguments", r["mixed"].get("error"), "invalid_arguments")
    rule = (ctx.root / "src/context/memory-program.txt").read_text(encoding="utf-8").strip()
    system = "\n".join(m["content"] for m in first["messages"] if m["role"] == "system")
    ctx.equal("the rule for reading memories stands once, in the system prompt", system.count(rule), 1)
    ctx.witness("tests/unit/test_memory_result_grounding.py::test_memory_read_result_keeps_complete_fact_and_evidence_without_policy",
                "a searched memory keeps its whole content and its number",
                "a searched memory holds no alias, internal or null field, nor a rule about how to read it",
                "a memory read by its number is the row a search shows, with the evidence this chat may see",
                "a number given with a query is refused as invalid arguments",
                "the rule for reading memories stands once, in the system prompt")

    w.withdraw(ex, "student", fact)
    r = w.searches(model, w.say("student", "还记得吗", accept=True), {"gone": {"fact_id": number}})
    ctx.equal("a withdrawn memory is not readable by its number", r["gone"].get("error"), "memory_not_found")


def long_queries(ctx, w, model, facts, execution):
    """A query of over a thousand terms whose last word is the only one any fact holds."""
    o = w.o
    prefix = " ".join("token%d" % i for i in range(1010)) + " " + "".join(chr(0x5100 + i) for i in range(80))
    for i, tail in enumerate(TAILS):
        label, query = "asks%d" % i, prefix + " " + tail
        ex, who = execution[label], w.id(label)
        found = w.retrieve(ex, label, query, "--limit", 4)
        ctx.equal("a long query ending in %s finds the reader's fact, and the search is whole" % tail,
                  (names(found, facts), found["truncated"], found["partial_failure"]), ([label], False, False))
        r = w.searches(model, w.say(label, "想起来了吗", accept=True),
                       {"all": {"query": query}, "person": {"query": query, "target": {"person_id": who}}})
        ctx.equal("a long query ending in %s finds the same fact with and without a target" % tail,
                  [(names(r[k], facts), r[k].get("truncated"), r[k].get("partial_failure")) for k in ("all", "person")],
                  [([label], None, "semantic_not_configured")] * 2)
        event = o.rows("SELECT source FROM executions WHERE id=?", ex)[0][0]
        o.op("memory", "edit", ex, who, "same", json.dumps({
            "action": "add", "subject": {"kind": "person", "person": who}, "fact_key": "same",
            "body": "武夷山" if tail == NAME else tail, "evidence": [{"kind": "event", "id": event, "quote": "记忆检索"}]}, ensure_ascii=False))
        limited = w.retrieve(ex, label, query, "--candidates", 1, "--limit", 1)
        ctx.equal("a long query ending in %s says when its candidates were cut" % tail,
                  (limited["candidate_truncated"], limited["truncated"]), (True, True))
        ctx.witness(LONG_QUERY + "[%s]" % tail.encode("unicode_escape").decode(),  # as pytest spells the parameter
                    "a long query ending in %s finds the reader's fact, and the search is whole" % tail,
                    "a long query ending in %s finds the same fact with and without a target" % tail,
                    "a long query ending in %s says when its candidates were cut" % tail)


def documents(ctx):
    """The document worker: ready batches drain at once, a refused document waits for new content, and an answer
    for replaced content is never stored."""
    w = World(ctx, "recall-documents")
    o = w.o
    gate, refuse, held = threading.Event(), threading.Event(), threading.Event()
    gate.set()

    def answer(inputs):
        if refuse.is_set():
            return {"error": {"message": "permanent"}}, 0, 400
        held.set()
        gate.wait(20)
        return vectors([(1.0, 0.0)] * len(inputs))
    with Recorder("/v1/embeddings") as peer, Embeddings(peer, answer) as provider:
        with o.svc.running():
            source = w.claim("me")
        w.facts(source, {"batch%d" % i: {"person": o.actor, "body": "document %d" % i, "category": "profile"} for i in range(21)})

        def covered(n):
            return lambda: o.op("memory", "vector-status")["covered"] == n
        w.hybrid(peer, 2, batch=20)
        with o.svc.running():
            o.until(covered(21))
        ctx.equal("twenty-one documents go out as one full batch and the rest, each once",
                  [len(i) for _, i in provider.requests], [20, 1])
        provider.requests.clear()
        w.hybrid(peer, 2, batch=1, model="one-by-one")
        with o.svc.running():
            o.until(covered(21))
        times = [t for t, _ in provider.requests]
        ctx.write("drain.json", {"requests": len(times), "seconds": times[-1] - times[0]})
        # Waiting for the 300 ms poll between batches would take six seconds.
        ctx.check("ready batches drain without waiting for the next poll", len(times) == 21 and times[-1] - times[0] < 5)
        ctx.witness("tests/unit/test_embedding_partial_results.py::test_protocol_sized_claim_drains_ready_batches_without_waiting_for_poll",
                    "twenty-one documents go out as one full batch and the rest, each once",
                    "ready batches drain without waiting for the next poll")

        w.retire()
        provider.requests.clear()
        with o.svc.running():
            def edit(key, body):
                return o.op("memory", "edit", source, o.actor, key, json.dumps(body))["fact"]

            def correct(key, fact, text):
                row = o.op("memory", "read", source, o.actor, "--fact", fact)["items"][0]
                edit(key, {"action": "correct", "fact": fact, "revision": row["revision"], "proof": row["proof"], "body": text})

            def add(key, text):
                event = o.rows("SELECT source FROM executions WHERE id=?", source)[0][0]
                return edit(key, {"action": "add", "subject": {"kind": "person", "person": o.actor}, "fact_key": key, "body": text,
                                  "evidence": [{"kind": "event", "id": event, "quote": "记忆检索"}]})

            def sent():
                return [i[0].rpartition("Fact: ")[2] for _, i in provider.requests]

            def items(fact):
                return o.rows("SELECT i.revision,i.state,(SELECT count(*) FROM model_attempts t WHERE t.logical=i.logical)"
                              " FROM embedding_items i WHERE i.fact=? ORDER BY i.rowid", fact)
            stored = "SELECT revision FROM fact_vectors WHERE fact=?"
            held.clear()
            gate.clear()
            moving = add("moving", "old value")
            ctx.check("the first document is in flight", held.wait(12))
            correct("moving-2", moving, "new value")
            held.clear()
            gate.set()
            o.until(lambda: o.rows(stored, moving))
            ctx.equal("an answer for content replaced in flight is not stored, and the new content is embedded",
                      (sent(), items(moving), o.rows(stored, moving)),
                      (["old value", "new value"], [(1, "stale", 1), (2, "stored", 1)], [(2,)]))
            provider.requests.clear()
            refuse.set()
            failing = add("failing", "refused value")
            o.until(lambda: items(failing) == [(1, "missing", 1)])
            time.sleep(1.5)  # five polls
            ctx.equal("a permanently refused document is not sent again", (sent(), o.rows(stored, failing)), (["refused value"], []))
            refuse.clear()
            correct("failing-2", failing, "accepted value")
            o.until(lambda: o.rows(stored, failing))
            ctx.equal("new content is embedded afresh with one attempt",
                      (sent(), items(failing), o.rows(stored, failing)),
                      (["refused value", "accepted value"], [(1, "stale", 1), (2, "stored", 1)], [(2,)]))
    ctx.witness(CLAIMS + "test_input_mutation_after_prepare_requeues_original_claim_without_old_vector",
                "the first document is in flight",
                "an answer for content replaced in flight is not stored, and the new content is embedded")
    ctx.witness(CLAIMS + "test_ordinary_reconcile_preserves_failed_claim_and_content_change_requeues",
                "a permanently refused document is not sent again", "new content is embedded afresh with one attempt",
                "an answer for content replaced in flight is not stored, and the new content is embedded")


def retries(ctx):
    """A document refused with 429 or 5xx is asked again by the worker once upstream's thirty seconds have
    passed, alone; one the provider worked on, or refused for good, is not. The case moves the refusal's time
    back instead of waiting."""
    w = World(ctx, "recall-retries")
    o = w.o
    count, partial = 21, "tests/unit/test_embedding_partial_results.py::"

    def good(inputs):
        return vectors([(1.0, 0.0)] * len(inputs))
    with Recorder("/v1/embeddings") as peer, Embeddings(peer, good) as provider:
        with o.svc.running():
            source = w.claim("me")
        w.facts(source, {"retry%d" % i: {"person": o.actor, "body": "document %d" % i, "category": "profile"} for i in range(count)})

        def begin(model, batch, answer):
            """The case's own model, so every document is due; the profile once `answer` settled them all."""
            provider.requests.clear()
            provider.answer = answer
            w.hybrid(peer, 2, batch=batch, model=model)

        def settled(profile):
            return lambda: o.rows("SELECT count(*) FROM embedding_items i JOIN embedding_requests r ON r.logical=i.logical"
                                  " WHERE r.profile=? AND i.state IN('stored','missing')", profile) == [(count,)]

        def held(fn, seconds=10):
            deadline = time.monotonic() + seconds
            while not fn() and time.monotonic() < deadline:
                time.sleep(0.05)
            return fn()

        def sent():
            return Counter(text for _, inputs in provider.requests for text in inputs)
        overdue = ("UPDATE model_attempts SET received_at=datetime('now','-31 seconds') WHERE state='rejected'", ())
        for batch, parameter in ((1, 1), (20, 100)):
            failed = []

            def once(inputs):
                if len(inputs) == 1 and not failed:
                    failed.append(inputs[0])
                    return b"", 0, 503
                return good(inputs)
            begin("retry-%d" % batch, batch, once)
            with o.svc.running():
                profile = o.op("memory", "vector-status")["profile"]
                o.until(settled(profile))
                time.sleep(1.5)  # five polls
                early = sent()
                states = o.rows(
                    "SELECT i.state,count(*),sum((SELECT count(*) FROM model_attempts a WHERE a.logical=i.logical)),"
                    "sum(EXISTS(SELECT 1 FROM fact_vectors v WHERE v.fact=i.fact AND v.profile=r.profile AND v.content_hash=i.content_hash))"
                    " FROM embedding_items i JOIN embedding_requests r ON r.logical=i.logical WHERE r.profile=? GROUP BY i.state ORDER BY i.state", profile)
            kept = "in batches of %d, a refused document leaves the other vectors stored, each after one attempt" % batch
            ctx.equal(kept, states, [("missing", 1, 1, 0), ("stored", count - 1, count - 1, count - 1)])
            waits = "in batches of %d, a refused document is not sent again before its delay has passed" % batch
            ctx.equal(waits, (len(failed), len(early), set(early.values())), (1, count, {1}))
            w.write(overdue)
            with o.svc.running():
                stored = held(lambda: o.rows("SELECT count(*) FROM fact_vectors WHERE profile=?", profile) == [(count,)])
                time.sleep(1)
                paid = sent()
            again = "in batches of %d, the worker sends only the refused document again, and every vector is stored" % batch
            ctx.equal(again, (stored, paid.pop(failed[0]), len(paid), set(paid.values())), (True, 2, count - 1, {1}))
            ctx.witness(partial + "test_retry_only_reissues_failed_documents[%d]" % parameter, waits, again)
            if batch == 20:
                ctx.witness(partial + "test_successful_http_batch_survives_other_batch_failure", kept)

        error = {"error": {"type": "server_error"}}
        answers = [("limited", (error, 0, 429)), ("worked", ({**error, "usage": {"prompt_tokens": 5}}, 0, 503)),
                   ("gateway", (error, 0, 504)), ("invalid", (error, 0, 400))]
        refused = {}

        def refuse(inputs):
            if len(refused) < len(answers):
                label, answer = answers[len(refused)]
                refused[label] = inputs[0]
                return answer
            return good(inputs)
        begin("retry-kinds", 1, refuse)
        with o.svc.running():
            profile = o.op("memory", "vector-status")["profile"]
            o.until(settled(profile))
        w.write(overdue)
        provider.requests.clear()
        with o.svc.running():
            stored = held(lambda: o.rows("SELECT count(*) FROM fact_vectors WHERE profile=?", profile) == [(count - 3,)])
            time.sleep(1.5)
        ctx.equal("a rate limit is asked again; a refusal that reported usage, a gateway timeout and an invalid request are not",
                  (stored, sent()), (True, Counter([refused["limited"]])))
