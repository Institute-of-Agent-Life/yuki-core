"""What a group says without addressing Yuki stands in Main's history (upstream `conversation/scope_repository.py`,
`prepare_prompt_snapshot`), and is only read there: it starts nothing, and leaves without what the turn made."""

import json
import re
import sqlite3
from contextlib import closing

from tests.harness.compact import reply
from tests.harness.event_lines import GROUP, PEOPLE, Room
from tests.peers.chat.recorder import Recorder


def beside(o, *rows):
    """What the turn left besides its answer, written beside the owner."""
    with closing(sqlite3.connect(o.svc.data / "core.sqlite", timeout=10)) as db, db:
        for sql, args in rows:
            db.execute(sql, args)


def exercise(ctx):
    with Recorder() as model:
        room = Room(ctx, model, "overheard")
        o = room.o
        with o.svc.running():
            for letter in "AB":
                o.op("person", "create", PEOPLE[letter])
            o.op("person", "set-admin", PEOPLE["A"], "true")
            asker, other = room.account("9966001", PEOPLE["A"]), room.account("9966002", PEOPLE["B"])
            mine = o.op("account", "open", "qq", "compact", "9966003", 1, "--start", 1)

            def shown(wire):
                """The stored messages of a request, by their event, without the message it answers."""
                text = "\n".join(m["content"] for m in wire["messages"][1:-2] if isinstance(m.get("content"), str))
                return [(int(event), body) for event, body in re.findall(r"^#(\d+)[^>\n]*>(.*)$", text, re.MULTILINE)]

            chat = [room.store(other, "旧书摊今天开门"), room.store(mine, "我也在"), room.store(asker, "我下午去")]
            before = o.rows("SELECT count(*) FROM executions")
            asked, wire, q = room.open(asker, "他们刚才说什么")
            execution, = o.rows("SELECT id FROM executions WHERE source=?", asked)[0]
            fact = o.op("memory", "edit", execution, PEOPLE["A"], "overheard-fact", json.dumps({
                "action": "add", "subject": {"kind": "person", "person": PEOPLE["A"]}, "fact_key": "overheard",
                "body": "问过群里的话", "metadata": {"kind": "fact"},
                "evidence": [{"kind": "event", "id": asked, "quote": "他们刚才说什么"}]}, ensure_ascii=False), "--admin")["fact"]
            reply(q, "NO_REPLY")
            o.finished(asked)
            ctx.equal("a group's messages stand in Main's history whoever they were said to", shown(wire)[:3],
                      list(zip(chat, ("旧书摊今天开门", "我也在", "我下午去"))))
            headers = re.findall(r"｜([^\n]*)\]\n#%d>" % chat[1], json.dumps(wire, ensure_ascii=False).replace("\\n", "\n"))
            ctx.equal("another of Yuki's accounts is Yuki in it", headers, ["Yuki|presence:" + mine["assignment"]])
            ctx.equal("a message only read there starts no turn and gives none its authority",
                      (before, o.rows("SELECT event FROM main_inputs"), o.rows("SELECT original_actor FROM executions"),
                       o.rows("SELECT event FROM main_dependencies WHERE execution=?", execution)),
                      ([(0,)], [(asked,)], [(PEOPLE["A"],)], [(asked,)]))

            logical, = o.rows("SELECT r.id FROM model_requests r JOIN activations a ON a.id=r.activation WHERE a.execution=?", execution)[0]
            words = json.dumps([{"role": "user", "content": "旧书摊今天开门"}], ensure_ascii=False)
            beside(o, ("INSERT INTO exec_compacts(id,execution,generation,profile,source_logical,candidate,covered,logical,base,"
                       "selected,retained,summary,state) VALUES('overheard-summary',?,1,'fixture',?,'c',1,'overheard-paid',?,?,?,?,'published')",
                       (execution, logical, words, words, words, "有人说旧书摊今天开门")),
                   ("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                    " VALUES(?,'overheard-draw','external','draw','{}','confirmed','{}')", (execution,)),
                   ("INSERT INTO drawings(id,execution,operation,logical,state,result) VALUES('overheard-drawing',?,'overheard-draw',"
                    "'overheard-drawn','failed','{\"message\":\"没画成\"}')", (execution,)),
                   ("INSERT INTO drawing_files(run,name,digest) VALUES('overheard-drawing','n','d')", ()))
            o.op("privacy", "erase", "overheard-erase", PEOPLE["B"], json.dumps([chat[0]]))
            ctx.equal("its erasure cleans the request that showed it and leaves what the turn remembered of its own",
                      (o.rows("SELECT r.request_json FROM model_requests r JOIN activations a ON a.id=r.activation"
                              " WHERE a.execution=?", execution), o.rows("SELECT status FROM memory_facts WHERE id=?", fact)),
                      ([("{}",)], [("active",)]))
            ctx.equal("and the turn's private summary of it, which no later run can begin from",
                      o.rows("SELECT state,base,selected,retained,summary FROM exec_compacts WHERE execution=?", execution),
                      [("invalid", None, None, None, None)])
            ctx.equal("a drawing the turn asked for rests on nothing it only read, and stays",
                      o.rows("SELECT d.result,f.doomed FROM drawings d JOIN drawing_files f ON f.run=d.id WHERE d.execution=?", execution),
                      [('{"message":"没画成"}', 0)])
            again, wire, q = room.open(asker, "还有谁")
            reply(q, "NO_REPLY")
            o.finished(again)
            ctx.equal("an erased message is gone from the next history and the others stay",
                      [event for event, _ in shown(wire)], [*chat[1:], asked])

            reset = o.op("ingress", "record", room.frame(asker, "/ai new"), "--accept")["event"]
            o.until(lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", reset))
            late = room.store(other, "新的一段")
            last, wire, q = room.open(asker, "现在呢")
            reply(q, "NO_REPLY")
            o.finished(last)
            ctx.equal("a new session starts after what the group said before it", [event for event, _ in shown(wire)], [late])
    return {"group": GROUP, "overheard": chat}
