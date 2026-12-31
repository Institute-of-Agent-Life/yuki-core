"""Actual group ingress and paid model tools; nobody is attributed from a display label."""

import hashlib, json
from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder


def provenance(owner, call_id, number):
    """A fact as the operator reads it under the execution whose latest call has this ID."""
    execution = owner.rows("SELECT execution FROM model_tool_intents WHERE call_id=? ORDER BY rowid DESC LIMIT 1", call_id)[0][0]
    fact = owner.rows("SELECT id FROM memory_facts WHERE number=?", number)[0][0]
    return owner.op("memory", "read", execution, owner.actor, "--fact", fact)["items"][0]


def run(ctx):
    o = Owner(ctx, "group-attr", 53)
    path = ctx.root / "fixtures/memory/v4-group-attribution.json"
    oracle = json.loads(path.read_bytes())
    calls = []
    people = {o.actor: "1001"}

    def invoke(name, args, tag, expected="confirmed"):
        nonlocal q
        reply(q, calls=[call(tag, name, args)])
        wire, q = o.wire(model)
        receipt = outcome.receipt(json.loads(
            next(m["content"] for m in wire["messages"] if m.get("tool_call_id") == tag)
        ))
        ctx.equal(
            tag + " " + str(receipt["result"].get("error", "")),
            receipt["state"],
            expected,
        )
        calls.append((tag, expected))
        return receipt

    def finish(e):
        reply(q, "NO_REPLY")
        o.finished(e)

    def send(text, mentions=(), group="3001", speaker=None):
        o.seq += 1
        args = {
            "source": "attribution-" + str(o.seq),
            "account": (speaker or o.user)["account"],
            "bot_stage": o.bot["assignment"],
            "reply_bot": "100",
            "kind": "message",
            "occurred": o.seq * 100,
            "observed": o.seq * 100,
            "segments": [{"type": "text", "text": text}]
            + [
                {"type": "mention", "label": "同名成员", "account": a["account"]}
                for a in mentions
            ],
        }
        if group:
            args["space"] = group
        return o.op(
            "ingress", "record", json.dumps(args, ensure_ascii=False), "--accept"
        )["event"]

    def read(n, tag):
        """The model reads fact n. Its row leaves the provenance out, as upstream's does, so that comes from the
        operator's read under the same execution."""
        (shown,) = invoke("search_memory", {"fact_id": n}, tag)["result"]["memories"]
        return provenance(o, tag, shown["fact_id"])

    def state():
        return [
            o.rows("SELECT number,revision,status FROM memory_facts ORDER BY number"),
            o.rows(
                "SELECT (SELECT count(*) FROM memory_evidence),(SELECT count(*) FROM memory_versions),(SELECT count(*) FROM memory_attributions)"
            ),
        ]

    def snapshot(fid):
        who, space, status, scope, body, authority = o.rows(
            "SELECT f.person,f.space,s.status,f.kind,v.body,a.authority FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision JOIN memory_attributions a ON a.fact=f.id WHERE f.number=?",
            fid,
        )[0]
        es = o.rows(
            "SELECT e.author,e.quote,e.attribution FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE f.number=? ORDER BY e.quote",
            fid,
        )
        return {
            "subject": people[who],
            "group": space,
            "status": status,
            "scope": scope,
            "content": body,
            "authority": authority,
            "evidence": [
                {"author": people[x], "quote": y, "authority": z} for x, y, z in es
            ],
        }

    with Recorder() as model:
        o.config(model, "root_tool_calls=24\n")
        cfg = o.svc.data / "yuki.toml"
        cfg.write_text(cfg.read_text().replace("root_slots=8", "root_slots=24"))
        with o.svc.running():
            participants = []
            for ix in [2, 3]:
                person = "00000000-0000-4000-8000-00000000045" + str(ix)
                people[person] = "200" + str(ix)
                o.op("person", "create", person)
                a = o.op(
                    "account",
                    "open",
                    "qq",
                    "compact",
                    "20" + str(ix),
                    1,
                    "--person",
                    person,
                    "--start",
                    1,
                )
                participants.append(a)
                evt = send("present " + str(ix), speaker=a)
                _, q = o.wire(model)
                finish(evt)
            b, c = participants
            member_oracle = (ctx.root / "fixtures/memory/v4-selected-member.json").read_bytes()
            original = json.loads(member_oracle)
            ctx.equal("pinned v4 resolver selected each original Person in order",
                      [original["first"], original["second"]], original["original_human_persons"])
            ctx.equal("pinned v4 resolver rejects a speaker alias and another event's member",
                      [original["speaker_as_mention"], original["another_event"]], [None, None])
            first, second = [p for p in people if p != o.actor]
            evt = send("两位参加者谈摄影", [b, c])
            space = outcome.space(o, evt)
            # Contract 41 names the member by person_id and the group by space_id.
            selected = {"person_id": first}
            arguments = {"content": "喜欢摄影", "target": selected, "group": space}
            member_wire, q = o.wire(model)
            model_input = json.dumps(member_wire["messages"], ensure_ascii=False)
            ctx.check("both original person IDs appear in the model input",
                      first in model_input and second in model_input)
            ctx.check("both event-bound accounts appear in the current message",
                      all(participant["account"] in member_wire["messages"][-1]["content"]
                          for participant in (b, c)))
            ctx.write("selected-member-model.json", member_wire["messages"])
            result = invoke("save_memory", arguments, "selected-original-member")["result"]
            chosen = snapshot(result["fact_id"])
            ctx.equal("exact first member is selected from two original people",
                      [chosen["subject"], chosen["authority"], chosen["evidence"][0]["author"]],
                      [people[first], "third_party", people[o.actor]])
            other = invoke("save_memory", dict(arguments, target={"person_id": second}),
                           "selected-second-member")["result"]
            chosen_second = snapshot(other["fact_id"])
            ctx.equal("second original person remains selectable", chosen_second["subject"], people[second])
            unchanged = state()
            denials = {}
            # Naming the speaker with the group is the speaker's own group memory under
            # contract 41, so v4's speaker-as-member denial has no call left to refuse.
            for label, invalid in [
                ("unknown-member-id", dict(arguments, target={"person_id": "00000000-0000-4000-8000-00000000ffff"})),
                ("wrong-member-scope", {"content": "喜欢摄影", "target": selected}),
            ]:
                denied = invoke("save_memory", invalid, label, "failed")
                denials[label] = denied["result"]["error"]
            ctx.equal("invalid member requests did not write", state(), unchanged)
            finish(evt)
            evt = send("发言人只提及另一位成员", [c])
            _, q = o.wire(model)
            denied = invoke("save_memory", arguments, "member-from-previous-event", "failed")
            denials["prior-event"] = denied["result"]["error"]
            ctx.equal("previous event grants no member write", state(), unchanged)
            finish(evt)
            ctx.write("selected-group-member.json", {
                "selected": [chosen, chosen_second], "denials": denials,
                "source_commit": original["source_commit"], "oracle_sha256": hashlib.sha256(member_oracle).hexdigest(),
            })
            independent = send("Independent group only", group="5001")
            _, q = o.wire(model)
            ctrl = invoke(
                "save_memory",
                {
                    "content": "Independent group only",
                    "target": {"person_id": o.actor},
                    "group": outcome.space(o, independent),
                    "user_requested": True,
                },
                "prior-independent",
            )["result"]["fact_id"]
            ctrl_before = snapshot(ctrl)
            finish(independent)
            origin = send("我喜欢摄影")
            _, q = o.wire(model)
            create = {"content": "喜欢摄影", "target": {"person_id": o.actor}, "group": space}
            inferred = invoke("save_memory", dict(create, user_requested=False), "group-inferred")["result"]
            automatic = read(inferred["fact_id"], "read-group-inferred")
            ctx.equal("unrequested group remark stays automatic",
                      [automatic["authority"], automatic["source_type"]], ["self_report", "automatic"])
            create["user_requested"] = True
            old = invoke("save_memory", create, "group-original")["result"]
            n = old["fact_id"]
            projection = {"created": snapshot(n)}
            ctx.equal(
                "paid original has explicit provenance",
                read(n, "explicit-read")["authority"],
                "explicit",
            )
            finish(origin)
            # Contract 41 has no reassign: a misattributed fact is invalidated and saved again,
            # so v4's reassign transitions have no call left to make.
            words = "江环是@鬼頭桃菜，你记错了"
            evt = send(words, [b])
            _, q = o.wire(model)
            direct = dict(
                create,
                target={"person_id": first},
                content="江环是鬼頭桃菜",
                quote=words,
            )
            before = state()
            invoke(
                "save_memory",
                dict(direct, quote="fake quote"),
                "forged-quote",
                "failed",
            )
            ctx.equal(
                "forged third party evidence refused before creation", state(), before
            )
            other = invoke("save_memory", direct, "direct-third-party")["result"]
            projection["direct"] = snapshot(other["fact_id"])
            # Admission keeps a QQ group under its one spelling, the receiving Bot's key, a bare value
            # included; the v4 oracle names the same group by its number.
            ctx.equal(
                "original explicit and third-party provenance reproduced exactly",
                projection,
                {
                    key: dict(
                        oracle["projection"][key],
                        group=json.dumps(["qq", "compact", oracle["projection"][key]["group"]], separators=(",", ":")),
                    )
                    for key in projection
                },
            )
            direct_exec = o.rows("SELECT id FROM executions WHERE source=?", evt)[0][0]
            ctx.equal(
                "later same-group model used the original source",
                o.rows(
                    "SELECT count(*) FROM main_dependencies WHERE execution=? AND event=?",
                    direct_exec,
                    origin,
                ),
                [(1,)],
            )
            finish(evt)
            event = send("最近喜欢读书。请记住我周末看小说。", group=None)
            _, q = o.wire(model)
            saved = invoke("save_memory", {
                "content": "最近喜欢读书", "target": {"person_id": o.actor},
            }, "personal-auto")["result"]["fact_id"]
            automatic = read(saved, "read-personal-auto")
            ctx.equal("omitted request is a self report",
                      [automatic["authority"], automatic["source_type"]], ["self_report", "automatic"])
            invoke("edit_memory", {"action": "correct", "fact_id": saved,
                   "content": "周末看小说", "user_requested": True}, "requested-correction")
            requested = read(saved, "read-correction")
            ctx.equal("an explicit owner correction is retained",
                      [requested["authority"], requested["source_type"]], ["explicit", "explicit"])
            invoke("edit_memory", {"action": "invalidate", "fact_id": saved,
                   "user_requested": False}, "invalidate-basis")
            ctx.equal("invalidation leaves the correction provenance alone",
                      o.rows("SELECT a.authority FROM memory_attributions a JOIN memory_facts f ON a.fact=f.id WHERE f.number=?", saved),
                      [("explicit",)])
            finish(event)
            kept = state()
        with o.svc.running():
            ctx.equal("no duplicated group attribution after recovery", state(), kept)
            o.op(
                "privacy",
                "erase",
                "forget-group-attribution",
                o.actor,
                json.dumps([origin]),
            )
            ctx.equal(
                "source erasure clears the original content",
                o.rows(
                    "SELECT count(*) FROM memory_versions v JOIN memory_facts f ON f.id=v.fact WHERE f.number=? AND v.body IS NOT NULL",
                    n,
                ),
                [(0,)],
            )
            ctx.equal(
                "derived third-party fact is scrubbed with the private source used by its execution",
                o.rows(
                    "SELECT status FROM memory_facts WHERE number=?", other["fact_id"]
                ),
                [("erased",)],
            )
            ctx.equal(
                "earlier independent group fact survives", snapshot(ctrl), ctrl_before
            )
    return {
        "oracle_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "source_commit": oracle["source_commit"],
        "projection": projection,
        "cases": calls,
        "withdrawal_scrubbed_both": True,
    }
