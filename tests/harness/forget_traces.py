"""What was made from other people's messages before a forget, and what arrives after it: neither keeps the number.

The rows an extraction, a Dream, the operator and an interrupted vector worker leave are fixture rows written while
the service is stopped. The messages, facts, vectors and the forget itself go through the service.
"""

import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing

from tests.harness.memory_recall import Embeddings, World, vectors
from tests.harness.compact import reply
from tests.peers.chat.recorder import Recorder

BOB = "00000000-0000-4000-8000-000000007611"
ERIN = "00000000-0000-4000-8000-000000007612"
GROUP = "3077"
MARKER = "[已删除用户]"
MOVED = 100000
NUMBER = re.compile(r"(?<![A-Za-z0-9_-])1001(?![A-Za-z0-9_-])")


def receipt(actor, at, result):
    """A control receipt as the operator's writer keeps it."""
    return {"method": "contacts.note", "digest": "0" * 64, "source_person": actor, "target_people": [actor],
            "result": result, "created_at": at, "updated_at": at, "expected_revision": 1001, "result_revision": 1002}


def exercise(ctx):
    w = World(ctx, "forget-traces")
    o = w.o
    frames = {}

    def record(key, at, segments, text, *, observed=None, accept=False, occurred=True):
        frame = {"source": key, "account": o.user["account"], "bot_stage": o.bot["assignment"], "reply_bot": "100",
                 "kind": "message", "space": GROUP, "observed": observed or at, "segments": segments, "text": text,
                 "sender": {"nickname": "Alice"}}
        if occurred:
            frame["occurred"] = at
        frames[key] = frame
        return deliver(frame, accept)

    def deliver(frame, accept=False):
        return o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *(["--accept"] if accept else []))["event"]

    def named(key, at, **how):
        """The number is the mention's, and stands again across two text segments."""
        return record(key, at, [{"type": "mention", "account": bob["account"], "native": "1001", "label": "Bob",
                                 "span": {"segment": 0, "start": 0, "end": 8}},
                                {"type": "text", "text": " 问10"}, {"type": "text", "text": "01 好吗，10012"}],
                      "[提及1001] 问1001 好吗，10012", **how)

    def claimed(event):
        execution = o.op("ingress", "claim", event)["execution"]
        o.op("model", "root", execution, 20, 100000)
        return execution

    def fact(execution, event, key, body, quote):
        return o.op("memory", "edit", execution, o.actor, key, json.dumps({
            "action": "add", "subject": {"kind": "person", "person": o.actor}, "fact_key": key, "body": body,
            "metadata": {"kind": "fact"}, "evidence": [{"kind": "event", "id": event, "quote": quote}]},
            ensure_ascii=False), "--admin")["fact"]

    def stored(event):
        envelope, mentions = o.rows("SELECT envelope,mentions FROM events WHERE id=?", event)[0]
        return json.loads(envelope), json.loads(mentions)

    def view(event):
        """The message's text, its text segments, and whom its mentions column names."""
        frame, rows = stored(event)
        return (frame["text"], [s["text"] for s in frame["segments"] if s["type"] == "text"],
                [(r["native"], r["account"], r["original"]) for r in rows])
    clean = (f"[提及{MARKER}] 问{MARKER} 好吗，10012", [f" 问{MARKER}", " 好吗，10012"], [(MARKER, None, None)])

    with o.svc.running():
        for person in (BOB, ERIN):
            o.op("person", "create", person)
        o.op("person", "set-admin", o.actor, "true")
        bob = o.op("account", "open", "qq", "compact", "1001", 1, "--person", BOB, "--start", 1)
        about = named("about", 1000, accept=True)
        undated = named("undated", 2000, occurred=False)
        plain = record("plain", 3000, [{"type": "text", "text": "我喜欢爬山"}], "我喜欢爬山", accept=True)
        told, apart = claimed(about), claimed(plain)
        facts = {"named": fact(told, about, "named", "常和 1001 一起玩", "问1001 好吗"),
                 "unsent": fact(told, about, "unsent", "爱提问", "好吗"),
                 "unknown": fact(told, about, "unknown", "说话客气", "好吗"),
                 "apart": fact(apart, plain, "apart", "喜欢爬山", "喜欢爬山")}
        o.op("account", "transfer", bob["assignment"], MOVED, MOVED, "--person", ERIN)

    bodies = {}

    def sent(provider):
        return sorted(text.rpartition("Fact: ")[2] for _, inputs in provider.requests for text in inputs)

    def items(name):
        return [state for state, in o.rows("SELECT state FROM embedding_items WHERE fact=? ORDER BY rowid", facts[name])]

    def interrupted():
        """The two requests as a worker leaves them: one never sent, one whose answer never came."""
        for name in ("unsent", "unknown"):
            logical = requests[name]
            yield "UPDATE embedding_requests SET state='prepared' WHERE logical=?", (logical,)
            yield "UPDATE embedding_items SET state='pending' WHERE logical=?", (logical,)
            yield "DELETE FROM fact_vectors WHERE fact=?", (facts[name],)
        yield "DELETE FROM model_attempts WHERE logical=?", (requests["unsent"],)
        yield ("UPDATE model_attempts SET state='unknown',ever_unknown=1,response=NULL,status_code=NULL,received_at=NULL"
               " WHERE logical=?", (requests["unknown"],))

    with Recorder("/v1/embeddings") as peer, Embeddings(peer, lambda i: vectors([(1.0, 0.0)] * len(i))) as provider:
        w.hybrid(peer, 2, batch=1)
        with o.svc.running():
            o.until(lambda: o.op("memory", "vector-status")["covered"] == 4)
        ctx.check("the vector request for a fact about Bob first carries the number",
                  any(NUMBER.search(text) for text in sent(provider)))
        # The forget runs without a vector worker, so nothing sends the interrupted requests before it.
        (o.svc.data / "yuki.toml").write_text('format_version=1\nlisten="127.0.0.1:0"\n[memory]\nmode="lexical-only"\n', encoding="utf-8")
        requests = {name: o.rows("SELECT logical FROM embedding_items WHERE fact=?", fid)[0][0] for name, fid in facts.items()}

        entry, = o.rows("SELECT entry_id FROM events WHERE id=?", about)[0]
        extraction, late_reader, note = (str(uuid.uuid4()) for _ in range(3))
        said = {"group_id": 3077, "message": [{"type": "at", "data": {"qq": "1001"}}, {"type": "text", "data": {"text": " 10"}},
                                              {"type": "text", "data": {"text": "01 收到"}}]}
        result = {"revision": 1001, "changes": [
            {"platform": "qq", "external_account_id": "1001", "user_id": 1001, "note": "问 1001"},
            {"platform": "telegram", "external_account_id": "1001"}]}
        early, later = receipt(o.actor, "1970-01-01T00:00:50Z", result), receipt(o.actor, "1970-01-01T00:03:20Z", result)
        stamp = "2026-12-01T00:00:00Z"
        w.write(*interrupted(),
                ("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                 " VALUES(?,'sent-fixture','external','send',?,'confirmed','{}')", (told, json.dumps(said))),
                ("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,observed_at)"
                 " SELECT bot_stage,entry_id,'sent-1',?,'sent-fixture',raw_actor,?,50000 FROM events WHERE id=?",
                 (told, json.dumps(said, ensure_ascii=False), about)),
                # An extraction of an unrelated message that was shown Yuki's own message as context, and its child.
                ("INSERT INTO main_origins(ref,kind,conversation) VALUES('memory-extract:fixture','memory_extract',?)", (entry,)),
                ("INSERT INTO executions(id,origin,state) VALUES(?,'memory-extract:fixture','completed')", (extraction,)),
                ("INSERT INTO main_origins(ref,kind,conversation,parent) VALUES('child:fixture','child',?,?)", (entry, extraction)),
                ("INSERT INTO executions(id,origin,state) VALUES(?,'child:fixture','completed')", (late_reader,)),
                ("INSERT INTO extraction_batches(id,execution,owner,logical,contract,task,trigger_reason,state)"
                 " VALUES('batch-fixture',?,'space:3077','extract-fixture','{}',?,'count','committed')",
                 (extraction, json.dumps({"context": "@1001 1001 收到"}))),
                ("INSERT INTO extraction_sources(batch,event,role,version,subjects) VALUES('batch-fixture',?,'primary','v',?)",
                 (plain, json.dumps({"speaker": o.actor, "member_" + BOB: BOB}))),
                ("INSERT INTO extraction_outbound(batch,outbound,version) SELECT 'batch-fixture',id,'v' FROM social_outbound"
                 " WHERE child='sent-fixture'", ()),
                *[("INSERT INTO memory_profiles(person,audience,version,created_at,updated_at) VALUES(?,'private',1,?,?)",
                   (person, stamp, stamp)) for person in (o.actor, ERIN)],
                *[("INSERT INTO memory_profile_versions(person,audience,version,entries,topics,source,reason,created_at)"
                   " VALUES(?,'private',1,?,'[]','dream','fixture',?)", (person, json.dumps([text], ensure_ascii=False), stamp))
                  for person, text in ((o.actor, "常和 1001 一起玩"), (ERIN, "喜欢唱歌"))],
                *[("INSERT INTO core_meta(key,value) VALUES(?,?)", ("control-receipt:" + key + note, json.dumps(row, ensure_ascii=False)))
                  for key, row in (("early", early), ("later", later))])

        with o.svc.running():
            o.op("privacy", "forget", "forget-bob-traces", BOB)
            ctx.equal("a number split over two text segments goes as its reader sees it, and nobody is named beside it",
                      [view(e) for e in (about, undated)], [clean, clean])
            arrived = named("arrived", MOVED - 5000, observed=MOVED + 5000)
            newer = named("newer", MOVED + 6000)
            ctx.equal("a message sent before the forget and first delivered after it is stored without the number",
                      view(arrived), clean)
            ctx.equal("a new message about the number's next holder stays as sent",
                      view(newer), ("[提及1001] 问1001 好吗，10012", [" 问10", "01 好吗，10012"], [("1001", bob["account"], ERIN)]))
            kept = o.rows("SELECT id,envelope,mentions FROM events ORDER BY id")
            again = [deliver(frames["arrived"]), deliver(frames["about"], True),
                     deliver({**frames["undated"], "observed": MOVED + 90000})]
            ctx.equal("each of them delivered again is the same event, whoever holds the number by then",
                      (again, o.rows("SELECT id,envelope,mentions FROM events ORDER BY id")), ([arrived, about, undated], kept))

            other = json.loads(json.dumps(frames["about"]))
            other["segments"][0].update(account=o.user["account"], native=None)
            o.svc.command("operator", "ingress", "record", json.dumps(other, ensure_ascii=False), accepted=False,
                          name="the same key with somebody else in the forgotten person's place is another message")
            ctx.equal("the refused message leaves the stored one as it was",
                      o.rows("SELECT id,envelope,mentions FROM events ORDER BY id"), kept)

            ctx.equal("Yuki's own message loses a number split over two text segments",
                      json.loads(o.rows("SELECT body FROM social_outbound WHERE child='sent-fixture'")[0][0])["message"],
                      [{"type": "at", "data": {"qq": MARKER}}, {"type": "text", "data": {"text": f" {MARKER}"}},
                       {"type": "text", "data": {"text": " 收到"}}])
            ctx.equal("an extraction shown only Yuki's message about them, and what it started, are fenced",
                      o.rows("SELECT count(*) FROM participation_mention_redactions WHERE execution IN(?,?)", extraction, late_reader),
                      [(2,)])
            ctx.equal("the extraction keeps neither its task nor an alias for the forgotten person",
                      (o.rows("SELECT task FROM extraction_batches"), o.rows("SELECT subjects FROM extraction_sources")),
                      ([("{}",)], [(None,)]))

            bodies.update(o.rows("SELECT f.fact_key,v.body FROM memory_facts f JOIN memory_versions v ON v.fact=f.id"
                                 " AND v.revision=f.revision WHERE f.status='active'"))
            ctx.equal("a fact written from the message loses the number, the others stay", bodies,
                      {"named": f"常和 {MARKER} 一起玩", "unsent": "爱提问", "unknown": "说话客气", "apart": "喜欢爬山"})
            ctx.equal("the vector of the changed fact goes, the vector of an unrelated one stays",
                      [o.rows("SELECT count(*) FROM fact_vectors WHERE fact=?", facts[n])[0][0] for n in ("named", "apart")], [0, 1])
            ctx.equal("a profile written from such a fact goes with its versions, another person's stays",
                      (o.rows("SELECT person FROM memory_profiles"), o.rows("SELECT person,entries FROM memory_profile_versions")),
                      ([(ERIN,)], [(ERIN, json.dumps(["喜欢唱歌"], ensure_ascii=False))]))

            receipts = [json.loads(o.rows("SELECT value FROM core_meta WHERE key=?", "control-receipt:" + key + note)[0][0])
                        for key in ("early", "later")]
            ctx.equal("a receipt loses the number where it was theirs then, and keeps counts, revisions and other platforms",
                      receipts[0], {**early, "result": {"revision": 1001, "changes": [
                          {"platform": "qq", "external_account_id": MARKER, "user_id": MARKER, "note": f"问 {MARKER}"},
                          {"platform": "telegram", "external_account_id": "1001"}]}})
            ctx.equal("a receipt about the number's next holder is untouched", receipts[1], later)

            ended = [(o.rows("SELECT state FROM embedding_requests WHERE logical=?", requests[n])[0][0], items(n))
                     for n in ("unsent", "unknown")]
            ctx.equal("the forget ends both vector requests: one never sent is free again, one sent stays unknown",
                      ended, [("erased", ["released"]), ("erased", ["unknown"])])

        # An earlier reader left such requests as they stood when the forget fenced them.
        w.write(*interrupted())
        provider.requests.clear()
        w.hybrid(peer, 2, batch=1)
        with o.svc.running():
            o.until(lambda: o.op("memory", "vector-status")["covered"] == 3)
            ctx.equal("a start repairs them: the worker sends what was never sent and what changed, once, and not the unknown one",
                      (sent(provider), items("unsent"), items("unknown")),
                      (sorted([bodies["named"], bodies["unsent"]]), ["released", "stored"], ["unknown"]))
    return {"cleaned": [about, undated, arrived], "kept": [plain, newer], "late": [late_vector(ctx), late_extraction(ctx)]}


def late_vector(ctx):
    """One request carries the texts of two facts, and its answer comes after a forget changed one of them."""
    w = World(ctx, "forget-late-vector")
    o = w.o
    with o.svc.running():
        o.op("person", "create", BOB)
        o.op("person", "set-admin", o.actor, "true")
        bob = o.op("account", "open", "qq", "compact", "1001", 1, "--person", BOB, "--start", 1)
        about = o.op("ingress", "record", json.dumps({
            "source": "late", "account": o.user["account"], "bot_stage": o.bot["assignment"], "reply_bot": "100", "kind": "message",
            "space": GROUP, "occurred": 1000, "observed": 1000, "sender": {"nickname": "Alice"}, "segments": [
                {"type": "mention", "account": bob["account"], "native": "1001", "label": "Bob"},
                {"type": "text", "text": " 好吗"}]}, ensure_ascii=False), "--accept")["event"]
        told = o.op("ingress", "claim", about)["execution"]
        o.op("model", "root", told, 20, 100000)
        facts = {key: o.op("memory", "edit", told, o.actor, key, json.dumps({
            "action": "add", "subject": {"kind": "person", "person": o.actor}, "fact_key": key, "body": body,
            "metadata": {"kind": "fact"}, "evidence": [{"kind": "event", "id": about, "quote": "好吗"}]}, ensure_ascii=False),
            "--admin")["fact"] for key, body in (("named", "常和 1001 一起玩"), ("same", "爱提问"))}
    release = threading.Event()

    def answer(inputs):
        release.wait(20)
        return vectors([(1.0, 0.0)] * len(inputs))

    def items(key):
        return [state for state, in o.rows("SELECT state FROM embedding_items WHERE fact=? ORDER BY rowid", facts[key])]
    with Recorder("/v1/embeddings") as peer, Embeddings(peer, answer) as provider:
        w.hybrid(peer, 2)
        try:
            with o.svc.running():
                o.until(lambda: provider.requests)
                o.op("privacy", "forget", "forget-bob-late", BOB)
                ctx.equal("a forget withdraws the request in flight and drops only the text it changed",
                          (o.rows("SELECT state FROM embedding_requests"), items("named"), items("same")),
                          ([("erased",)], ["stale"], ["unknown"]))
                release.set()
                o.until(lambda: o.rows("SELECT count(*) FROM fact_vectors") == [(2,)])
                ctx.equal("the late answer gives the unchanged fact its vector, so only the changed one is asked for again",
                          ([sorted(text.rpartition("Fact: ")[2] for text in inputs) for _, inputs in provider.requests],
                           items("named"), items("same")),
                          ([sorted(["常和 1001 一起玩", "爱提问"]), [f"常和 {MARKER} 一起玩"]], ["stale", "stored"], ["stored"]))
        finally:
            release.set()
    return facts


def late_extraction(ctx):
    """Two members go by one name when an extraction is sent, and one of them is forgotten before it is answered."""
    w = World(ctx, "forget-late-extraction")
    o = w.o

    def say(key, at, words, account, name):
        return o.op("ingress", "record", json.dumps({
            "source": key, "account": account, "bot_stage": o.bot["assignment"], "reply_bot": "100", "kind": "message",
            "space": GROUP, "occurred": at, "observed": at, "sender": name, "segments": [{"type": "text", "text": words}]},
            ensure_ascii=False))["event"]
    alice = o.user["account"], {"nickname": "Alice"}
    with o.svc.running():
        for person, number, card in ((BOB, "1001", "Bobby"), (ERIN, "1003", "Erin")):
            o.op("person", "create", person)
            account = o.op("account", "open", "qq", "compact", number, 1, "--person", person, "--start", 1)["account"]
            say("hello-" + number, 100, "大家好", account, {"nickname": "Bob", "card": card})
        # More messages than an extraction is shown as context, so that it read nothing of the two.
        for n in range(9):
            say("between-%d" % n, 200 + n, "路过", *alice)
    with Recorder() as model:
        with (o.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write('\n[extraction]\nmode="json_schema"\ntrigger_count=2\nmax_wait_seconds=3600\nmax_characters=8000\n'
                      '[extraction.profile]\nendpoint="%s"\nmodel="extract-fixture"\nname="Yuki"\nmerge_ms=0\nroot_slots=1\n'
                      'max_input_units=300000\nmax_output=4096\n' % model.url)
        with o.svc.running():
            said = [say("said-%d" % n, 1000 + n, "Bob 喜欢猫", *alice) for n in range(2)]
            _, q = o.wire(model)
            before, = {raw for raw, in o.rows("SELECT subjects FROM extraction_sources WHERE role='primary'")}
            o.op("privacy", "forget", "forget-bob-extraction", BOB)
            names = {"speaker": o.actor, "name:Alice": o.actor, "name:Erin": ERIN}
            ctx.equal("a sent extraction loses the forgotten person's own name and gains none for the one who shared the other",
                      (json.loads(before), [json.loads(raw) for raw, in
                                            o.rows("SELECT subjects FROM extraction_sources WHERE role='primary'")]),
                      ({**names, "name:Bobby": BOB}, [names] * 2))
            reply(q, json.dumps({"claims": [{"source_event_id": said[0], "claim": {
                "subject_ref": reference, "scope_type": "person_group", "memory_key": reference, "category": "preference",
                "content": "喜欢猫", "evidence_quote": "Bob 喜欢猫", **more}}
                for reference, more in (("speaker", {}), ("named_member", {"subject_name": "Bob"}))]}, ensure_ascii=False))
            o.until(lambda: o.rows("SELECT 1 FROM extraction_batches WHERE state='committed'"))
            ctx.equal("its paid answer is saved, and what it says of the shared name is not put down to the other member",
                      (o.rows("SELECT reason FROM extraction_results ORDER BY ordinal"), o.rows("SELECT person FROM memory_facts")),
                      ([("created",), ("subject_not_in_original_scope",)], [(o.actor,)]))
    return said
