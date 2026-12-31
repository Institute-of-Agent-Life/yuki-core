"""A stand-in for the installed Telegram gateway: the frames the real plugin sends and takes, without Telegram.

A message put in frame.json is handed to the Host and its receipt written to handed.json. Originals are the files of
originals/, each fetch is a line of read.log, and one waits while `hold-<its name>` exists, or after its first page
while `hold-rest-<its name>` does. While `full-<its name>`
exists the gateway has no room for it, and while `hold-forget` exists it is busy with a forgetting. Every dispatched part is
logged to sent.jsonl with its bytes' digest. While `lose-pictures` exists a picture's answer is lost, and while
`hold-start` exists the plugin does not start."""

import base64
import hashlib
import json
import os
import queue
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path

folder = Path(sys.argv[1])
sys.path.insert(0, sys.argv[2])
from yuki_plugin_sdk.connection import Binding, Peer, encode, read_frame  # noqa: E402
from yuki_plugin_sdk.host import Calls  # noqa: E402

mutex, waiting, numbers = threading.RLock(), {}, iter(range(100, 1 << 30))


def send(frame):
    with mutex:
        sys.stdout.buffer.write(encode(frame))
        sys.stdout.buffer.flush()


def put(name, value):
    stage = folder / (name + ".part")
    stage.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    stage.replace(folder / name)


def ask(method, params):
    with mutex:
        identity = next(numbers)
        answer = waiting[identity] = queue.Queue()
        send(rpc.request(identity, method, params))
    return answer.get(timeout=10)


@lru_cache(2)
def content(path, _changed):
    data = path.read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def original(params):
    if params["offset"] == 0:
        with mutex, (folder / "read.log").open("a", encoding="utf-8") as log:
            log.write(params["reference"] + "\n")
        while (folder / ("hold-" + params["reference"])).exists():
            time.sleep(0.02)
    elif (folder / ("hold-rest-" + params["reference"])).exists():
        (folder / ("begun-" + params["reference"])).touch()
        while (folder / ("hold-rest-" + params["reference"])).exists():
            time.sleep(0.02)
    path = folder / "originals" / params["reference"]
    data, digest = content(path, path.stat().st_mtime_ns)
    at = params["offset"]
    return {"transfer": params["transfer"], "offset": at, "size": len(data), "sha256": digest,
            "data": base64.b64encode(data[at:at + params["length"]]).decode()}


def plan(args):
    message = args["message"]
    if not args.get("media"):
        return {"parts": [{"text": message["text"]}]}
    part = {"media": args["media"], "kind": message["attachment_kind"], "name": message["name"]}
    if message.get("sticker"):
        part["sticker"] = message["sticker"]
    return {"parts": [part]}


def dispatch(params):
    args, data = params["arguments"], b""
    while args.get("media"):
        page = ask("media.open", {"handle": params["handle"], "offset": len(data), "length": 16384})["result"]
        data += base64.b64decode(page["bytes"])
        if page["done"]:
            break
    with mutex, (folder / "sent.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"route": args["route"], "part": args["part"],
                              "sha256": hashlib.sha256(data).hexdigest() if data else None}, ensure_ascii=False) + "\n")
    if data and (folder / "lose-pictures").exists():
        return {"state": "unknown"}
    return {"state": "confirmed", "locator": f"{args['route']['chat']}:{time.time_ns()}"}


def serve(frame):
    params, answers = frame["params"], {"gateway.media": original, "gateway.dispatch_part": dispatch,
                                        "gateway.plan_send": lambda p: plan(p["arguments"])}
    if frame["method"] == "forget.request":
        while (folder / "hold-forget").exists():
            time.sleep(0.02)
        result = {"key": params["key"], "watermark": params["watermark"], "proof": "telegram-stand-in-keeps-nothing"}
    else:
        if frame["method"] == "gateway.media" and (folder / ("full-" + params["reference"])).exists():
            send({"jsonrpc": "2.0", "id": frame["id"], "error": {"code": -32005, "message": "Telegram gateway busy"}})
            return
        try:
            result = answers[frame["method"]](params)
        except FileNotFoundError:
            send({"jsonrpc": "2.0", "id": frame["id"], "error": {"code": -32000, "message": "Telegram media unavailable"}})
            return
    send({"jsonrpc": "2.0", "id": frame["id"], "result": result})


def inbound():
    while True:
        path = folder / "frame.json"
        if path.exists():
            message = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()
            put("handed.json", ask("gateway.inbound", message))
        time.sleep(0.02)


(folder / "pid").write_text(str(os.getpid()))
while (folder / "hold-start").exists():
    time.sleep(0.02)
binding = Binding.from_json(json.loads(os.environ["YUKI_PLUGIN_BINDING"]))
peer = Peer(binding)
send(peer.request(1, binding.offer()))
if not (raw := read_frame(sys.stdin.buffer)):
    sys.exit(3)
peer.receive(raw)
rpc = Calls(json.loads(raw)["result"])
threading.Thread(target=inbound, daemon=True).start()
while (raw := read_frame(sys.stdin.buffer)) is not None:
    frame = json.loads(raw)
    if frame.get("method"):
        rpc.receive(frame)
        if "id" in frame:
            threading.Thread(target=serve, args=(frame,), daemon=True).start()
    else:
        waiting.pop(frame["id"]).put(frame)
