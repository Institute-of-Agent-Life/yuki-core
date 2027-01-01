"""Forgetting a person takes their number out of the messages other people wrote, and out of nothing else."""

import json
import re
import sqlite3
from contextlib import closing

from tests.harness.compact import Owner, reply
from tests.peers.chat.recorder import Recorder

BOB = "00000000-0000-4000-8000-000000007601"
CAI = "00000000-0000-4000-8000-000000007602"
ERIN = "00000000-0000-4000-8000-000000007603"
GROUP = "3076"
MARKER = "[已删除用户]"
MOVED = 100000
# The number standing alone, as upstream matches it: never inside 10012 or 21001.
NUMBER = re.compile(r"(?<![A-Za-z0-9_-])1001(?![A-Za-z0-9_-])")


def spanned(text, *shown):
    """The scalar span of each part in text, in the order given."""
    return [(text.index(part), text.index(part) + len(part)) for part in shown]


def exercise(ctx):
    o = Owner(ctx, "forget-mentions", 22)
    frames = {}

    def record(key, at, segments, *, text=None, account=None, native=None, occurred=True, accept=False):
        frame = {"source": key, "account": (account or o.user)["account"], "bot_stage": o.bot["assignment"],
                 "reply_bot": "100", "kind": "message", "space": GROUP, "observed": at, "segments": segments,
                 "sender": {"nickname": "Alice" if account is None else "Bob"}}
        if occurred:
            frame["occurred"] = at if occurred is True else occurred
        if text is not None:
            frame["text"] = text
        if native:
            frame["native_id"] = native
        frames[key] = json.dumps(frame, ensure_ascii=False)
        return o.op("ingress", "record", frames[key], *(["--accept"] if accept else []))["event"]

    def mention(handle, native, label, index, span):
        return {"type": "mention", "account": handle["account"], "native": native, "label": label,
                "span": {"segment": index, "start": span[0], "end": span[1]}}

    def wire(event):
        body, q = o.wire(model)
        execution = o.rows("SELECT id FROM executions WHERE source=?", event)[0][0]
        return json.dumps(body["messages"], ensure_ascii=False), q, execution

    def requests(execution):
        return o.rows("SELECT r.request_json FROM model_requests r JOIN activations a ON a.id=r.activation"
                      " WHERE a.execution=?", execution)

    def stored(event):
        envelope, mentions = o.rows("SELECT envelope,mentions FROM events WHERE id=?", event)[0]
        return json.loads(envelope), json.loads(mentions)

    def indexed(event):
        """The search index's text for a message, once it has caught up with the message's revision."""
        o.until(lambda: o.rows("SELECT 1 FROM history_items WHERE source_event=? AND indexed=revision", event))
        return o.rows("SELECT f.raw FROM history_fields f JOIN history_items h ON h.id=f.item"
                      " WHERE h.source_event=? AND f.label='content'", event)

    text = "😸[提及1001] 和 [提及10012] 说 1001 与 10012、21001"
    clean = f"😸[提及{MARKER}] 和 [提及10012] 说 {MARKER} 与 10012、21001"
    with Recorder() as model:
        o.config(model)
        with o.svc.running():
            for person in (BOB, CAI, ERIN):
                o.op("person", "create", person)
            o.op("person", "set-admin", o.actor, "true")
            bob = o.op("account", "open", "qq", "compact", "1001", 1, "--person", BOB, "--start", 1)
            cai = o.op("account", "open", "qq", "compact", "10012", 1, "--person", CAI, "--start", 1)

            def named(key, at, **how):
                """The same words about Bob and Cai, sent at another time."""
                spans = spanned(text, "[提及1001]", "[提及10012]")
                return record(key, at, [{"type": "text", "text": "😸"}, mention(bob, "1001", "Bob", 1, spans[0]),
                                        {"type": "text", "text": " 和 "}, mention(cai, "10012", "Cai", 3, spans[1]),
                                        {"type": "text", "text": " 说 1001 与 10012、21001"}], text=text, **how)

            original = record("bob", 1000, [{"type": "text", "text": "Bob 的原话"}], account=bob, native="bob-1")
            quoting = record("quote", 2000, [{"type": "reply", "native_id": "bob-1"},
                                             {"type": "text", "text": "同意这句"}], accept=True)
            shown, q, quoted_by = wire(quoting)
            ctx.check("the quoting turn first shows the quoted words", "Bob 的原话" in shown)
            reply(q, "NO_REPLY")
            o.finished(quoting)

            mentioning = named("mention", 3000, accept=True)
            shown, q, told = wire(mentioning)
            ctx.check("the mentioning turn first shows the number", bool(NUMBER.search(shown)))
            space = o.rows("SELECT d.space FROM entries d JOIN events e ON e.entry_id=d.id WHERE e.id=?", mentioning)[0][0]
            fact = o.op("memory", "edit", told, o.actor, "mention-fact", json.dumps({
                "action": "add", "subject": {"kind": "group", "person": None, "space": space, "visibility": None, "entry": None},
                "fact_key": "mention-fact", "body": "聊到了两个人", "metadata": {"kind": "fact"},
                "evidence": [{"kind": "event", "id": mentioning, "quote": "说 1001 与 10012"}]}, ensure_ascii=False),
                "--admin")["fact"]
            before = o.rows("SELECT source_version FROM memory_evidence WHERE fact=?", fact)
            reply(q, "NO_REPLY")
            o.finished(mentioning)
            ctx.check("the number is searchable before the forget", bool(NUMBER.search(indexed(mentioning)[0][0])))

            # The number moves to Erin. What named it before is still about Bob, whenever it arrived.
            o.op("account", "transfer", bob["assignment"], MOVED, MOVED, "--person", ERIN)
            late = named("late", MOVED + 60000, occurred=MOVED - 10000)
            undated = named("undated", 50, occurred=False)
            newer = named("newer", MOVED + 50000)
            plain = record("plain", MOVED + 70000, [{"type": "text", "text": "一共 1001 元"}])
            ctx.equal("admission attributes each mention by the time it was sent",
                      [stored(e)[1][0]["original"] for e in (mentioning, late, undated, newer)], [BOB, BOB, None, ERIN])
            untouched = [o.rows("SELECT envelope,mentions FROM events WHERE id=?", e) for e in (newer, plain)]

            known = "SELECT account,name FROM qq_social_names WHERE source=? AND name IN('Bob','Cai') ORDER BY name"
            ctx.equal("both people a message mentions are known by the names it calls them",
                      o.rows(known, mentioning), [(bob["account"], "Bob"), (cai["account"], "Cai")])

        # A fixture row stands for a message Yuki sent in this group that mentioned Bob.
        sent = {"group_id": 3076, "message": [{"type": "at", "data": {"qq": "1001"}},
                                              {"type": "text", "data": {"text": " 1001 收到，10012 也在"}}]}
        with closing(sqlite3.connect(o.svc.data / "core.sqlite")) as db:
            db.execute("INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)"
                       " VALUES(?,'sent-fixture','external','send',?,'confirmed','{}')", (told, json.dumps(sent)))
            db.execute("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,observed_at)"
                       " SELECT bot_stage,entry_id,'sent-1',?,'sent-fixture',raw_actor,?,50000 FROM events WHERE id=?",
                       (told, json.dumps(sent, ensure_ascii=False), mentioning))
            db.commit()

        with o.svc.running():
            forgotten = o.op("privacy", "forget", "forget-bob-mentions", BOB)
            ctx.equal("the forgotten person's own message is erased", stored(original)[0], {})
            ctx.equal("the other person's messages stay", o.rows(
                "SELECT count(*) FROM events e WHERE id IN(?,?,?,?) AND envelope!='{}' AND raw_actor=?"
                " AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)",
                quoting, mentioning, late, undated, o.actor), [(4,)])
            for name, event in (("mention", mentioning), ("late mention", late), ("undated mention", undated)):
                frame, rows = stored(event)
                ctx.equal(f"the {name} loses the number and keeps every near number", frame["text"], clean)
                ctx.equal(f"the {name} keeps its text segments in step with its text",
                          [s["text"] for s in frame["segments"] if s["type"] == "text"],
                          ["😸", " 和 ", f" 说 {MARKER} 与 10012、21001"])
                person, other = [s for s in frame["segments"] if s["type"] == "mention"]
                ctx.equal(f"the {name} segment names nobody", (person.get("account"), person["native"], person["label"]),
                          (None, MARKER, MARKER))
                ctx.equal(f"the {name} beside it is still the other person",
                          (other["account"], other["native"], other["label"]), (cai["account"], "10012", "Cai"))
                parts = [f"[提及{MARKER}]", "[提及10012]"]
                ctx.equal(f"the {name} spans still cover their own words",
                          [frame["text"][s["span"]["start"]:s["span"]["end"]] for s in (person, other)], parts)
                ctx.equal(f"the {name} column agrees with the segments",
                          [(r["native"], r["account"], frame["text"][r["text_start"]:r["text_end"]]) for r in rows],
                          [(MARKER, None, parts[0]), ("10012", cai["account"], parts[1])])
            ctx.equal("only the forgotten person is no longer known by a name from that message",
                      o.rows(known, mentioning), [(cai["account"], "Cai")])
            ctx.equal("a mention of the number's next holder, and a number in a message that mentions nobody, stay",
                      [o.rows("SELECT envelope,mentions FROM events WHERE id=?", e) for e in (newer, plain)], untouched)
            ctx.equal("the search index is rebuilt from the kept message", indexed(mentioning), [(clean,)])
            quote, after = o.rows("SELECT quote,source_version FROM memory_evidence WHERE fact=?", fact)[0]
            ctx.equal("a fact's quote of the message follows it", quote, f"说 {MARKER} 与 10012")
            ctx.check("the quote is bound to the message as it is now", after != before[0][0])
            ctx.equal("Yuki's own message keeps its words without the number",
                      json.loads(o.rows("SELECT body FROM social_outbound WHERE child='sent-fixture'")[0][0]),
                      {"group_id": 3076, "message": [{"type": "at", "data": {"qq": MARKER}},
                                                     {"type": "text", "data": {"text": f" {MARKER} 收到，10012 也在"}}]})
            ctx.equal("the requests that showed the quote or the number are cleaned",
                      [requests(quoted_by), requests(told)], [[("{}",)], [("{}",)]])

            kept = o.rows("SELECT id,envelope,mentions FROM events ORDER BY id")
            ctx.equal("the platform delivering the message again finds the same event",
                      o.op("ingress", "record", frames["mention"])["event"], mentioning)
            ctx.equal("repeating the forget returns the same receipt",
                      o.op("privacy", "forget", "forget-bob-mentions", BOB)["watermark"], forgotten["watermark"])
            o.svc.command("operator", "privacy", "forget", "forget-bob-again", BOB, accepted=False)
            ctx.equal("redelivery and a repeated forget change nothing further",
                      o.rows("SELECT id,envelope,mentions FROM events ORDER BY id"), kept)

            asked = record("later", MOVED + 80000, [{"type": "text", "text": "后来呢"}], accept=True)
            shown, q, _ = wire(asked)
            ctx.check("a later turn is shown the kept message with the marker",
                      f"说 {MARKER} 与 10012、21001" in shown and f"提及:{MARKER}," in shown)
            ctx.check("a later turn is shown Yuki's message with the marker", f"@{MARKER} {MARKER} 收到，10012 也在" in shown)
            # The group's other messages are in the history too, these two with a number that is not Bob's.
            others = "\\n".join(line for line in shown.split("\\n")
                               if not line.startswith(("#%d" % newer, "#%d" % plain)))
            ctx.check("a later turn is shown neither the number nor the quoted words",
                      not NUMBER.search(others) and "Bob 的原话" not in shown and "同意这句" in shown)
            reply(q, "NO_REPLY")
            o.finished(asked)
    return {"watermark": forgotten["watermark"], "rewritten": [mentioning, late, undated], "kept": [newer, plain]}
