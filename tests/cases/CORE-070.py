"""Exercise the Rust lexical reader and Dream partitioning without a provider."""

import json
import math
import sqlite3
import uuid
from contextlib import closing
from tests.harness.compact import Owner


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
    return {"source": pin["source_commit"], "phrase": after, "numbers": numbers, "graph": graph}
