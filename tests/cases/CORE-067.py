"""T0463 through ingress, SQLite and the loopback Main wire."""

import json
import sqlite3
from contextlib import closing
from tests.harness import app_history, chat_forwards, contact_targets, event_lines, group_names, history_groups, history_queries, ingress_facts, overheard, own_lines, own_wires, permanent_history, send_reach, window_history
from tests.harness.compact import Owner, reply
from tests.peers.chat.recorder import Recorder


def run(ctx):
    o = Owner(ctx, "replies", 22)
    def message(key, native, text, target=None, space=None):
        parts = [{"type": "text", "text": text}]
        if target:
            parts.insert(0, {"type": "reply", "native_id": target, "snapshot": {
                "text": "outside-" + target, "segments": ["part-" + target],
                "attachments": ["file-" + target]}})
        return json.dumps({
            "source": key, "native_id": native, "space": space,
            "account": o.user["account"], "bot_stage": o.bot["assignment"],
            "reply_bot": "100", "kind": "message", "occurred": 100, "observed": 100,
            "segments": parts,
        })

    def record(frame, accept=False):
        return o.op("ingress", "record", frame, *(["--accept"] if accept else []))["event"]

    frames = [message("reply-" + key, "r-" + key, "request-" + key, key)
              for key in ("edited", "erased", "external")]
    with o.svc.running():
        record(message("wrong-group", "edited", "foreign-marker", space="elsewhere"))
        edited = record(message("first", "edited", "pre-edit"))
        erased = record(message("second", "erased", "pre-erase"))
        events = [record(frame) for frame in frames]
        record(message("reused", "edited", "same-locator-later"))
    db_path = o.svc.data / "core.sqlite"
    # Stage a committed edit and an erasure between observation and promotion.
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("UPDATE events SET envelope=json_set(envelope,'$.segments[0].text',?) WHERE id=?",
                   ("current-edited-quote", edited))
        mark = db.execute("INSERT INTO source_erasure_requests(erase_key,subject,sources) VALUES(?,?,?)",
                          ("quote-erasure", o.actor, json.dumps([erased]))).lastrowid
        db.execute("INSERT INTO invalidated_sources VALUES(?,?,?)", (erased, o.actor, mark))
        db.commit()
    links = o.rows("SELECT event,target,state FROM event_reply_links ORDER BY event")
    ctx.equal("admission locks local targets and preserves external identity", links,
              [(events[0], edited, "linked"), (events[1], erased, "linked"), (events[2], None, "external")])
    sizes = o.rows("SELECT id,length(envelope),instr(envelope,'snapshot') FROM events WHERE id IN(?,?,?) ORDER BY id", *events)
    ctx.check("no second copy of an internal quote", [bool(row[2]) for row in sizes] == [False, False, True])
    wires = []
    with Recorder() as model:
        o.config(model, binding=False)
        with o.svc.running():
            for frame, event in zip(frames, events):
                ctx.equal("redelivery promotes the original observation", record(frame, True), event)
                wire, q = o.wire(model)
                wires.append(json.dumps(wire["messages"][-1], ensure_ascii=False))
                reply(q, "received")
                o.finished(event)
    ctx.check("debounced quote reopens only the locked event", "current-edited-quote" in wires[0]
              and not any(s in wires[0] for s in ("outside-edited", "same-locator-later", "pre-edit", "foreign-marker")))
    ctx.check("invalidated quote drops text segments and attachments", "回复:" not in wires[1] and "回复:账本外消息" in wires[2]
              and not any(s in wires[1] for s in ("outside-erased", "part-erased", "file-erased", "pre-erase")))
    ctx.check("external snapshot survives without a ledger id", all(s in wires[2] for s in
              ("outside-external", "part-external", "file-external")))
    deps = o.rows("SELECT d.event FROM main_dependencies d JOIN executions x ON x.id=d.execution WHERE x.source=?", events[0])
    ctx.check("rendered quote participates in source revocation", (edited,) in deps)
    attempts = o.rows("SELECT state,count(*) FROM model_attempts GROUP BY state")
    ctx.equal("one Main request per promoted event", sum(row[1] for row in attempts), 3)
    ctx.write("paid-journal-invariance.json", {"loopback_only": True, "attempts": attempts})
    ctx.write("file-quote-identity.json", links)
    ctx.write("projection-invalidation.json", {"erased": erased, "read_dependencies": deps})
    ctx.write("domain-source-review.json", {"commit": "704dd0bb48d25cd2997aa7cb1deb61aa456221d8",
                                            "path": "src/yuki/services/processor.py", "method": "_current_reply"})
    names = group_names.notices(ctx)
    scenes = {scene.__name__.rsplit(".", 1)[-1]: scene.exercise(ctx)
              for scene in (history_queries, ingress_facts, event_lines, permanent_history, history_groups,
                            app_history, contact_targets, overheard, own_lines, own_wires, window_history, send_reach,
                            chat_forwards)}
    return {"events": events, "envelope_lengths": sizes, "group_names": names, **scenes}
