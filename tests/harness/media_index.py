"""What a turn is told of the files of its message and of the message it answers, on the real owner. The gateway is a
stand-in that says what the real Telegram plugin says; that it does is proven by the plugin's own tests."""

import json

from tests.harness.drawing import inline
from tests.harness.media_inputs import ended

INDEX = "tests/integration/test_inbound_media_index.py::"
MARK = "[本轮附件索引]\n"
ROOT = "/inputs/media-cache/v1"


def said(body):
    """Everything the model is told but the system prompt, in order."""
    for message in body["messages"]:
        if message["role"] != "system":
            content = message.get("content") or ""
            yield from [content] if isinstance(content, str) else [part.get("text") or "" for part in content]


def listed(body):
    current = next(text for text in reversed(list(said(body))) if MARK in text)
    return json.JSONDecoder().raw_decode(current.rsplit(MARK, 1)[1])[0]


def turn(stage, telegram, segments, **beside):
    stage.studio.event = telegram.say(segments, accept=True, **beside)
    stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
    return stage.studio.event, stage.studio.body


def entry(stage, event):
    return stage.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]


def told(ctx, stage, telegram):
    """Every kind of file, alone, under a caption and in the message one answers."""
    kinds = {"document": ("file", "actual-report.csv", "text/csv"), "photo": ("image", "actual-media.bin", "video/webm"),
             "video": ("video", "actual-media.bin", "video/webm"),
             "sticker": ("file", "actual-media.bin", "application/x-tgsticker")}
    for field, (kind, name, mime) in kinds.items():
        for mode in ("empty", "caption", "reply"):
            private = f"private-platform-{field}-{mode}"
            hold = telegram.folder / ("hold-" + private)
            (telegram.folder / "originals" / private).write_bytes(b"\x1f\x8b not to be read")
            hold.touch()  # a sticker is fetched for the collection meanwhile
            segments = [{"type": "text", "text": "先聊一下今天的午饭"}] if mode == "caption" else []
            segments.append({"type": "media", "kind": kind, "reference": private,
                             **({"sticker": {}} if field == "sticker" else {})})
            facts = {"files": [{"segment": len(segments) - 1, "name": name, "mime_type": mime, "file_size": 23,
                                "is_sticker": field == "sticker"}]}
            source, body = turn(stage, telegram, segments, **facts)
            if mode == "reply":
                ended(stage)
                _, body = turn(stage, telegram, [{"type": "text", "text": "这是引用的附件"},
                                                 {"type": "reply", "native_id": telegram.native}],
                               quoted={"text": "", "media": [{"slot": 0, "kind": kind, "reference": private}]})
            case = f"{field}-{mode}"
            words = f"{case}: a turn is told of the file by its event, number, name, type, size and place, once"
            ctx.equal(words, listed(body), [{
                "source": "reply" if mode == "reply" else "current", "event_id": source, "attachment": 0, "kind": kind,
                "filename": name, "mime_type": mime, "file_size": 23, "is_sticker": field == "sticker",
                "cache_status": "uncached", "cache_directory": f"{ROOT}/{entry(stage, source)}/{source}/"}])
            material = "\n".join(said(body))
            shape = f"{case}: neither the platform's name of the file nor a picture is in the request"
            ctx.equal(shape, (private in json.dumps(body), inline(body)), (False, []))
            stored = f"{case}: the index is the turn's alone and after what was said, and the turn is one request"
            ctx.equal(stored, (
                "本轮附件索引" in stage.o.rows("SELECT envelope FROM events WHERE id=?", source)[0][0],
                mode != "caption" or material.index("今天的午饭") < material.index("本轮附件索引"), ended(stage)),
                (False, True, True))
            hold.unlink()
            ctx.witness(f"{INDEX}test_native_telegram_file_index_survives_current_input_composition[{case}]",
                        words, shape, stored)


def observed(ctx, stage, telegram):
    """An answer to a message that was never stored: its file is read by the answer's own event."""
    o, originals = stage.o, telegram.folder / "originals"
    for name, data in (("current-native-id", b"CURRENT original file"),
                       ("observed-native-id", b"OBSERVED reply original file"),
                       ("new-observed-id", b"NEW observed reply original file")):
        (originals / name).write_bytes(data)

    def quoted(reference, name):
        return {"text": "这段原文此前没有入账", "author": "10002",
                "media": [{"slot": 0, "kind": "file", "reference": reference, "name": name, "is_sticker": False}]}

    text, reply = {"type": "text", "text": "查看引用里这份文件"}, {"type": "reply", "native_id": "10002:999"}
    before = o.rows("SELECT count(*) FROM events")[0][0]
    event, body = turn(stage, telegram, [text, {"type": "media", "kind": "file", "reference": "current-native-id"}, reply],
                       files=[{"segment": 1, "name": "current.txt", "is_sticker": False}],
                       quoted=quoted("observed-native-id", "observed.txt"))
    native, frame, paid = telegram.native, telegram.frame, stage.paid(vision=False)
    index = listed(body)
    both = "the file of a quoted message that was never stored comes after the message's own, by the message's event"
    ctx.equal(both, [(one["source"], one.get("origin"), one["event_id"], one["attachment"], one["filename"])
                     for one in index],
              [("current", None, event, 0, "current.txt"), ("reply", "reply_observed", event, 1, "observed.txt")])
    alone = "no message is made up for it, and the model is told neither the platform's name of the file nor its bytes"
    ctx.equal(alone, (o.rows("SELECT count(*) FROM events")[0][0] - before,
                      o.rows("SELECT state,target FROM event_reply_links WHERE event=?", event),
                      "observed-native-id" in json.dumps(body), inline(body)), (1, [("external", None)], False, []))
    early = "the turn is asked before any original is read"
    ctx.equal(early, (telegram.read("current-native-id"), telegram.read("observed-native-id")), (0, 0))
    ended(stage)

    def look(attachment, identity, **by):
        telegram.ask("看看那份文件")
        found = stage.studio.call("view_file", {**(by or {"event_id": event, "attachment": attachment}),
                                                "question": "读取引用文件"}, identity)
        ended(stage)
        return json.dumps(found, ensure_ascii=False)

    looks = [look(1, f"explicit-observed-reply-{n}") for n in range(2)]
    digest, = o.rows("SELECT digest FROM media_sources WHERE event=? AND slot=1", event)[0]
    once = "the quoted file is read when the model asks for it, and once"
    ctx.equal(once, (["OBSERVED reply original file" in one for one in looks], telegram.read("observed-native-id")),
              ([True, True], 1))
    path = f"{ROOT}/{entry(stage, event)}/{event}/1-{digest}.bin"
    ctx.equal("the path the index gives a kept file by reads that file",
              ("OBSERVED reply original file" in look(1, "by-its-path", path=path), telegram.read("observed-native-id")),
              (True, 1))
    paid = stage.paid(vision=False)
    again = "the same message delivered again is the same event and asks the model nothing"
    ctx.equal(again, (telegram.hand(frame), stage.paid(vision=False) - paid), (event, 0))
    telegram.say([text, reply], edits=native, quoted=quoted("new-observed-id", "new.txt"))
    edited = "an edit without the message's own file, quoting another one, leaves that one, unread, as the first"
    ctx.equal(edited, (o.rows("SELECT h.slot,s.state,s.origin FROM media_handles h JOIN media_sources s ON s.event=h.source "
                              "AND s.slot=h.source_slot WHERE h.event=?", event),
                       stage.paid(vision=False) - paid), ([(0, "unprepared", "new-observed-id")], 0))
    new = "the file quoted since the edit is the one that is read, once"
    ctx.equal(new, ("NEW observed reply original file" in look(0, "explicit-edited-observed-reply"),
                    telegram.read("new-observed-id")), (True, 1))
    ctx.witness(f"{INDEX}test_unknown_reply_is_observed_with_current_event_without_inventing_history[False]",
                both, alone, early, once, again, edited, new)
