"""A stand-in for the sticker plugin: the bundled one's private tool, on plain files instead of the Manager.

Like it, a sticker keeps the messages it came in and goes with the last one; one without any is Yuki's own file.
It logs every question to observed.jsonl. While `hold-select` exists in its folder a choice is not answered:
any choice, or once the file has words only one whose goal has such a word."""

import base64
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

folder, inputs = Path(sys.argv[1]), Path(sys.argv[3])
sys.path.insert(0, sys.argv[2])
from yuki_plugin_sdk.connection import Binding, Peer, encode, read_frame  # noqa: E402
from yuki_plugin_sdk.host import Calls  # noqa: E402

mutex = threading.Lock()
catalog = folder / "catalog.json"
arriving = {}


def log(**kwargs):
    with mutex, (folder / "observed.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"pid": os.getpid(), **kwargs}, ensure_ascii=False) + "\n")


def send(frame):
    with mutex:
        sys.stdout.buffer.write(encode(frame))
        sys.stdout.buffer.flush()


def stored():
    return json.loads(catalog.read_text(encoding="utf-8")) if catalog.exists() else {}


KINDS = ((b"\x89PNG", "png", "image/png"), (b"RIFF", "webp", "image/webp"), (b"GIF8", "gif", "image/gif"),
         (b"\x1f\x8b", "tgs", "application/x-tgsticker"), (b"\x1a\x45\xdf\xa3", "webm", "video/webm"))


def collect(args):
    key = args["platform"] + ":" + args["sha256"]
    if args["offset"] == 0:
        arriving[key] = b""
    held = arriving[key]
    if len(held) != args["offset"]:
        raise ValueError("sticker_transfer_failed")
    held += base64.b64decode(args["bytes"])
    arriving[key] = held
    if len(held) == args["size"]:
        if hashlib.sha256(held).hexdigest() != args["sha256"]:
            raise ValueError("sticker_transfer_failed")
        extension, mime = next(((e, m) for magic, e, m in KINDS if held.startswith(magic)), ("png", "image/png"))
        relative = f"stickers/{args['platform']}/files/{args['sha256']}.{extension}"
        (inputs / relative).parent.mkdir(parents=True, exist_ok=True)
        (inputs / relative).write_bytes(held)
        with mutex:
            known = stored()
            known[key] = {"id": "sticker-" + args["sha256"][:12], "path": "/workspace/" + relative,
                          "sha256": args["sha256"], "mime": mime, "sources": [args["source"]],
                          "tags": [args["summary"]] if args["summary"] else []}
            keep(known)
    return {"received": len(held)}


def keep(known):
    whole = folder / "catalog.part"  # a scene that reads the catalog sees it whole
    whole.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
    whole.replace(catalog)


def lookup(args):
    with mutex:
        known = stored()
        item = known.get(args["platform"] + ":" + args["sha256"])
        if item and "sources" in item and args["source"] not in item["sources"]:
            item["sources"].append(args["source"])
            keep(known)
    return {"known": item is not None}


def release(gone):
    """Takes messages away from every sticker, and with its last one the sticker and its file."""
    with mutex:
        known = stored()
        for key, item in list(known.items()):
            if not any(gone(source) for source in item.get("sources", ())):
                continue
            item["sources"] = [source for source in item["sources"] if not gone(source)]
            if not item["sources"]:
                (inputs / item["path"].removeprefix("/workspace/")).unlink(missing_ok=True)
                del known[key]
        keep(known)
    return {}


def held(goal):
    try:
        words = (folder / "hold-select").read_text(encoding="utf-8").split()
    except FileNotFoundError:
        return False
    return not words or any(word in goal for word in words)


def select(args):
    while held(args["goal"]):
        time.sleep(0.02)
    wanted = args["goal"] + " " + args["emotion"]
    shared = args.get("shared") is True  # every catalog, but only what is a picture everywhere
    found = next((item for key, item in sorted(stored().items())
                  if (item["mime"].startswith("image/") if shared else key.startswith(args["platform"] + ":"))
                  and any(tag.strip("[]") in wanted for tag in item["tags"])), None)
    return {"sticker": found}


def answer(args):
    action = args["action"]
    if action == "lookup":
        return lookup(args)
    if action == "release":
        return release(lambda source: source in args["sources"])
    if action == "collect":
        return collect(args)
    if action == "select":
        return select(args)
    if action == "annotate":
        with mutex:
            known = stored()
            item = known.get(args["platform"] + ":" + args["sha256"])
            if item:
                item["tags"] = args["tags"]
                keep(known)
        return {"annotated": item is not None}
    platforms = sorted({key.partition(":")[0] for key in stored()})
    counts = [sum(key.startswith(p + ":") for key in stored()) for p in platforms]
    if action == "status":
        return {"platforms": [{"platform": p, "count": n, "ready": True} for p, n in zip(platforms, counts)]}
    return {"files": sum(counts), "assets": sum(counts), "errors": 0}


def serve(identity, args):
    said = {key: args[key] for key in ("action", "platform", "shared", "sha256", "goal", "summary", "offset",
                                       "description", "tags", "ocr_text", "sources") if key in args}
    log(kind="asked", **said)
    try:
        body = {"ok": True, "data": answer(args)}
    except ValueError as error:
        body = {"ok": False, "error": str(error)}
    log(kind="answered", **said)
    send({"jsonrpc": "2.0", "id": identity, "result": body})


binding = Binding.from_json(json.loads(os.environ["YUKI_PLUGIN_BINDING"]))
peer = Peer(binding)
send(peer.request(1, binding.offer()))
if not (raw := read_frame(sys.stdin.buffer)):
    sys.exit(3)
peer.receive(raw)
calls = Calls(json.loads(raw)["result"])
log(kind="ready")
while (raw := read_frame(sys.stdin.buffer)) is not None:
    frame = json.loads(raw)
    if not frame.get("method"):
        continue
    kind, _, params = calls.receive(frame)
    if frame["method"] == "tool.call" and params["name"] == "sticker_catalog":
        # As the bundled plugin does, a slow question holds up no other.
        threading.Thread(target=serve, args=(frame["id"], params["arguments"]), daemon=True).start()
    elif frame["method"] == "forget.request":
        events = {str(event) for event in params.get("sources", ())}
        release(lambda source: source.partition(":")[0] in events)
        proof = f"stickers-released:{params['key']}:{params['watermark']}"
        send({"jsonrpc": "2.0", "id": frame["id"],
              "result": {"key": params["key"], "watermark": params["watermark"], "proof": proof}})
