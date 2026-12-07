"""Replay v4 create arguments, as contract 41 save_memory calls, through the recorded model and the native writer."""
import hashlib
import json

from tests.harness import outcome
from tests.harness.compact import Owner, call, reply
from tests.peers.chat.recorder import Recorder

# Contract 41 derives a memory's key and category from its kind, so the v4 cases that reject a
# missing or blank key or category have no call to make.
RETIRED = {"missing-category", "blank-category", "missing-key"}


def save_memory(owner, args):
    """The save_memory call a v4 create became: its content, the speaker as target, its hint."""
    out = {"content": args["new_content"]}
    if "target" in args:
        out["target"] = {"person_id": owner.actor}
    if "visibility" in args:
        out["visibility"] = args["visibility"]
    return out


def run(ctx):
    fixture = (ctx.root / "fixtures/memory/v4-create-arguments.json").read_bytes()
    oracle = json.loads(fixture)
    cases = [case for case in oracle["cases"] if case["case"] not in RETIRED]
    owner = Owner(ctx, "create-arguments", 44)
    results = []
    with Recorder() as model:
        owner.config(model)
        with owner.svc.running():
            for case in cases:
                key = case["case"]
                args = case["arguments"]
                before = owner.rows("SELECT COUNT(*) FROM memory_facts")[0][0]
                event = owner.human("记住我" + args.get("new_content", "喜欢爵士乐"))
                _, queue = owner.wire(model)
                reply(queue, calls=[call(key, "save_memory", save_memory(owner, args))])
                wire, queue = owner.wire(model)
                receipt = json.loads(next(
                    m["content"] for m in wire["messages"] if m.get("tool_call_id") == key
                ))
                after = owner.rows("SELECT COUNT(*) FROM memory_facts")[0][0]
                results.append({"case": key, "receipt": receipt, "before": before, "after": after})
                reply(queue, "done")
                owner.finished(event)
        with owner.svc.running():
            facts = owner.rows("SELECT kind,person,visibility FROM memory_facts ORDER BY number")
            ctx.write("create-arguments-replay.json", {
                "oracle_sha256": hashlib.sha256(fixture).hexdigest(), "results": results, "facts": facts
            })
            for case, row in zip(cases, results, strict=True):
                label = case["case"]
                ctx.equal(label + " fact count follows original", row["after"] - row["before"], case["created"])
                receipt = row["receipt"]
                ctx.equal(label + " outcome", outcome.settled(owner, row["case"], receipt), "confirmed" if case["created"] else "failed")
                if case["created"]:
                    continue
                if "target" in case["arguments"]:
                    ctx.equal(label + " original rejection", receipt["error"], case["reason"])
                else:
                    # The contract requires target, so the call is refused before the writer.
                    ctx.equal(label + " contract 41 rejection", receipt["error"], "tool_input_validation_failed")
            ctx.equal("visibility hints keep both facts with the original Person",
                      facts, [("person", owner.actor, "subject")] * 2)
