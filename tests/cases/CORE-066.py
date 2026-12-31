"""Physical, loopback Main requests for the 0181 soft trigger and tool observation window."""
import base64
import hashlib
import json
import runpy

from tests.harness import compact_nodes, wake_facts
from tests.harness.compact import Owner, approx, call, reply, sha
from tests.peers.chat.recorder import Recorder


def maintenance(ctx, expected):
    owner = Owner(ctx, "compact-" + expected, 63)
    trigger = 1 if expected == "neither" else 90000
    with Recorder() as model:
        owner.config(model, f"compact_trigger_tokens={trigger}\n", binding=False)
        with owner.svc.running():
            if expected != "E":
                seed = owner.human("approved public source before this activation")
                _, q = owner.wire(model)
                reply(q, "ok")
                owner.finished(seed)
            event = owner.human("protected current activation input")
            first, q = owner.wire(model)
            supplied = expected != "missing"
            message = {"role": "assistant", "content": None,
                       "tool_calls": [call("paired", "read_chat", {"query": "look here"})]}
            response = {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
            if supplied:
                response["usage"] = {"prompt_tokens": 92000, "completion_tokens": 40}
            q.put((response, 0))
            wire, q = owner.wire(model)
            if expected in ("P", "E"):
                instruction = "[Host 会话上下文压缩要求]" if expected == "P" else "[Host 上下文压缩要求]"
                ctx.check(expected + " is the only planned purchase",
                          instruction in wire["messages"][-1]["content"])
                if expected == "P":
                    ctx.check("public cut cannot include this trigger or the private result",
                              "protected current activation input" not in str(wire["messages"])
                              and "look here" not in str(wire["messages"]))
                reply(q, "published checkpoint " + expected)
                wire, q = owner.wire(model)
                ctx.check(expected + " checkpoint reaches the next normal Main",
                          "published checkpoint " + expected in str(wire["messages"]))
            receipts = [m for m in wire["messages"] if m.get("tool_call_id") == "paired"]
            ctx.equal(expected + " retains exactly the original paired receipt", len(receipts), 1)
            ctx.check(expected + " retains the current input", "protected current activation input" in str(wire["messages"]))
            reply(q, "")
            owner.finished(event)
            jobs = owner.rows("SELECT (SELECT count(*) FROM compact_jobs),(SELECT count(*) FROM exec_compacts)")
            ctx.equal(expected + " creates no second maintenance request", jobs, [(int(expected == "P"), int(expected == "E"))])
            ctx.equal(expected + " does not replay the original effect",
                      owner.rows("SELECT count(*) FROM model_tool_intents WHERE call_id='paired'"), [(1,)])
            ctx.write("next-main-" + expected + ".json", wire)
            return {"first_estimate": approx(first), "threshold": trigger,
                    "usage": 92000 if supplied else None, "jobs": jobs, "next_main": sha(wire)}


def media_window(ctx):
    # Reuse the installed Host fixture used to prove read_result's real upload and handle checks.
    fixture = runpy.run_path(str(ctx.root / "tests/cases/CORE-063.py"))
    png, images, results = (fixture[name] for name in ("PNG", "images", "results"))
    owner = Owner(ctx, "carried", 63)
    peer = fixture["Manager"](owner, ctx.working / "media-peer")
    with Recorder() as model:
        owner.config(model, "vision_input=true\nvision_max_frames_per_turn=2\nresult_page_budget=600\n", binding=False)
        with (owner.svc.data / "yuki.toml").open("a", encoding="utf-8") as cfg:
            cfg.write(peer.config(ctx, ["computer_action"], grants='["tool.call","forget.owner","media.publish"]'))
        with owner.svc.running():
            owner.until(lambda: (peer.folder / "ready.json").is_file())
            event = owner.human("截图，随后反复读取同一个结果")
            _, q = owner.wire(model)
            reply(q, calls=[call("shot", "computer", {"action": "screenshot"})])
            frame = peer.take()
            uploaded = peer.rpc("media.publish", {
                "handle": frame["params"]["handle"], "key": "screen", "filename": "screen.png",
                "mime": "image/png", "kind": "image", "size": len(png), "digest": hashlib.sha256(png).hexdigest(),
                "offset": 0, "bytes": base64.b64encode(png).decode()})["result"]
            peer.answer(frame, {"images": [{"artifact_id": uploaded["artifact_id"], "version": uploaded["version"]}],
                                "windows": ["茶单窗口 " + str(n) for n in range(80)]})
            wire, q = owner.wire(model)
            handle = results(wire, {"shot"})[0]["shot"]["read_more"]["handle"]
            prefix = wire["messages"]
            ctx.equal("the original image is sent", len(images(wire)), 1)
            counts = []
            for i, expected in enumerate([2, 1, 2], 1):
                reply(q, calls=[call("r" + str(i), "read_result", {"handle": handle})])
                wire, q = owner.wire(model)
                counts.append(len(images(wire)))
                ctx.equal("whole group carried at read " + str(i), counts[-1], expected)
                ctx.equal("paid tools stay paired " + str(i), results(wire, {"shot", "r1", "r2", "r3"})[1],
                          ["shot"] + ["r" + str(j) for j in range(1, i + 1)])
                if i != 2:
                    ctx.equal("unchanged actual prefix " + str(i), wire["messages"][:len(prefix)], prefix)
                else:
                    ctx.equal("the two omitted groups have explicit reread hints",
                              str(wire["messages"]).count("这条观察的图像未随本次请求发送"), 2)
                prefix = wire["messages"]
            reply(q, "")
            owner.finished(event)
            return {"images_after_read": counts, "final_wire": sha(wire)}


def run(ctx):
    measured = {key: maintenance(ctx, key) for key in ("P", "E", "neither", "missing")}
    ctx.write("capacity-estimator.json", measured)
    ctx.write("next-main-prefix.json", media_window(ctx))
    ctx.write("compact-round-scenes.json", compact_nodes.scenes(ctx))
    wake_facts.scenes(ctx, runpy.run_path(str(ctx.root / "tests/cases/CORE-063.py"))["Manager"])
    ctx.write("compact-p-first.json", measured)
