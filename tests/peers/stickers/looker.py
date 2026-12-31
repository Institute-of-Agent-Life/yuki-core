"""A stand-in for a plugin that looks at pictures: its one tool passes a question on to the Host's `vision.analyze`.

It asks about the message it was called for, or about the event named in the tool's arguments."""

import json
import os
import queue
import sys
import threading

sys.path.insert(0, sys.argv[1])
from yuki_plugin_sdk.connection import Binding, Peer, encode, read_frame  # noqa: E402
from yuki_plugin_sdk.host import Calls  # noqa: E402

mutex, waiting, numbers = threading.RLock(), {}, iter(range(100, 1 << 30))


def send(frame):
    with mutex:
        sys.stdout.buffer.write(encode(frame))
        sys.stdout.buffer.flush()


def ask(method, params):
    with mutex:
        identity = next(numbers)
        answer = waiting[identity] = queue.Queue()
        send(rpc.request(identity, method, params))
    return answer.get(timeout=30)


def look(params):
    args = params["arguments"]
    origin = {"event": args["event"]} if "event" in args else {"handle": params["handle"]}
    asked = {"origin": origin, **({"question": args["question"]} if "question" in args else {})}
    answers = []

    def one():
        said = ask("vision.analyze", asked)
        answers.append(said.get("result") or {"denied": said["error"]["code"]})
    threads = [threading.Thread(target=one) for _ in range(args.get("times", 1))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {"ok": True, "data": {"answers": answers}}


def serve(frame):
    params = frame["params"]
    if frame["method"] == "forget.request":
        result = {"key": params["key"], "watermark": params["watermark"], "proof": "looker-keeps-nothing"}
    else:
        result = look(params)
    send({"jsonrpc": "2.0", "id": frame["id"], "result": result})


binding = Binding.from_json(json.loads(os.environ["YUKI_PLUGIN_BINDING"]))
peer = Peer(binding)
send(peer.request(1, binding.offer()))
if not (raw := read_frame(sys.stdin.buffer)):
    sys.exit(3)
peer.receive(raw)
rpc = Calls(json.loads(raw)["result"])
while (raw := read_frame(sys.stdin.buffer)) is not None:
    frame = json.loads(raw)
    if frame.get("method"):
        rpc.receive(frame)
        if "id" in frame:
            threading.Thread(target=serve, args=(frame,), daemon=True).start()
    else:
        rpc.receive(frame)
        waiting.pop(frame["id"]).put(frame)
