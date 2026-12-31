"""An animated sticker as a model sees it, its still picture, and what may happen while its original is on the way.

Used by the platform and description scenes on the real owner; Telegram, the plugin and every model are stand-ins."""

import gzip
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing
from itertools import count
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tests.harness.compact import call, reply
from tests.harness.drawing import inline, picture, shown

PREVIEWS = "tests/integration/test_sticker_preview_cache.py::"
SOURCES = "tests/integration/test_sticker_collection_source.py::"
ACTIVE = "tests/integration/test_sticker_active_collection.py::"
widths = count(100)


def lottie():
    """An animation no other scene has."""
    return gzip.compress(json.dumps({"v": "5", "layers": [], "w": next(widths), "h": 64}).encode(), mtime=0)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def change(stage, statement, *values):
    with closing(sqlite3.connect(stage.studio.data / "core.sqlite", timeout=10)) as db:
        db.execute(statement, values)
        db.commit()


def give(telegram, name, still=None, text=None):
    """An animated sticker with this still picture; returns its event and its bytes."""
    data = lottie()
    (telegram.folder / "originals" / name).write_bytes(data)
    if still is not None:
        (telegram.folder / "originals" / f"still-{name}").write_bytes(still)
    segments = [{"type": "text", "text": text}] if text else []
    segments.append({"type": "media", "kind": "file", "reference": name,
                     "sticker": {"summary": "笑", "preview": f"still-{name}"}})
    return telegram.say(segments), data


def taken(stage, event):
    """How the collecting ended, once nothing waits to be described either."""
    stage.o.until(lambda: stage.o.rows("SELECT 1 FROM sticker_sources WHERE event=? AND state!='queued'", event))
    stage.o.until(lambda: not stage.o.rows("SELECT 1 FROM sticker_descriptions WHERE state IN('queued','sent','answered')"))
    return stage.o.until(lambda: (rows := stage.o.rows("SELECT state,error FROM sticker_sources WHERE event=? "
                                                       "AND state!='queued'", event)) and rows[0])


def view(stage, telegram, event, identity):
    """One turn that looks at the event's attachment: what it was told, and the pictures it was shown."""
    telegram.ask("看看这个表情")
    said = stage.studio.call("view_file", {"event_id": event, "attachment": 0, "question": "画面"}, identity)
    pictures = shown(stage.studio.body, identity)
    stage.close()
    return json.dumps(said, ensure_ascii=False), pictures


def held(stage, *data):
    return [bool(stage.o.rows("SELECT 1 FROM media_objects WHERE digest=?", digest(each))) for each in data]


def kept(stage, data):
    folder = stage.studio.workspace / "stickers/telegram/files"
    return folder.exists() and any(path.name.startswith(digest(data)) for path in folder.iterdir())


def lifetimes(ctx, stage, telegram):
    """A still picture lives as long as its original, and is forgotten with it."""
    o, still = stage.o, picture((1, 200, 90))
    event, data = give(telegram, "late", still)
    taken(stage, event)
    ends = time.time_ns() // 1_000_000 + 3_600_000
    change(stage, "UPDATE media_sources SET expires=? WHERE event=?", ends, event)
    _, pictures = view(stage, telegram, event, "late-first-look")
    seen = "a model is shown an animated sticker by its platform's still picture"
    ctx.equal(seen, (pictures, telegram.read("late"), telegram.read("still-late")), ([still], 1, 1))
    same = "looking at the still picture late does not lengthen its original's life"
    ctx.equal(same, o.rows("SELECT expires FROM media_sources WHERE event=?", event), [(ends,)])
    change(stage, "UPDATE media_sources SET expires=1 WHERE event=?", event)
    o.op("media", "gc")
    said, pictures = view(stage, telegram, event, "look-after-expiry")
    over = "an expired sticker loses its original and its still picture together and neither is fetched again"
    ctx.equal(over, (held(stage, data, still), pictures, '"expired"' in said, telegram.read("late"),
                     telegram.read("still-late")), ([False, False], [], True, 1, 1))
    ctx.witness(PREVIEWS + "test_preview_uses_original_cached_at_and_expires_without_redownload[attachment_tools0]",
                seen, same, over)

    still = picture((2, 100, 190))
    event, data = give(telegram, "forgotten", still)
    taken(stage, event)
    _, pictures = view(stage, telegram, event, "look-before-forgetting")
    before = "a sticker's original and still picture are kept while its message is"
    ctx.equal(before, (pictures, held(stage, data, still)), ([still], [True, True]))
    o.op("privacy", "erase", "sticker-still", o.actor, json.dumps([event]), name="erase a sticker's message")
    o.op("media", "gc")
    _, pictures = view(stage, telegram, event, "look-after-forgetting")
    gone = "forgetting a sticker's message removes its original and its still picture, and neither is shown again"
    ctx.equal(gone, (held(stage, data, still), pictures, telegram.read("forgotten"), telegram.read("still-forgotten"),
                     o.rows("SELECT origin,digest FROM sticker_previews WHERE event=?", event)),
              ([False, False], [], 1, 1, [(None, None)]))
    ctx.witness(PREVIEWS + "test_forgetting_source_cleans_original_and_provided_preview[attachment_tools0]",
                before, gone)


def edited(ctx, stage, telegram):
    """An edit that leaves the sticker leaves its original and still picture. Another still picture is another sticker."""
    o = stage.o

    def edit(native, name, still):
        """Another caption, and the sticker with the still picture of this name; returns the edit's event."""
        return telegram.say([{"type": "text", "text": "新增图注"}, {
            "type": "media", "kind": "file", "reference": name, "sticker": {"summary": "笑", "preview": still}}], edits=native)

    def replaced(name, number):
        still = picture((9, 60 + 40 * number, 120))
        (telegram.folder / "originals" / f"still-{name}-{number}").write_bytes(still)
        return still, f"still-{name}-{number}"

    def ends(event):
        return o.rows("SELECT s.expires FROM media_handles h JOIN media_sources s ON s.event=h.source AND "
                      "s.slot=h.source_slot WHERE h.event=? AND h.slot=0", event)[0][0]

    old = picture((9, 120, 60))
    event, data = give(telegram, "recaptioned", old)
    native = telegram.native
    taken(stage, event)
    _, before = view(stage, telegram, event, "look-before-caption")
    expiry = ends(event)
    edit(native, "recaptioned", "still-recaptioned")
    _, after = view(stage, telegram, event, "look-after-caption")
    same = "editing a sticker's caption keeps its original, its still picture and the time they last"
    ctx.equal(same, (before, after, ends(event) == expiry, telegram.read("recaptioned"),
                     telegram.read("still-recaptioned")), ([old], [old], True, 1, 1))
    new, name = replaced("recaptioned", 1)
    taken(stage, edit(native, "recaptioned", name))
    _, after = view(stage, telegram, event, "look-after-thumbnail")
    other = "a sticker edited to another still picture is fetched anew and shown by that one"
    ctx.equal(other, (after, telegram.read("recaptioned"), telegram.read("still-recaptioned"), telegram.read(name)),
              ([new], 2, 1, 1))

    # One look has ended and another of the same step has not when the sticker is edited again.
    beside = picture((77, 8, 8))
    (telegram.folder / "originals" / "beside").write_bytes(beside)
    slow = telegram.say([{"type": "media", "kind": "image", "reference": "beside"}])
    hold = telegram.folder / "hold-beside"
    hold.touch()
    execution = telegram.ask("一起看这两张")
    look = {"attachment": 0, "question": "画面"}
    reply(stage.studio.answer, calls=[call("look-replaced", "view_file", {"event_id": event, **look}),
                                      call("look-beside", "view_file", {"event_id": slow, **look})])
    o.until(lambda: o.rows("SELECT 1 FROM media_reads WHERE execution=?", execution))
    o.until(lambda: telegram.read("beside"))
    _, name = replaced("recaptioned", 2)
    edit(native, "recaptioned", name)
    hold.unlink()
    stage.studio.body, stage.studio.answer = o.wire(stage.http)
    withheld = "a picture that an edit replaced after it was looked at does not reach the model"
    ctx.equal(withheld, (shown(stage.studio.body, "look-replaced"), shown(stage.studio.body, "look-beside")),
              ([], [beside]))
    stage.close()
    o.op("media", "gc")
    stays = "the still picture from before the edit is kept as long as it was to be"
    ctx.equal(stays, held(stage, old), [True])
    ctx.witness(PREVIEWS + "test_native_caption_edit_reuses_preview_but_thumbnail_edit_replaces_pixels",
                same, other, withheld, stays)

    old = picture((9, 121, 61))
    event, data = give(telegram, "outlived", old)
    native = telegram.native
    taken(stage, event)
    expiry = time.time_ns() // 1_000_000 + 3_600_000
    change(stage, "UPDATE media_sources SET expires=? WHERE event=?", expiry, event)
    _, before = view(stage, telegram, event, "look-at-old-still")
    new, name = replaced("outlived", 3)
    taken(stage, edit(native, "outlived", name))
    _, after = view(stage, telegram, event, "look-at-new-still")
    renewed = "a new still picture has a new sticker's time and does not lengthen the old one's"
    ctx.equal(renewed, (before, after, ends(event) - expiry > 20 * 3_600_000, o.rows(
        "SELECT expires FROM media_sources WHERE event=?", event)), ([old], [new], True, [(expiry,)]))
    change(stage, "UPDATE media_sources SET expires=1 WHERE event=?", event)
    o.op("media", "gc")
    over = "when the old time is over the old still picture goes, and the original and the new one stay"
    ctx.equal(over, held(stage, data, old, new), [True, False, True])
    ctx.witness(PREVIEWS + "test_thumbnail_replacement_does_not_renew_old_preview_lifetime", renewed, over)
    return same, other


def edited_photo(ctx, stage, telegram):
    """A turn about a photo that is edited before anybody looks at it."""
    old, new = picture((40, 41, 42)), picture((142, 41, 40))
    for name, data in (("photo-before", old), ("photo-after", new)):
        (telegram.folder / "originals" / name).write_bytes(data)
    event = telegram.say([{"type": "media", "kind": "image", "reference": "photo-before"},
                          {"type": "text", "text": "看看"}], accept=True)
    native = telegram.native
    stage.studio.event = event
    stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
    telegram.say([{"type": "media", "kind": "image", "reference": "photo-after"}], edits=native)
    stage.studio.call("view_file", {"event_id": event, "attachment": 0, "question": "画面"}, "look-after-edit")
    pictures = shown(stage.studio.body, "look-after-edit")
    stage.close()
    only = "a turn begun before its photo was edited is shown the new photo, and the old one is never fetched"
    ctx.equal(only, (pictures, telegram.read("photo-before"), telegram.read("photo-after")), ([new], 0, 1))
    ctx.witness("tests/integration/test_media_cache_owner_regressions.py::"
                "test_actual_edit_ignores_old_shared_reuse_candidate", only)


def underway(ctx, stage, telegram):
    """What happens to a message while its sticker's original is still being fetched."""
    o = stage.o
    for what in ("none", "reset", "edit", "forget"):
        name = f"underway-{what}"
        hold = telegram.folder / f"hold-{name}"
        hold.touch()
        event, data = give(telegram, name)
        native = telegram.native
        o.until(lambda: telegram.read(name))
        if what == "reset":
            renewed = telegram.say([{"type": "text", "text": "/ai new"}], accept=True)
            o.until(lambda: o.rows("SELECT 1 FROM main_controls WHERE event=?", renewed))
        elif what == "edit":
            telegram.say([{"type": "text", "text": "sticker removed"}], edits=native)
        elif what == "forget":
            o.op("privacy", "erase", "sticker-underway", o.actor, json.dumps([event]),
                 name="erase a message whose sticker is on the way")
        hold.unlink()
        if what in ("none", "reset"):
            said = f"a sticker is collected from its own message when {'nothing' if what == 'none' else '/ai new'} came between"
            ctx.equal(said, (taken(stage, event), kept(stage, data), o.rows(
                "SELECT state,digest FROM media_sources WHERE event=?", event)),
                      (("collected", None), True, [("cached", digest(data))]))
        else:
            time.sleep(1.5)
            said = f"a sticker whose message was {'edited away' if what == 'edit' else 'forgotten'} on the way is not collected"
            ctx.equal(said, (o.rows("SELECT state,summary FROM sticker_sources WHERE event=?", event),
                             kept(stage, data)), ([("erased", "")], False))
            if what == "forget":
                ctx.check("a gateway asked for a picture is told when its message is forgotten, also before it answered",
                          o.until(lambda: o.rows(
                              "SELECT 1 FROM owner_erasures WHERE owner='telegram-stand-in' AND proof IS NOT NULL "
                              "AND EXISTS(SELECT 1 FROM json_each(sources) WHERE value=?)", event)))
        ctx.witness(SOURCES + f"test_native_sticker_collection_keeps_only_the_actual_original_source[{what}]", said)
        if what in ("edit", "forget"):
            ctx.witness("tests/unit/test_shared_inbound_media.py::test_collection_rechecks_original_source_after_"
                        f"download_wait[{'edit' if what == 'edit' else 'delete'}]", said)


def located(ctx, stage, telegram):
    """The turn and the history say where a collected sticker's tags are, and say it of nothing else."""
    event, data = give(telegram, "located")
    taken(stage, event)
    identity = uuid.uuid5(uuid.NAMESPACE_URL, f"yuki:sticker:telegram:{digest(data)}")
    (telegram.folder / "originals" / "plain-beside").write_bytes(picture((7, 7, 7)))
    plain = telegram.say([{"type": "media", "kind": "image", "reference": "plain-beside"}])
    telegram.ask("刚才的表情在哪")
    page = stage.studio.call("read_chat", {}, "where-is-it")
    stage.close()
    said = json.dumps(page, ensure_ascii=False)
    ctx.equal("history names the index entry of a collected sticker and of no other picture",
              (f"/workspace/stickers/telegram/index/{identity}.json" in said,
               stage.o.rows("SELECT count(*) FROM sticker_sources WHERE event=?", plain)), (True, [(0,)]))


def uploaded(ctx, stage, device):
    """A file is data: the model reads it when it asks to, not before."""
    secret, red = "only-the-original-file-has-this-content", picture((222, 10, 10))
    for is_picture, filename, data in ((False, "notes.txt", secret.encode()), (True, "uploaded-as-file.png", red)):
        query = urlencode({"request_id": str(uuid.uuid4()), "filename": filename, "sha256": digest(data),
                           "size": len(data), "kind": "file"})
        request = Request(f"http://{stage.o.svc.address}/client/v1/uploads?{query}", data=data,
                          headers={"Authorization": "Bearer " + device.token})
        with urlopen(request, timeout=8) as response:
            sent = json.load(response)
        device.ask("文件在这", attachments=[sent.get("data", sent)["media_id"]])
        first, event = stage.studio.body, stage.studio.event
        text = json.dumps(first, ensure_ascii=False)
        named = f"{filename} is named to the model with its event and number, and nothing of it is shown"
        ctx.equal(named, (f"附件0：{filename}" in text, f"#{event}" in text, secret in text, red in inline(first)),
                  (True, True, False, False))
        identity = f"read-{filename.partition('.')[0]}"
        said = stage.studio.call("view_file", {"event_id": event, "attachment": 0, "question": "读取这份原附件"}, identity)
        read = f"{filename} is read once the model asks for it"
        ctx.equal(read, (secret in json.dumps(said, ensure_ascii=False), shown(stage.studio.body, identity)),
                  (not is_picture, [red] if is_picture else []))
        stage.close()
        private = f"the stored message does not hold what is in {filename}"
        ctx.check(private, secret not in stage.o.rows("SELECT envelope FROM events WHERE id=?", event)[0][0])
        ctx.witness(ACTIVE + f"test_main_reads_an_uploaded_file_only_after_its_explicit_tool_call[{is_picture}]",
                    named, read, private)


def described(ctx, gallery, telegram, seen):
    """A description of an animated sticker is bought for its still picture. Returns what `looked` goes on with."""
    stage, shared = gallery.stage, None
    for name, text, node in (("shared", None, "test_cache_inspection_and_optional_caption_share_real_preview"
                                              "[attachment_tools0]"),
                             ("captioned", "贴纸图注", "test_captioned_sticker_cache_and_collection_share_parent_preview")):
        change(stage, "UPDATE sticker_description_limits SET at=at-120000")  # the sender's minute is over
        still = picture((30, len(name), 160))
        event, data = give(telegram, name, still, text)
        _, body, answer = gallery.asked()
        content = body["messages"][1]["content"]
        answer.put(seen(["好笑"]))
        once = f"the {name} animated sticker is described once, by its still picture and as one"
        ctx.equal(once, (gallery.ended(event), len(inline(content)), "静态平台预览" in content[1]["text"],
                         gallery.silent(), gallery.tags(digest(data)), telegram.read(name),
                         telegram.read(f"still-{name}")),
                  (("described", None), 1, True, True, ["好笑", "庆祝"], 1, 1))
        original = f"the collection keeps the {name} animation itself, not its still picture"
        ctx.equal(original, (kept(stage, data), kept(stage, still), held(stage, data)), (True, False, [True]))
        if text is None:
            shared = (name, event, data, still, (PREVIEWS + node, once, original))
            ctx.witness("tests/unit/test_sticker_library.py::test_tgs_real_preview_caption_never_replaces_original",
                        once, original)
        else:
            ctx.witness(PREVIEWS + node, once, original)

    change(stage, "UPDATE sticker_description_limits SET at=at-120000")
    event, data = give(telegram, "stillborn")
    alone = "an animated sticker whose still picture cannot be fetched is collected, and no vision model is asked"
    ctx.equal(alone, (gallery.collected(event), gallery.ended(event), kept(stage, data), gallery.silent()),
              (["collected"], ("failed", "sticker_preview_unavailable"), True, True))
    return shared, (event, data, alone)


def looked(ctx, stage, telegram, shared, stillborn):
    """The model's own look at stickers `described` left, once the chat model reads pictures."""
    o = stage.o
    name, event, data, still, (node, *proofs) = shared
    ends = o.rows("SELECT expires FROM media_sources WHERE event=?", event)
    looks = [view(stage, telegram, event, f"look-{index}")[1] for index in range(2)]
    o.op("media", "gc")
    shares = "looking at a described sticker shows that same still picture and fetches nothing again"
    ctx.equal(shares, (looks, telegram.read(name), telegram.read(f"still-{name}"), held(stage, data, still),
                       o.rows("SELECT expires FROM media_sources WHERE event=?", event) == ends),
              ([[still], [still]], 1, 1, [True, True], True))
    ctx.witness(node, *proofs, shares)
    change(stage, "UPDATE media_objects SET bytes=? WHERE digest=?", bytes(len(still)), digest(still))
    said, pictures = view(stage, telegram, event, "look-at-damaged-still")
    ctx.equal("a kept still picture that is no longer what it was is not shown",
              ("resource_unavailable" in said, pictures), (True, []))
    event, data, alone = stillborn
    said, pictures = view(stage, telegram, event, "look-without-still")
    honest = "looking at it says the picture is unavailable and leaves the original"
    ctx.equal(honest, ("resource_unavailable" in said, pictures, held(stage, data)), (True, [], [True]))
    ctx.witness(PREVIEWS + "test_failed_preview_does_not_fail_original_or_permanent_collection[attachment_tools0]",
                alone, honest)
    ctx.witness("tests/integration/test_telegram_sticker_inputs.py::"
                "test_preview_download_failure_does_not_misclassify_native_tgs[attachment_tools0]", alone, honest)
