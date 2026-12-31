"""A number that changed hands, and work in progress, when its first holder is forgotten.

The extraction batches, the sent messages and the vector rows are fixture rows written while the service is stopped.
"""

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing

from tests.harness.compact import Owner
from tests.harness.memory_recall import World

BOB = "00000000-0000-4000-8000-000000007621"
ERIN = "00000000-0000-4000-8000-000000007622"
DAN = "00000000-0000-4000-8000-000000007623"
GROUP = "3078"
MARKER = "[已删除用户]"
MOVED = 100000


def digest(value):
    """The core's version of a JSON value: sorted keys, no spaces."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def said(number):
    return {"group_id": 3078, "message": [{"type": "at", "data": {"qq": number}}, {"type": "text", "data": {"text": f" {number} 好"}}]}


def exercise(ctx):
    w = World(ctx, "forget-derived")
    o = w.o

    def record(key, at, segments, *, account=None, name="Alice", card=None, occurred=True, accept=False):
        frame = {"source": key, "account": (account or o.user)["account"], "bot_stage": o.bot["assignment"], "reply_bot": "100",
                 "kind": "message", "space": GROUP, "observed": at, "segments": segments,
                 "sender": {"nickname": name, **({"card": card} if card else {})}}
        if occurred:
            frame["occurred"] = at
        return o.op("ingress", "record", json.dumps(frame, ensure_ascii=False), *(["--accept"] if accept else []))["event"]

    def named(key, at, *more, **how):
        return record(key, at, [{"type": "mention", "account": bob["account"], "native": "1001", "label": "Bob"}, *more], **how)

    def text(words):
        return {"type": "text", "text": words}

    def claimed(event):
        execution = o.op("ingress", "claim", event)["execution"]
        o.op("model", "root", execution, 20, 100000)
        return execution

    def add(execution, event, key, body, quote, **metadata):
        return o.op("memory", "edit", execution, o.actor, key, json.dumps({
            "action": "add", "subject": {"kind": "person", "person": o.actor}, "fact_key": key, "body": body,
            "metadata": {"kind": "fact", **metadata}, "evidence": [{"kind": "event", "id": event, "quote": quote}]},
            ensure_ascii=False), "--admin")["fact"]

    with o.svc.running():
        for person in (BOB, ERIN, DAN):
            o.op("person", "create", person)
        o.op("person", "set-admin", o.actor, "true")
        for owner in ("watcher", "keeper", "reviewer"):
            o.op("privacy", "owner", owner, "true")
        bob = o.op("account", "open", "qq", "compact", "1001", 1, "--person", BOB, "--start", 1)
        # Two members go by the name Bob when the extractions are made. Only the card tells them apart.
        own = [record("own-%d" % n, 500 + n, [text("Bob 的话")], account=bob, name="Bob", card="Bobby") for n in range(2)]
        erin = o.op("account", "open", "qq", "compact", "1003", 1, "--person", ERIN, "--start", 1)
        record("namesake", 600, [text("我也叫 Bob")], account=erin, name="Bob")
        about = named("about", 1000, text(" 和1001 爬山"), text(" 问 1001"), accept=True)
        voice = named("voice", 2000, {"type": "media", "kind": "record", "reference": "voice-1"}, accept=True)
        plain = [record("plain-%d" % n, 3000 + n, [text("我喜欢爬山")], accept=True) for n in range(3)]
        told = claimed(about)
        climbed = add(told, about, "climbed", "和 1001 爬过山", "问 1001")
        hiked = add(told, about, "hiked", "周末去爬山", "问 1001")
        keyed = add(told, about, "朋友 1001", "喜欢唱歌", "问 1001", category="1001 的事")
        o.op("account", "transfer", bob["assignment"], MOVED, MOVED, "--person", ERIN)
        undated = named("undated", 2500, text(" 在吗"), occurred=False)
        newer = named("newer", MOVED + 1000, text(" 问 1001"), accept=True)
        later = claimed(newer)
        row = o.op("memory", "read", later, o.actor, "--fact", climbed)["items"][0]
        o.op("memory", "edit", later, o.actor, "climbed-again", json.dumps({
            "action": "correct", "fact": climbed, "revision": 1, "proof": row["proof"], "body": "和 1001 又爬了一次山",
            "evidence": [{"kind": "event", "id": newer, "quote": "问 1001"}]}, ensure_ascii=False), "--admin")
        o.op("privacy", "acquire", "watcher", "participation:note", undated)
        o.op("privacy", "acquire", "keeper", "maintenance:note", about)
        # An account can be called what the marker says.
        dan = o.op("account", "open", "qq", "compact", "已删除用户", 1, "--person", DAN, "--start", 1)
        odd = record("odd", 4000, [{"type": "mention", "account": dan["account"], "native": "已删除用户", "label": "Dan"},
                                   text(" 已删除用户 在吗")], accept=True)
        oddly = add(claimed(odd), odd, "odd", "已删除用户 喜欢猫", "在吗")
        ctx.equal("a mention without a time names nobody once the number has moved",
                  json.loads(o.rows("SELECT mentions FROM events WHERE id=?", undated)[0][0])[0]["original"], None)
        senders = [claimed(event) for event in plain]

    def document(category, key, body):
        return hashlib.sha256(f"Kind: fact\nCategory: {category}\nKey: {key}\nFact: {body}".encode()).hexdigest()

    entry, = o.rows("SELECT entry_id FROM events WHERE id=?", about)[0]
    batches = {name: str(uuid.uuid4()) for name in ("unsent", "sent", "waiting")}
    members = {"unsent": [own[0], plain[0]], "sent": [own[1], plain[1]], "waiting": [plain[2]]}
    envelope = json.loads(o.rows("SELECT envelope FROM events WHERE id=?", plain[2])[0][0])
    names = {"speaker": o.actor, "name:Alice": o.actor}
    rows = []
    for name, execution in batches.items():
        rows += [("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'memory_extract',?)", ("memory-extract:" + name, entry)),
                 ("INSERT INTO executions(id,origin,state) VALUES(?,?,'running')", (execution, "memory-extract:" + name)),
                 ("INSERT INTO extraction_batches(id,execution,owner,logical,contract,task,trigger_reason,state)"
                  " VALUES(?,?,?,?,'{}','{}','count','prepared')", (name, execution, "space:" + name, name + "-request"))]
        for event in members[name]:
            rows += [("INSERT INTO extraction_events(event,owner,entry,arrived,characters,state,batch) VALUES(?,?,?,0,5,'reserved',?)",
                      (event, "space:" + name, entry, name)),
                     ("INSERT INTO extraction_sources(batch,event,role,version,subjects) VALUES(?,?,'primary',?,?)",
                      (name, event, digest([envelope, [], {**names, "name:Bobby": BOB}]), json.dumps({**names, "name:Bobby": BOB})))]
    rows.append(("INSERT INTO model_attempts(id,logical,ordinal,state,ever_unknown) VALUES('sent-request:0','sent-request',0,'unknown',1)", ()))
    # One message confirmed after the number moved, one never confirmed, and one composed for its next holder.
    for execution, planned, confirmed in zip(senders, (50000, 50000, MOVED + 10), (True, False, False)):
        rows += [("INSERT INTO operations(namespace,operation_id,action,target,payload,state) VALUES(?,'said','external','send','{}','unknown')", (execution,)),
                 ("INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state)"
                  " VALUES(?,'said-0','external','send_group_msg','{}','said',0,'unknown')", (execution,)),
                 ("INSERT INTO social_plans(namespace,operation_id,actor,entry,stage,native_target,scope,window)"
                  " VALUES(?,'said',?,?,?,'3078','group',1)", (execution, o.actor, entry, o.bot["assignment"])),
                 ("INSERT INTO social_parts(namespace,operation_id,ordinal,child,wire_action,params,state,planned_at)"
                  " VALUES(?,'said',0,'said-0','send_group_msg',?,'unknown',?)", (execution, json.dumps(said("1001"), ensure_ascii=False), planned))]
        if confirmed:
            rows.append(("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,observed_at)"
                         " VALUES(?,?,'sent-1',?,'said-0',?,?,?)",
                         (o.bot["assignment"], entry, execution, o.actor, json.dumps(said("1001"), ensure_ascii=False), MOVED + 5000)))
    # The current texts of two facts were sent for a vector and no answer came; the third has its vector.
    for ordinal, (fact, revision, state, content) in enumerate((
            (climbed, 2, "unknown", document("", "climbed", "和 1001 又爬了一次山")),
            (hiked, 1, "unknown", document("", "hiked", "周末去爬山")),
            (keyed, 1, "stored", document("1001 的事", "朋友 1001", "喜欢唱歌")))):
        rows += [("INSERT INTO embedding_items(logical,ordinal,fact,revision,content_hash,state) VALUES('vector-fixture',?,?,?,?,?)",
                  (ordinal, fact, revision, content, state)),
                 ("INSERT INTO fact_vectors(fact,profile,purpose,dimension,content_hash,revision,vector) VALUES(?,'fixture','document',2,?,?,?)",
                  (fact, content, revision, bytes(8)))]
    # Two games a plugin plays in the group: one was shown the message about Bob, the other a message about nobody.
    for session, source in (("told", about), ("apart", plain[0])):
        rows += [("INSERT INTO plugin_sessions(plugin,id,created_key,created_hash,revision,scope_kind,entry,space,name,instructions,"
                  "route,purpose,persistence,boot,context_profile) SELECT 'game',?,?,'0','1','group',id,space,'1001 的游戏','陪 1001 玩',"
                  "'game','game','durable','boot','none' FROM entries WHERE id=?", (session, session, entry)),
                 ("INSERT INTO plugin_session_messages(plugin,session,sequence,epoch,role,body,digest) VALUES('game',?,1,0,'user','问 1001','0')",
                  (session,)),
                 ("INSERT INTO plugin_session_turns(id,plugin,session,epoch,original_key,digest,authority,model_params,user_sequence,state)"
                  " VALUES(?,'game',?,0,'turn','0','{}','{}',1,'confirmed')", (str(uuid.uuid4()), session)),
                 ("INSERT INTO plugin_session_sources(plugin,session,source) VALUES('game',?,?)", (session, source))]
    # A quality report about a message outlives the reviewer's right to read it.
    rows.append(("INSERT INTO maintenance_quality_dependencies(owner,source,reference) VALUES('reviewer',?,'report-1')", (voice,)))
    w.write(*rows)

    with o.svc.running():
        o.op("privacy", "forget", "forget-bob-derived", BOB)
        ctx.equal("a fact that rests on a cleaned message loses the number in every version, whoever held it later",
                  o.rows("SELECT body FROM memory_versions WHERE fact=? ORDER BY revision", climbed),
                  [(f"和 {MARKER} 爬过山",), (f"和 {MARKER} 又爬了一次山",)])
        ctx.equal("the vector asked for with the number is asked for again without it",
                  (o.rows("SELECT state FROM embedding_items WHERE fact=?", climbed),
                   o.rows("SELECT count(*) FROM fact_vectors WHERE fact=?", climbed)), ([("stale",)], [(0,)]))
        ctx.equal("a vector request of a text that did not change keeps its unknown outcome, so it is never sent again",
                  (o.rows("SELECT state FROM embedding_items WHERE fact=?", hiked),
                   o.rows("SELECT count(*) FROM fact_vectors WHERE fact=?", hiked)), ([("unknown",)], [(1,)]))
        ctx.equal("a fact's key and category lose the number, in its history and its search index too",
                  (o.rows("SELECT f.fact_key,d.category FROM memory_facts f JOIN extract_fact_details d ON d.fact=f.id WHERE f.id=?", keyed),
                   o.rows("SELECT memory_key,category FROM fact_metadata_versions WHERE fact=?", keyed),
                   o.rows("SELECT memory_key,category FROM memory_retrieval_fts WHERE rowid=(SELECT number FROM memory_facts WHERE id=?)", keyed)),
                  ([(f"朋友 {MARKER}", f"{MARKER} 的事")],) * 3)
        ctx.equal("the vector sent with the old key is made again",
                  (o.rows("SELECT state FROM embedding_items WHERE fact=?", keyed),
                   o.rows("SELECT count(*) FROM fact_vectors WHERE fact=?", keyed)), ([("stale",)], [(0,)]))

        def queue(name):
            return [o.rows("SELECT state,batch FROM extraction_events WHERE event=?", event)[0] for event in members[name]]
        ctx.equal("an extraction never sent gives back the other person's message, not the forgotten one's",
                  queue("unsent"), [("erased", "unsent"), ("queued", None)])
        ctx.equal("an extraction that was sent asks about none of its messages again",
                  queue("sent"), [("erased", "sent"), ("erased", "sent")])
        ctx.equal("an extraction that knew the person only as a member stays ready, bound to the names left",
                  (o.rows("SELECT state FROM extraction_batches WHERE id='waiting'"), queue("waiting"),
                   [(version, json.loads(subjects)) for version, subjects in
                    o.rows("SELECT version,subjects FROM extraction_sources WHERE batch='waiting'")]),
                  ([("prepared",)], [("reserved", "waiting")], [(digest([envelope, [], names]), names)]))

        ctx.equal("a sent message is judged by when it was composed, not by when the platform confirmed it",
                  json.loads(o.rows("SELECT body FROM social_outbound WHERE namespace=?", senders[0])[0][0]), said(MARKER))
        ctx.equal("a message never confirmed loses its copy, one to the number's next holder stays",
                  [json.loads(o.rows("SELECT params FROM social_parts WHERE namespace=?", execution)[0][0]) for execution in senders[1:]],
                  [{}, said("1001")])
        ctx.equal("only the execution that named the forgotten person is fenced",
                  [o.rows("SELECT count(*) FROM participation_mention_redactions WHERE execution=?", execution)[0][0]
                   for execution in senders[1:]], [1, 0])
        ctx.equal("a plugin holding a message whose mention was resolved only by the forget is told to drop it",
                  [item["sources"] for item in o.op("privacy", "pending", "watcher")["obligations"]], [[undated]])

        ctx.equal("a holder for any other purpose, and one that keeps only a report, are told too",
                  [[item["sources"] for item in o.op("privacy", "pending", owner)["obligations"]] for owner in ("keeper", "reviewer")],
                  [[[about]], [[voice]]])
        ctx.equal("a plugin session that was shown a cleaned message is erased with its messages and turns, the other goes on",
                  o.rows("SELECT s.id,s.state,s.name,s.instructions,m.body,t.state,t.model_params FROM plugin_sessions s"
                         " JOIN plugin_session_messages m ON m.session=s.id JOIN plugin_session_turns t ON t.session=s.id ORDER BY s.id"),
                  [("apart", "active", "1001 的游戏", "陪 1001 玩", "问 1001", "confirmed", "{}"),
                   ("told", "erased", None, None, None, "redacted", None)])

        o.op("privacy", "forget", "forget-dan", DAN)
        envelope = json.loads(o.rows("SELECT envelope FROM events WHERE id=?", odd)[0][0])
        ctx.equal("a forget of somebody whose account is called what the marker says ends, with one marker for each name",
                  ([s.get("text", s.get("native")) for s in envelope["segments"]],
                   o.rows("SELECT body FROM memory_versions WHERE fact=?", oddly)),
                  ([MARKER, f" {MARKER} 在吗"], [(f"{MARKER} 喜欢猫",)]))
        ctx.equal("and leaves the markers of an earlier forget as they are",
                  o.rows("SELECT body FROM memory_versions WHERE fact=? ORDER BY revision", climbed),
                  [(f"和 {MARKER} 爬过山",), (f"和 {MARKER} 又爬了一次山",)])

        listener = claimed(voice)
        o.op("history", "transcribe", listener, o.actor, voice, json.dumps(
            [{"source": "current", "segment_index": 1, "text": "1001 说晚点到，10012 不来"}], ensure_ascii=False))
        ctx.equal("a transcript written after the forget is stored without the number",
                  o.rows("SELECT text FROM history_transcripts WHERE source=?", voice), [(f"{MARKER} 说晚点到，10012 不来",)])
    return {"facts": [climbed, hiked, keyed, oddly], "batches": batches, "upgrade": upgrade(ctx)}


def upgrade(ctx):
    """A store whose reader forgot somebody before other people's messages were cleaned."""
    alice, bob = "00000000-0000-4000-8000-000000007631", "00000000-0000-4000-8000-000000007632"
    column = [{"position": 0, "native": "1002", "label": "Bob", "account": "old-bob", "assignment": "old-bob-stage",
               "original": bob, "text_start": None, "text_end": None}]
    unnamed = [{**column[0], "assignment": None, "original": None}]

    def seed(data):
        with closing(sqlite3.connect(data / "core.sqlite")) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executemany("INSERT INTO persons(id,enabled) VALUES(?,?)", ((alice, 1), (bob, 0)))
            db.executemany("INSERT INTO accounts(id,platform,namespace,native) VALUES(?,'qq','compact',?)",
                           (("old-bot", "900"), ("old-alice", "901"), ("old-bob", "1002")))
            db.executemany("INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed,started_at,ended_at)"
                           " VALUES(?,?,?,?,?,1,1,?)",
                           (("old-bot-stage", "old-bot", None, "self", "active", None),
                            ("old-alice-stage", "old-alice", alice, "person", "active", None),
                            ("old-bob-stage", "old-bob", bob, "person", "ended", 9000)))
            db.execute("INSERT INTO entries(id,scope,space) VALUES('old-group','group',?)",
                       (json.dumps(["qq", "compact", "3079"], separators=(",", ":")),))
            for n, mentions in enumerate((column, unnamed), 1):
                frame = {"source": "old-%d" % n, "native_id": None, "account": "old-alice", "bot_stage": "old-bot-stage",
                         "space": "3079", "topic": None, "occurred": 1000 * n, "observed": 1000 * n, "kind": "message",
                         "segments": [{"type": "mention", "account": "old-bob", "native": "1002", "label": "Bob"},
                                      {"type": "text", "text": " 问 1002 好"}]}
                db.execute("INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,"
                           "occurred_at,observed_at,envelope,mentions) VALUES(?,'old',?,'old-group','old-alice',?,'old-alice-stage',"
                           "'old-bot-stage',?,?,?,?)", (n, "old-%d" % n, alice, 1000 * n, 1000 * n,
                                                        json.dumps(frame, ensure_ascii=False), json.dumps(mentions)))
                db.execute("INSERT INTO accepted_sources(event_id) VALUES(?)", (n,))
                db.execute("INSERT INTO executions(id,source,original_actor,state) VALUES(?,?,?,'completed')", ("old-run-%d" % n, n, alice))
            # A third message, which names nobody: the correction that comes last of all.
            frame = {**frame, "source": "old-3", "occurred": 3000, "observed": 3000, "segments": [{"type": "text", "text": "好"}]}
            db.execute("INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,"
                       "occurred_at,observed_at,envelope,mentions) VALUES(3,'old','old-3','old-group','old-alice',?,'old-alice-stage',"
                       "'old-bot-stage',3000,3000,?,'[]')", (alice, json.dumps(frame, ensure_ascii=False)))
            db.execute("INSERT INTO accepted_sources(event_id) VALUES(3)")
            db.execute("INSERT INTO executions(id,source,original_actor,state) VALUES('old-run-3',3,?,'completed')", (alice,))
            db.execute("INSERT INTO source_owners(id,enabled) VALUES('watcher',1)")
            db.executemany("INSERT INTO source_holds(owner,item,source) VALUES('watcher','participation:note',?)", ((1,), (2,)))
            db.execute("INSERT INTO source_erasure_requests(watermark,erase_key,subject,sources) VALUES(1,'forget-old',?,'[]')", (bob,))
            db.execute("INSERT INTO person_forgets(watermark,requested,members) VALUES(1,?,?)", (bob, json.dumps([bob])))
            db.execute("INSERT INTO forgotten_people(person,watermark) VALUES(?,1)", (bob,))
            # The earlier reader already asked for the message whose mention it could resolve.
            db.execute("INSERT INTO owner_erasures(watermark,owner,sources,proof) VALUES(1,'watcher','[1]','dropped')")
            # One fact asked for at first and then corrected without a request, one the other way round, and one
            # corrected twice without a request.
            for fact, *bases in (("old-asked", "explicit", None), ("old-seen", None, "explicit"), ("old-twice", "explicit", None, None)):
                db.execute("INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status)"
                           " VALUES(?,'person',?,'subject',?,'old-run-1','active')", (fact, alice, fact))
                for revision, basis in enumerate(bases, 1):
                    if revision > 1:
                        db.execute("UPDATE memory_facts SET revision=? WHERE id=?", (revision, fact))
                    db.execute("INSERT INTO memory_versions(fact,revision,body,execution) VALUES(?,?,?,?)",
                               (fact, revision, "喜欢爬山" + "！" * revision, "old-run-%d" % revision))
                    db.execute("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,event,quote,attribution)"
                               " VALUES(?,'event',?,'v','old-group',?,?,'好',?)", (fact, str(revision), alice, revision, basis))
            db.execute("INSERT INTO memory_attributions(fact,authority) VALUES('old-seen','explicit')")
            db.commit()

    o = Owner(ctx, "forget-upgrade", 84, seed=seed)
    ctx.equal("a start after the upgrade cleans what named somebody forgotten before it, whoever the message had resolved",
              [[s.get("text", s.get("native")) for s in json.loads(raw)["segments"]]
               for raw, in o.rows("SELECT envelope FROM events WHERE id IN(1,2) ORDER BY id")], [[MARKER, f" 问 {MARKER} 好"]] * 2)
    ctx.equal("that forget is finished once", (o.rows("SELECT count(*) FROM mention_cleanups_due"),
                                              o.rows("SELECT event,watermark FROM mention_cleanups ORDER BY event")), ([(0,)], [(1, 1), (2, 1)]))
    ctx.equal("a plugin that already dropped one message is asked again for the other",
              o.rows("SELECT sources,proof FROM owner_erasures"), [("[1,2]", None)])
    ctx.equal("an upgraded store remembers which corrected fact had been asked for before its correction",
              o.rows("SELECT fact,revision,was_explicit FROM memory_fact_state_events WHERE revision=2 ORDER BY fact"),
              [("old-asked", 2, 1), ("old-seen", 2, 0), ("old-twice", 2, 1)])
    ctx.equal("a second correction finds the basis the first one left, not the one before it",
              o.rows("SELECT was_explicit FROM memory_fact_state_events WHERE fact='old-twice' AND revision=3"), [(0,)])
    kept = o.rows("SELECT id,envelope,mentions FROM events ORDER BY id")
    with o.svc.running():
        ctx.equal("the next start changes nothing further", o.rows("SELECT id,envelope,mentions FROM events ORDER BY id"), kept)
    return {"cleaned": [1, 2]}
