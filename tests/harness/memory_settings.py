"""Upstream's memory variables through the real binary: each scene gives a variable a value and sees what the
Host's own value could not show."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from tests.harness.compact import call, reply
from tests.harness.memory_recall import World, vectors
from tests.peers.chat.recorder import Recorder

CANARY = "private-canary"
ROWS = {"tea": {"body": "甲" + "茶" * 80, "importance": 3}, "book": {"body": "乙書" * 40, "importance": 3},
        "walk": {"body": "丙路" * 40, "importance": 3}}


def scenes(ctx):
    w = World(ctx, "memory-settings")
    with w.o.svc.running():
        execution = w.claim("me")
    w.facts(execution, {name: {"person": w.o.actor, "key": name, **row} for name, row in ROWS.items()})
    with Recorder("/v1/embeddings") as peer:
        clean = {name: value for name, value in os.environ.items() if not name.upper().startswith("MEMORY_")}
        env = {**clean, "MEMORY_EMBEDDING_BASE_URL": peer.url.removesuffix("/embeddings"),
               "MEMORY_EMBEDDING_API_KEY": CANARY, "MEMORY_EMBEDDING_PROVIDER": "openai_compatible",
               "MEMORY_EMBEDDING_MODEL": "from-env", "MEMORY_EMBEDDING_DIMENSIONS": "2",
               "MEMORY_EMBEDDING_MAX_TEXT_CHARACTERS": "60"}
        embedding(ctx, w, execution, peer, env)
        ranking(ctx, w, execution, peer, env)
    search(ctx, w, execution, {**env, "MEMORY_SEMANTIC_ENABLED": "false"})


def embedding(ctx, w, execution, peer, env):
    """yuki.toml says lexical-only throughout, so every request here is the environment's doing."""
    o = w.o

    def ask(text):
        return w.retrieve(execution, "me", text)

    def wire():
        raw, q = peer.receive()
        return json.loads(raw), q

    with ThreadPoolExecutor(max_workers=1) as pool:
        with o.svc.running(environment={**env, "MEMORY_EMBEDDING_WORKER_ENABLED": "false",
                                        "MEMORY_EMBEDDING_QUERY_CACHE_MAX_ENTRIES": "1"}):
            asked = []
            for text in ("甲", "乙", "甲"):
                pending = pool.submit(ask, text)
                body, q = wire()
                asked.append((body["model"], body["dimensions"], body["input"]))
                q.put(vectors([[1, 0]]))
                pending.result()
            ctx.equal("a worker switched off embeds no memory, and a cache of one entry forgets the query before",
                      (asked, o.op("memory", "vector-status")["covered"], peer.wires.empty()),
                      ([("from-env", 2, [text]) for text in ("甲", "乙", "甲")], 0, True))
            ctx.check("the environment's key is sent as a key", all(shape["bearer"] for shape in peer.header_shapes))
        with o.svc.running(environment={**env, "MEMORY_EMBEDDING_WORKER_CLAIM_LIMIT": "1",
                                        "MEMORY_EMBEDDING_HTTP_CONCURRENCY": "1",
                                        "MEMORY_EMBEDDING_REQUEST_TIMEOUT_SECONDS": "4",
                                        "MEMORY_EMBEDDING_RETRY_INITIAL_SECONDS": "1",
                                        "MEMORY_EMBEDDING_WORKER_INTERVAL_SECONDS": "4",
                                        "MEMORY_EMBEDDING_QUERY_CACHE_TTL_SECONDS": "1"}):
            first, q = wire()
            sent = time.monotonic()
            pending = pool.submit(ask, "丙")
            o.until(lambda: o.rows("SELECT 1 FROM embedding_requests WHERE purpose='query' AND state='prepared'"))
            time.sleep(0.3)
            ctx.check("one request at a time leaves the second waiting unsent", peer.wires.empty())
            q.put(({"error": {"message": "slow down"}}, 0, 429))
            query, q = wire()
            q.put(vectors([[1, 0]]))
            pending.result()
            documents = [first["input"]]
            for _ in ROWS:
                body, q = wire()
                if len(documents) == 1:
                    waited = time.monotonic() - sent
                documents.append(body["input"])
                q.put(vectors([[0, 1] if "Key: tea" in body["input"][0] else [1, 0]]))
            o.until(lambda: o.op("memory", "vector-status")["covered"] == len(ROWS))
            ctx.equal("a claim of one memory puts one bounded text in each request",
                      ([len(texts) for texts in documents], {len(texts[0]) for texts in documents}), ([1] * 4, {60}))
            # The Host's own values would ask again after 30 seconds, or look every 0.3.
            ctx.check("a refusal is asked again once the retry and the interval allow it",
                      documents[1] == first["input"] and 3.5 <= waited < 12)
            pending = pool.submit(ask, "丙")
            query, q = wire()
            ctx.equal("a cached query past its lifetime is asked again", query["input"], ["丙"])
            result = pending.result()
            q.put(vectors([[1, 0]]))
            time.sleep(0.5)
            ctx.check("a request past its timeout fails the search's vector and is not sent again",
                      result["provider_failure"] and peer.wires.empty())
    stored = (o.svc.data / "core.sqlite").read_bytes() + (o.svc.data / "yuki.toml").read_bytes()
    ctx.check("the environment's key is stored nowhere", CANARY.encode() not in stored)


def ranking(ctx, w, execution, peer, env):
    """tea alone has the word and is the farthest vector: with equal weights and k = 60 it leads."""
    with ThreadPoolExecutor(max_workers=1) as pool, w.o.svc.running(environment={
            **env, "MEMORY_HYBRID_LEXICAL_WEIGHT": "0", "MEMORY_HYBRID_SEMANTIC_WEIGHT": "2",
            "MEMORY_HYBRID_RRF_K": "1", "MEMORY_SEMANTIC_CANDIDATE_LIMIT": "1"}):
        pending = pool.submit(w.retrieve, execution, "me", "甲")
        _, q = peer.receive()
        q.put(vectors([[1, 0]]))
        full = pending.result()
        ctx.equal("the weights and k of the two lists decide the order and the scores",
                  [(row["key"], round(row["fusion_score"], 6)) for row in full["items"]],
                  [("book", 1.0), ("walk", 0.666667), ("tea", 0.5)])
        one = w.retrieve(execution, "me", "甲", "--limit", 1)
        ctx.equal("the vector search keeps no more than its candidate limit",
                  (full["candidate_truncated"], one["candidate_truncated"], len(one["items"])), (False, True, 1))


def search(ctx, w, execution, env):
    """Main's own search_memory, over words alone."""
    o = w.o
    with Recorder() as model:
        o.config(model)
        with o.svc.running(environment={**env, "MEMORY_CONTEXT_LIMIT_PER_ENTITY": "1",
                                        "MEMORY_LEXICAL_CANDIDATE_LIMIT": "1"}):
            event = w.say("me", "找找茶和書", accept=True)
            found = w.searches(model, event, {"words": {"query": "茶 書"}})["words"]
            ctx.equal("a search that names no limit returns the setting's, from as many candidates",
                      (len(found["memories"]), found["partial_failure"]), (1, "global_candidate_budget"))
        own = w.facts(execution, {"own": {"kind": "self", "visibility": "global", "body": "我喜歡丁香"}})["own"]
        calls = {"mine": {"query": "丁香", "target": {"self": True}}, "any": {"query": "丁香"}}
        with o.svc.running():
            seen = w.searches(model, w.say("me", "妳喜歡什麼", accept=True), calls)
            ctx.equal("Yuki's own memory is found with and without naming it",
                      [[row["fact_id"] for row in seen[key]["memories"]] for key in ("mine", "any")], [[own], [own]])
            o.op("memory", "resident", "set", "--self", "--facts", str(own))
            night = o.op("memory", "dream", "begin")["run"]
            o.op("memory", "dream", "finish", night, json.dumps({"status": "completed"}))
            event = w.say("me", "妳有什麼原則", accept=True)
            shown, q = o.wire(model)
            reply(q, "")
            o.finished(event)
        with o.svc.running(environment={**env, "SELF_MEMORY_ENABLED": "false"}):
            event = w.say("me", "妳喜歡什麼呢", accept=True)
            hidden, q = o.wire(model)
            principle = "我喜歡丁香（fact:%d）" % own
            ctx.equal("Yuki's principles are in the prompt while Yuki's own memory is on, and gone while it is off",
                      [principle in json.dumps(sent["messages"], ensure_ascii=False) for sent in (shown, hidden)], [True, False])
            reply(q, calls=[*(call(key, "search_memory", args) for key, args in calls.items()),
                            call("read", "search_memory", {"fact_id": own}),
                            call("save", "save_memory", {"content": "我喜歡戊", "target": {"self": True}})])
            wire, q = o.wire(model)
            seen = {m["tool_call_id"]: m["content"] for m in wire["messages"] if m.get("tool_call_id")}
            reply(q, "")
            o.finished(event)
            ctx.check("switched off, Yuki's own memory is refused by name, left out of other searches and not written",
                      "self_memory_unavailable" in seen["mine"] and json.loads(seen["any"])["memories"] == []
                      and "memory_not_found" in seen["read"] and "self_memory_disabled" in seen["save"]
                      and o.rows("SELECT count(*) FROM memory_facts WHERE kind='self'") == [(1,)])
