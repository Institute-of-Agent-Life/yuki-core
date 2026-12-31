"""Exercise the original-author proof and item-level staging boundaries."""

import json
from tests.harness.compact import Owner, call, reply
from tests.harness.memory_recall import World, group
from tests.peers.chat.recorder import Recorder


def run(ctx):
    o = Owner(ctx, "distill", 22)
    with o.svc.running():
        words = "我一直偏好在早上喝茶"
        event = o.human(words)
        ex = o.op("ingress", "claim", event)["execution"]
        o.op("model", "root", ex, 20, 100000)
        o.op("person", "set-admin", o.actor, "true")
        entry, = o.rows("SELECT entry_id FROM events WHERE id=?", event)[0]
        episode = {
            "action": "add", "subject": {"kind": "self", "visibility": "private", "entry": entry},
            "fact_key": "morning", "body": "今天记下了一条长期习惯",
            "metadata": {"kind": "episode", "importance": 3},
            "evidence": [{"kind": "event", "id": event, "quote": words}],
        }
        created = o.op("memory", "edit", ex, o.actor, "source-episode", json.dumps(episode), "--admin")
        number, = o.rows("SELECT number FROM memory_distill_pending WHERE id=?", created["fact"])[0]
        candidate = {"kind": "preference", "subject": "person_1", "importance": 4,
                     "content": "本人习惯早上喝茶", "evidence": ["event_1"]}

        def review(n, proposal=None, apply=None, ok=True):
            args = ["operator", "memory", "distill", ex, o.actor, str(n)]
            if proposal is not None:
                args += ["--proposal", json.dumps(proposal)]
            if apply:
                args += ["--apply", apply]
            return o.svc.command(*args, accepted=ok)

        for changes in ({"subject": "person_2"}, {"evidence": ["event_99"]},
                        {"evidence": []}, {"kind": "episode"}, {"importance": 10},
                        {"this_group_only": True}, {"updates": number}, {"ignored": 1}):
            review(number, candidate | changes, ok=False)
        review(number, ok=False)
        plan = review(number, candidate)
        ctx.equal("review without apply keeps the ledger unchanged", o.rows("SELECT count(*) FROM memory_facts"), [(1,)])
        ctx.equal("episode yields a single proposed action", (plan["action"], plan["applied"]), ("add", False))
        review(number, candidate | {"content": "另一种意思"}, plan["review"], ok=False)
        accepted = review(number, candidate, plan["review"])
        new_id = accepted["result"]["fact"]
        fact = o.rows("SELECT number FROM memory_facts WHERE id=?", new_id)[0][0]
        ctx.equal("new fact retains the speaker and original message", o.rows(
            "SELECT author,event,quote FROM memory_evidence WHERE fact=?", new_id), [(o.actor, event, words)])
        ctx.equal("replay does not duplicate an applied proposal", review(number, candidate, plan["review"])["action"], "duplicate")
        ctx.equal("the completed revision leaves the pending view", o.rows("SELECT number FROM memory_distill_pending"), [])
        old_review = review(fact)
        revised = candidate | {"updates": fact, "content": "本人长期习惯早上喝茶"}
        change = review(number, revised)
        review(number, revised, change["review"])
        review(fact, apply=old_review["review"], ok=False)
        ctx.equal("a stale reviewer cannot retract a newer revision", o.rows(
            "SELECT status,revision FROM memory_facts WHERE id=?", new_id), [("active", 2)])
        current_review = review(fact)
        review(fact, apply=current_review["review"])
        ctx.equal("per-item quality review cannot touch the original episode", o.rows(
            "SELECT status FROM memory_facts WHERE id IN(?,?) ORDER BY number", created["fact"], new_id), [("active",), ("retracted",)])
        ctx.equal("input validation and retries never start model purchases", o.rows("SELECT count(*) FROM model_attempts"), [(0,)])
        unread(ctx, o, ex, episode, created["fact"])
    ctx.write("reviewed-quality-plan.json", {"stale": old_review, "applied": current_review})
    ctx.write("schema-retry-bounds.json", {"mode": "operator", "model_attempts": 0})
    basis = provenance(ctx)
    claimed_mention(ctx)
    return {"dry_run": plan, "created": accepted, "corrected": change, "basis": basis}


def unread(ctx, o, ex, episode, done):
    """Only a new SELF episode of one chat waits for a Dream, and only until one reads it (upstream 0182)."""
    def wrote(key, subject):
        return o.op("memory", "edit", ex, o.actor, key, json.dumps(episode | {"subject": subject, "fact_key": key}), "--admin")["fact"]

    def change(action, fact, **more):
        row = o.op("memory", "read", ex, o.actor, "--fact", fact)["items"][0]
        o.op("memory", "edit", ex, o.actor, "%s-%s" % (action, fact), json.dumps({
            "action": action, "fact": fact, "revision": row["revision"], "proof": row["proof"], **more}), "--admin")

    def pending():
        return o.rows("SELECT id,revision FROM memory_distill_pending ORDER BY number")
    wrote("persons-episode", {"kind": "person", "person": o.actor})
    wrote("public-episode", {"kind": "self", "visibility": "global"})
    waiting = wrote("own-episode", episode["subject"])
    ctx.equal("a person's episode and a public one are not queued, a new SELF episode of one chat is", pending(), [(waiting, 1)])
    change("correct", waiting, body="今天记下了一条早晨的习惯")
    ctx.equal("a corrected episode nobody has read still waits, with its new text", pending(), [(waiting, 2)])
    change("correct", done, body="今天记下了一条喝茶的习惯")
    ctx.equal("an episode already read does not come back with a correction", pending(), [(waiting, 2)])
    change("retract", waiting)
    ctx.equal("a retracted episode is not distilled", pending(), [])


def provenance(ctx):
    """What a saved memory rests on: a statement or a request, the message behind it, and the words quoted."""
    w = World(ctx, "distill-basis")
    o = w.o
    with o.svc.running():
        called = mentioned(o, "--accept")
        typed = w.say("me", "[提及Agent] 叫我宝宝", group(720))
        ex = o.op("ingress", "claim", called)["execution"]
        # With its own root this run stays the operator's: Main would take one without for a message to answer.
        o.op("model", "root", ex, 20, 100000)

        def quoted(key, event, quote, ok=True):
            return o.svc.command("operator", "memory", "edit", ex, o.actor, key, json.dumps({
                "action": "add", "subject": {"kind": "person", "person": o.actor}, "fact_key": key, "body": "希望被叫宝宝",
                "evidence": [{"kind": "event", "id": event, "quote": quote}]}), accepted=ok)
        for key, quote in (("as-read", "@Agent 叫我宝宝"), ("as-stored", "[提及Agent] 叫我宝宝"), ("words", "叫我宝宝")):
            quoted(key, called, quote)
        quoted("other-words", called, "@Agent 叫你宝宝", ok=False)
        quoted("typed-marker", typed, "@Agent 叫我宝宝", ok=False)
        ctx.equal("a quote may use Yuki's mention as the model read it or as stored, never a typed marker or other words",
                  o.rows("SELECT f.fact_key,e.quote FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact ORDER BY f.number"),
                  [("as-read", "@Agent 叫我宝宝"), ("as-stored", "[提及Agent] 叫我宝宝"), ("words", "叫我宝宝")])
        counts = "SELECT (SELECT count(*) FROM memory_facts),(SELECT count(*) FROM memory_versions),(SELECT count(*) FROM memory_operations)"
        before = o.rows(counts)
        for action, extra in (("correct", {"body": "改"}), ("retract", {}),
                              ("restore", {"evidence": [{"kind": "event", "id": called, "quote": "叫我宝宝"}]})):
            o.svc.command("operator", "memory", "edit", ex, o.actor, "missing-" + action, json.dumps({
                "action": action, "fact": "no-such-fact", "revision": 1, "proof": "0", **extra}), accepted=False)
        ctx.equal("correcting, withdrawing or restoring a missing fact writes nothing", o.rows(counts), before)

    with Recorder() as model:
        o.config(model, binding=False)

        def turn(text, *calls, read=None):
            """One turn that makes these calls at once; an edit follows a read of its fact in the same turn."""
            event = w.say("me", text, accept=True)
            _, q = o.wire(model)
            if read is not None:
                reply(q, calls=[call("read-%d" % event, "search_memory", {"fact_id": read})])
                _, q = o.wire(model)
            reply(q, calls=[call("%d-%d" % (event, i), name, args) for i, (name, args) in enumerate(calls)])
            wire, q = o.wire(model)
            results = {m["tool_call_id"]: json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id")}
            reply(q, "")
            o.finished(event)
            return [results["%d-%d" % (event, i)] for i in range(len(calls))]

        def basis(number):
            """The fact's text, whether it rests on a request, and each message behind it with its own basis."""
            return (o.rows("SELECT v.body,(SELECT a.authority FROM memory_attributions a WHERE a.fact=f.id) FROM memory_facts f"
                           " JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision WHERE f.number=?", number)[0],
                    o.rows("SELECT e.quote,e.attribution FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact"
                           " WHERE f.number=? ORDER BY e.id", number))
        me = {"target": {"person_id": o.actor}}
        kept = {}
        with o.svc.running():
            text = "我在杭州工作，周末去爬山。请记住我喝茶不加糖。"
            saved = turn(text, ("save_memory", {**me, "content": "在杭州工作"}),
                         ("save_memory", {**me, "content": "周末去爬山", "user_requested": False}),
                         ("save_memory", {**me, "content": "喝茶不加糖", "user_requested": True}))
            ctx.equal("one message gives observations and a request, each with its own basis",
                      [basis(r.get("fact_id")) for r in saved],
                      [(("在杭州工作", None), [(text, None)]), (("周末去爬山", None), [(text, None)]),
                       (("喝茶不加糖", "explicit"), [(text, "explicit")])])
            for update, asked in (("我已经搬回上海了。", False), ("请把我的住址改为上海。", True)):
                original = "我住杭州。" if asked else "请记住我住杭州。"
                first, last = (None, "explicit") if asked else ("explicit", None)
                (created,) = turn(original, ("save_memory", {**me, "content": "住杭州", "user_requested": not asked}))
                number = created["fact_id"]
                edit = {"action": "correct", "fact_id": number, "content": "住上海", **({"user_requested": True} if asked else {})}
                turn(update, ("edit_memory", edit), read=number)
                kept[update] = basis(number)
                ctx.equal("a correction keeps the old evidence and adds its own message: " + update,
                          kept[update], (("住上海", last), [(original, first), (update, last)]))
                turn("请忘了我的住址。", ("edit_memory", {"fact_id": number, "action": "invalidate"}), read=number)
                ctx.equal("a withdrawal follows the correction: " + update,
                          o.rows("SELECT status FROM memory_facts WHERE number=?", number), [("retracted",)])
            turn("我喝茶加糖吗？", ("search_memory", {"fact_id": saved[2]["fact_id"]}))
            shown = o.rows("SELECT execution,operation_id FROM model_tool_intents ORDER BY rowid DESC LIMIT 1")[0]
            unspoken(ctx, o, model, ex, shown, called)
    return kept


def mentioned(o, *flags):
    """A group message to Yuki. The gateway stores her mention as a marker with its range; the model reads "@Agent"."""
    o.seq += 1
    return o.op("ingress", "record", json.dumps({
        "source": "mention-1", "account": o.user["account"], "bot_stage": o.bot["assignment"], "reply_bot": "100",
        "kind": "message", "occurred": 100 * o.seq, "observed": 100 * o.seq, "space": group(720),
        "text": "[提及Agent] 叫我宝宝", "segments": [
            {"type": "mention", "account": o.bot["account"], "native": "100", "label": "Agent",
             "span": {"segment": 0, "start": 0, "end": 9}}, {"type": "text", "text": " 叫我宝宝"}]}, ensure_ascii=False),
        *flags)["event"]


def claimed_mention(ctx):
    """The extraction writer holds a claim's quote to the rule every other memory quote follows."""
    w = World(ctx, "distill-claims")
    o = w.o
    with Recorder() as model:
        with (o.svc.data / "yuki.toml").open("a") as cfg:
            cfg.write('\n[extraction]\nmode="json_schema"\ntrigger_count=2\nmax_wait_seconds=3600\nmax_characters=8000\n'
                      '[extraction.profile]\nendpoint="%s"\nmodel="extract-fixture"\nname="Yuki"\nmerge_ms=0\nroot_slots=1\n'
                      'max_input_units=300000\nmax_output=4096\n' % model.url)
        with o.svc.running():
            called, typed = mentioned(o), w.say("me", "[提及Agent] 叫我宝宝", group(720))
            _, q = o.wire(model)
            claims = [(called, "@Agent 叫我宝宝"), (called, "[提及Agent] 叫我宝宝"), (called, "叫我宝宝"),
                      (called, "@Agent 叫你宝宝"), (typed, "@Agent 叫我宝宝")]
            reply(q, json.dumps({"claims": [{"source_event_id": event, "claim": {
                "subject_ref": "speaker", "scope_type": "person_group", "memory_key": "nickname-%d" % i, "category": "relationship",
                "content": "在本群让 Yuki 叫宝宝", "evidence_quote": quote}} for i, (event, quote) in enumerate(claims)]}, ensure_ascii=False))
            o.until(lambda: o.rows("SELECT 1 FROM extraction_batches WHERE state='committed'"))
        ctx.equal("a claim may quote Yuki's mention as the model reads it or as stored, never a typed marker or other words",
                  o.rows("SELECT r.reason,(SELECT e.quote FROM memory_evidence e WHERE e.fact=r.fact) FROM extraction_results r ORDER BY r.ordinal"),
                  [*[("created", quote) for _, quote in claims[:3]], *[("not_in_original_event", None)] * 2])


def unspoken(ctx, o, model, ex, shown, called):
    """An episode that cites only what a tool showed Yuki holds no person's own words: nothing is left to distil."""
    o.op("person", "set-admin", o.actor, "true")
    entry, = o.rows("SELECT entry_id FROM events WHERE id=?", called)[0]

    def episode(key, body, evidence):
        fact = o.op("memory", "edit", ex, o.actor, key, json.dumps({
            "action": "add", "subject": {"kind": "self", "visibility": "group", "entry": entry}, "fact_key": key, "body": body,
            "metadata": {"kind": "episode", "importance": 3}, "evidence": [evidence]}, ensure_ascii=False), "--admin")["fact"]
        return o.rows("SELECT number FROM memory_facts WHERE id=?", fact)[0][0]

    def pending():
        return [n for n, in o.rows("SELECT number FROM memory_distill_pending ORDER BY number")]
    attempts = "SELECT count(*) FROM model_attempts"
    before = o.rows(attempts)
    episode("own-notes", "我整理了笔记。", {"kind": "tool", "execution": shown[0], "operation": shown[1], "quote": "喝茶不加糖"})
    run = o.op("memory", "dream", "begin")["run"]
    o.op("memory", "dream", "finish", run, json.dumps({"status": "completed"}))
    ctx.equal("an episode without a person's words is settled by a finished night, without a model request",
              (pending(), o.rows("SELECT status FROM memory_dream_runs WHERE id=?", run), o.rows(attempts), model.wires.empty()),
              ([], [("completed",)], before, True))
    spoken = episode("named", "对方让我叫宝宝。", {"kind": "event", "id": called, "quote": "叫我宝宝"})
    ctx.equal("an episode citing a person's own words waits to be distilled", pending(), [spoken])
    read = episode("named-as-read", "对方在群里点名让我叫宝宝。", {"kind": "event", "id": called, "quote": "@Agent 叫我宝宝"})
    ctx.equal("an episode quoting a mention as the model read it waits too", pending(), [spoken, read])

    def review(*apply):
        return o.svc.command("operator", "memory", "distill", ex, o.actor, str(read), "--proposal", json.dumps({
            "kind": "preference", "subject": "person_1", "importance": 3, "content": "希望别人叫自己宝宝",
            "evidence": ["event_1"]}), *apply)
    applied = review("--apply", review()["review"])
    ctx.equal("the same quote is accepted as that person's words, and the episode leaves the queue",
              (o.rows("SELECT author,event,quote FROM memory_evidence WHERE fact=?", applied["result"]["fact"]), pending()),
              ([(o.actor, called, "@Agent 叫我宝宝")], [spoken]))
    kept, = o.rows("SELECT id FROM memory_facts WHERE number=?", spoken)[0]
    row = o.op("memory", "read", ex, o.actor, "--fact", kept)["items"][0]
    o.op("memory", "edit", ex, o.actor, "named-as-fact", json.dumps({
        "action": "metadata", "fact": kept, "revision": row["revision"], "proof": row["proof"], "fields": {"kind": "fact"},
        "evidence": [{"kind": "event", "id": called, "quote": "叫我宝宝"}]}, ensure_ascii=False), "--admin")
    ctx.equal("an episode turned into a fact no longer waits to be distilled",
              (pending(), o.rows("SELECT count(*) FROM memory_distill_unread WHERE fact=?", kept)), ([], [(0,)]))
    ctx.witness("tests/integration/test_memory_distill_e2e.py::test_d11_episodes_without_a_persons_words_close_without_a_request",
                "an episode without a person's words is settled by a finished night, without a model request",
                "an episode citing a person's own words waits to be distilled")
