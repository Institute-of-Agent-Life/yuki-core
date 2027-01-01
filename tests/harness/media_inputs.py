"""What a turn sees of files and attachments that change, run out or are asked for by several at once, on the real
owner. Telegram, its second bot, the plugins and every model are stand-ins."""

import gzip
import json
import os
import signal
import time

from tests.harness.compact import call, reply
from tests.harness.drawing import inline, picture, shown
from tests.harness.sticker_previews import change, digest, give, held, kept, lottie, taken, view

STALE = "tests/integration/test_stale_observed_media_e2e.py::test_changed_view_source_is_withheld_not_fatal"
STICKERS = "tests/integration/test_telegram_sticker_inputs.py::"
SHARED = "tests/unit/test_shared_inbound_media.py::"
OWNERS = "tests/integration/test_media_cache_owner_regressions.py::"
FROZEN = "tests/integration/test_shared_frozen_media_dispatch.py::"
ROUNDS = "tests/integration/test_tool_media_long_loop_e2e.py::test_a_round_of_new_images_is_seen_before_it_is_replaced"
WITHHELD, NOT_CARRIED = "原图像不再随请求发送", "这条观察的图像未随本次请求发送"
FRAMES = 8


def notes(body, words=WITHHELD):
    """The observations that say why their picture is not here."""
    return [part["text"] for message in body["messages"] if isinstance(message["content"], list)
            for part in message["content"] if words in str(part.get("text", ""))]


def fresh(stage, telegram, name, still=None):
    """An animated sticker from somebody whose minute of descriptions is over."""
    change(stage, "UPDATE sticker_description_limits SET at=at-120000")
    return give(telegram, name, still)


def ended(stage):
    stage.close()
    return stage.http.wires.empty()


def files(ctx, stage, telegram):
    """A file Yuki looked at, and what becomes of it before the turn ends."""
    path, first, second = stage.studio.file("/workspace/looked-at.png"), picture((10, 200, 10)), picture((250, 10, 10))
    looks = {"path": "looked-at.png", "question": "看清画面"}
    for case, reason in (("cleanup", "FileNotFoundError"), ("replace", "version_conflict"), ("unchanged", None),
                         ("sent_then_cleanup", "FileNotFoundError")):
        path.write_bytes(first)
        paid, sent = stage.paid(vision=False), len(telegram.sent())
        telegram.ask("看一下这个文件再收拾")
        stage.studio.call("view_file", looks, f"view-{case}")
        ctx.equal(f"{case}: the file is shown when it is looked at", shown(stage.studio.body, f"view-{case}"), [first])
        if case == "sent_then_cleanup":
            stage.studio.call("send", {"text": "看完了"}, f"say-{case}")
        if case == "replace":
            path.write_bytes(second)
        elif case != "unchanged":
            path.unlink()
        if case == "replace":
            stage.studio.call("view_file", looks, f"again-{case}")
        else:
            stage.studio.call("read_chat", {}, f"read-{case}")
        body = stage.studio.body
        if reason is None:
            what = "a file that did not change stays in the turn's requests"
            ctx.equal(what, (shown(body, f"view-{case}"), notes(body)), ([first], []))
        else:
            what = f"{case}: a file that changed since it was looked at leaves the requests, with the reason in its place"
            ctx.equal(what, (shown(body, f"view-{case}"), len(notes(body)), f"（{reason}）" in notes(body)[0]),
                      ([], 1, True))
        proofs = [what]
        if case == "replace":
            proofs.append("a file looked at again is shown as it is now, under the new look")
            ctx.equal(proofs[-1], (shown(body, f"again-{case}"), inline(body)), ([second], [second]))
        ends = f"{case}: the turn ends after one request for each step and says nothing twice"
        steps = 4 if case == "sent_then_cleanup" else 3
        quiet = ended(stage)
        ctx.equal(ends, (quiet, stage.paid(vision=False) - paid, len([part for part in telegram.sent()[sent:]
                                                                     if part["part"].get("text") == "看完了"])),
                  (True, steps, int(case == "sent_then_cleanup")))
        ctx.witness(f"{STALE}[{case}-chat_completions]", *proofs, ends)
    path.unlink(missing_ok=True)


def rounds(ctx, stage, telegram):
    """What the model has not seen yet comes before what it has, when there is not room for both."""
    shots = {n: picture((n * 10, 77, 200 - n)) for n in range(1, 23)}
    numbers = {digest(data): n for n, data in shots.items()}
    for n, data in shots.items():
        stage.studio.file(f"/workspace/shot-{n}.png").write_bytes(data)

    def carried():
        return [numbers[digest(data)] for data in inline(stage.studio.body)]

    telegram.ask("看图")
    seen = [carried()]
    for steps in (range(1, 5), range(5, 11), range(11, 13), range(13, 23)):
        reply(stage.studio.answer, calls=[call(f"shot-{n}", "view_file", {"path": f"shot-{n}.png", "question": "画面"})
                                          for n in steps])
        stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
        seen.append(carried())
    ended(stage)
    room = "the pictures of a round are all seen before any of them makes room, and the newest stay when they do not fit"
    ctx.equal(room, seen, [[], [1, 2, 3, 4], [*range(5, 11)], [*range(5, 13)], [*range(15, 23)]])
    ctx.witness(f"{ROUNDS}[chat_completions]", room)
    for n in shots:
        stage.studio.file(f"/workspace/shot-{n}.png").unlink()


def stickers(ctx, stage, telegram, vision):
    """What Yuki is told of an animated sticker, with and without its still picture."""
    o, looks, still = stage.o, len(vision), picture((61, 62, 63))
    look = {"attachment": 0, "question": "看一下贴纸"}
    event, data = fresh(stage, telegram, "told", still)
    native = telegram.native
    taken(stage, event)
    public = "a collected sticker is the file in the collection and in the store, and nothing to be delivered"
    ctx.equal(public, (kept(stage, data), o.rows("SELECT state,digest FROM media_sources WHERE event=?", event),
                       o.rows("SELECT count(*) FROM media_versions WHERE digest=?", digest(data))),
              (True, [("cached", digest(data))], [(0,)]))
    ctx.witness(SHARED + "test_collection_publishes_shared_cache_without_delivery_artifact", public)
    telegram.ask("看看这个表情")
    said = stage.studio.call("view_file", {"event_id": event, **look}, "told-sticker")
    said = said.get("data", said)
    told = "looking at it shows its still picture, and says so, what it stands for and which file it is"
    ctx.equal(told, (shown(stage.studio.body, "told-sticker"), said["format"], said["preview"], said["summary"],
                     said["sha256"]), ([still], "TGS", "platform_static_thumbnail", "笑", digest(data)))
    once = "its file and its still picture were each fetched once, the file is as it was, and no vision model was asked"
    ctx.equal(once, (telegram.read("told"), telegram.read("still-told"), held(stage, data), len(vision)),
              (1, 1, [True], looks))
    ctx.witness(STICKERS + "test_tgs_current_uses_shared_real_preview_and_keeps_original_cache[attachment_tools0]",
                told, once)

    # The turn goes on: the platform gives the sticker another still picture.
    (telegram.folder / "originals" / "still-told-new").write_bytes(picture((63, 61, 62)))
    telegram.say([{"type": "media", "kind": "file", "reference": "told",
                   "sticker": {"summary": "笑", "preview": "still-told-new"}}], edits=native)
    stage.studio.call("read_chat", {}, "after-told-edit")
    body = stage.studio.body
    ended(stage)
    left = "a picture of a message that was edited since leaves the requests, with the reason in its place"
    ctx.equal(left, (shown(body, "told-sticker"), len(notes(body)), "（attachment_source_changed）" in "".join(notes(body))),
              ([], 1, True))

    event, _ = fresh(stage, telegram, "answered", still)
    native = telegram.native
    taken(stage, event)
    answer = telegram.say([{"type": "text", "text": "这个"}, {"type": "reply", "native_id": native}])
    said, pictures = view(stage, telegram, answer, "look-at-answered")
    quoted = "a sticker in the message one answers is shown by its still picture, both fetched once from that message"
    ctx.equal(quoted, (pictures, "platform_static_thumbnail" in said, telegram.read("answered"),
                       telegram.read("still-answered"), o.rows(
                           "SELECT h.source FROM media_handles h WHERE h.event=? AND h.slot=0", answer)),
              ([still], True, 1, 1, [(event,)]))
    looked = told, left
    ctx.witness(STICKERS + "test_reply_tgs_preview_retains_reply_source_and_media_owner[attachment_tools0]", quoted)

    def facts(args, identity):
        telegram.ask("看看这个文件")
        said = stage.studio.call("view_file", {**args, "question": "看这张贴纸"}, identity)
        pictures = shown(stage.studio.body, identity)
        ended(stage)
        said = said.get("data", said)
        return said, (said.get("mode"), said.get("status"), said.get("format"), said.get("sha256"), pictures)

    data = lottie()
    unseen = ("sticker_metadata", "preview_unavailable", "TGS", digest(data), [])
    (telegram.folder / "originals" / "plain-animation").write_bytes(data)
    event = telegram.say([{"type": "media", "kind": "file", "reference": "plain-animation", "sticker": {"summary": "开心"}}])
    taken(stage, event)
    said, found = facts({"event_id": event, "attachment": 0}, "look-without-still-picture")
    alone = "an animated sticker without a still picture is told by its facts, not as a file that cannot be read"
    ctx.equal(alone, (found, said["summary"]), (unseen, "开心"))
    ctx.witness(STICKERS + "test_tgs_without_thumbnail_keeps_native_facts_without_document_failure[attachment_tools0]",
                alone)
    event = telegram.say([{"type": "media", "kind": "image", "reference": "plain-animation"}])
    _, found = facts({"event_id": event, "attachment": 0}, "look-at-mislabelled")
    label = "an animation a platform calls a picture is kept byte for byte and told by its facts"
    ctx.equal(label, (found, o.rows("SELECT digest FROM media_sources WHERE event=?", event), held(stage, data),
                      len(vision)), (unseen, [(digest(data),)], [True], looks))
    ctx.witness(STICKERS + "test_original_tgs_bytes_survive_image_label_without_platform_metadata[attachment_tools0]",
                label)
    stage.studio.file("/workspace/original.tgs").write_bytes(data)
    said, found = facts({"path": "original.tgs"}, "look-at-animation-file")
    size = json.loads(gzip.decompress(data))
    for published, args in ((False, None), (True, {"artifact_id": said["artifact_id"]})):
        if args:
            said, found = facts(args, "look-at-animation-version")
        name = f"an animation {'kept as a version' if published else 'in the workspace'} is told by its facts and size"
        ctx.equal(name, (found, said["width"], said["height"], len(vision)), (unseen, size["w"], size["h"], looks))
        ctx.witness(STICKERS + "test_workspace_tgs_returns_real_metadata_without_decoder_or_model"
                    f"[attachment_tools0-{published}]", name)
    return looked


def moving(ctx, stage, telegram, vision):
    """A GIF, whatever it is called, is a picture."""
    frame = bytes.fromhex("21f904000a000000" "2c00000000010001000002024401" "00")
    data = b"GIF89a" + bytes.fromhex("0100010080" "0000" "ff0000" "0000ff") + frame * 2 + b";"
    looks = len(vision)
    (telegram.folder / "originals" / "called-video").write_bytes(data)
    event = telegram.say([{"type": "media", "kind": "video", "reference": "called-video"}])
    _, pictures = view(stage, telegram, event, "look-at-moving")
    stage.studio.file("/workspace/wrong.mp4").write_bytes(data)
    telegram.ask("看这张动画")
    stage.studio.call("view_file", {"path": "wrong.mp4", "question": "看这张动画"}, "look-at-moving-file")
    copied = shown(stage.studio.body, "look-at-moving-file")
    ended(stage)
    same = "a GIF a platform calls a video, or a file name does, is shown as the picture it is and fetched once"
    ctx.equal(same, (pictures, copied, held(stage, data), telegram.read("called-video"), len(vision)),
              ([data], [data], [True], 1, looks))
    ctx.witness(STICKERS + "test_telegram_gif_animation_reuses_bytes_for_current_cache_history_and_workspace"
                "[attachment_tools0-metadata0]", same)


def raw(ctx, stage, telegram):
    """Compressed files are kept as they are, whole or broken, and a cleanup leaves one that is arriving alone."""
    o = stage.o
    whole = gzip.compress(b"plain original log\n" * 65536, mtime=0)
    files = {"cut-gzip": gzip.compress(b"actual original")[:12],
             "bad-gzip": b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\x07" + b"x" * 8, "whole-gzip": whole}
    for name, data in files.items():
        (telegram.folder / "originals" / name).write_bytes(data)
        event = telegram.say([{"type": "media", "kind": "file", "reference": name}])
        look = {"event_id": event, "attachment": 0, "question": "看看"}
        telegram.ask("看看这个文件")
        told = [stage.studio.call("view_file", look, f"look-{number}-at-{name}") for number in range(2)]
        ended(stage)
        kept_whole = f"{name}: a compressed file is kept byte for byte and named by its own digest, and fetched once"
        ctx.equal(kept_whole, ([(one["sha256"], one["mime"]) for one in told], telegram.read(name),
                               o.rows("SELECT size,bytes FROM media_objects WHERE digest=?", digest(data))),
                  ([(digest(data), "application/octet-stream")] * 2, 1, [(len(data), data)]))
        node = {"cut-gzip": "test_incomplete_or_bad_gzip_does_not_gate_raw_original_storage[attachment_tools0]",
                "bad-gzip": "test_incomplete_or_bad_gzip_does_not_gate_raw_original_storage[attachment_tools1]",
                "whole-gzip": "test_compressed_original_cache_does_not_require_semantic_decompression[attachment_tools0]"}
        ctx.witness(OWNERS + node[name], kept_whole)

    data = picture((61, 7, 88)) + bytes(100_000)  # several pages
    (telegram.folder / "originals" / "slow-photo").write_bytes(data)
    hold = telegram.folder / "hold-rest-slow-photo"
    hold.touch()
    event = telegram.say([{"type": "media", "kind": "image", "reference": "slow-photo"}])
    telegram.ask("看看这张大图")
    reply(stage.studio.answer, calls=[call("look-while-arriving", "view_file",
                                           {"event_id": event, "attachment": 0, "question": "画面"})])
    o.until((telegram.folder / "begun-slow-photo").exists)
    o.op("media", "gc")
    hold.unlink()
    stage.studio.body, stage.studio.answer = o.wire(stage.http)
    pictures = shown(stage.studio.body, "look-while-arriving")
    ended(stage)
    arrives = "an original that is arriving while the store is cleaned arrives whole, from one download"
    ctx.equal(arrives, (pictures, held(stage, data), telegram.read("slow-photo")), ([data], [True], 1))
    ctx.witness(OWNERS + "test_cleanup_keeps_actual_stream_owner_even_when_staging_mtime_is_old", arrives)


def unindexed(ctx, stage, telegram):
    """The Host no longer has a sticker's place in its message when the original arrives."""
    hold = telegram.folder / "hold-unindexed"
    hold.touch()
    event, data = fresh(stage, telegram, "unindexed")
    stage.o.until(lambda: telegram.read("unindexed"))
    change(stage, "DELETE FROM media_sources WHERE event=?", event)
    hold.unlink()
    time.sleep(1.5)
    lost = "a sticker whose place in its message is gone when its original arrives is not collected"
    ctx.equal(lost, (kept(stage, data), held(stage, data), telegram.read("unindexed")), (False, [False], 1))
    ctx.witness(SHARED + "test_collection_rechecks_original_source_after_download_wait[unindex]", lost)


def together(ctx, stage, telegram):
    """The collection and a turn want the same original while it is on its way."""
    data, hold = picture((90, 14, 41)), telegram.folder / "hold-wanted"
    (telegram.folder / "originals" / "wanted").write_bytes(data)
    hold.touch()
    event = telegram.say([{"type": "media", "kind": "image", "reference": "wanted", "sticker": {"summary": "要"}}])
    stage.o.until(lambda: telegram.read("wanted"))
    telegram.ask("看看这个表情")
    reply(stage.studio.answer, calls=[call("look-while-fetched", "view_file",
                                           {"event_id": event, "attachment": 0, "question": "画面"})])
    time.sleep(1)
    waits = "a turn that looks at an original on its way waits for it"
    ctx.equal(waits, (stage.http.wires.empty(), telegram.read("wanted")), (True, 1))
    hold.unlink()
    stage.studio.body, stage.studio.answer = stage.o.wire(stage.http)
    pictures = shown(stage.studio.body, "look-while-fetched")
    ended(stage)
    ctx.equal("who collects an original and who looks at it at the same time share one download",
              (pictures, taken(stage, event)[0], kept(stage, data), telegram.read("wanted")),
              ([data], "collected", True, 1))

    data = picture((14, 41, 90))
    (telegram.folder / "originals" / "twice-sent").write_bytes(data)
    events = [telegram.say([{"type": "media", "kind": "image", "reference": "twice-sent"}]) for _ in range(2)]
    looks = [view(stage, telegram, event, f"look-at-sent-{n}")[1] for n, event in enumerate(events)]
    each = "the same file sent again in another message is an original of its own, fetched for that message"
    ctx.equal(each, (looks, telegram.read("twice-sent")), ([[data], [data]], 2))
    ctx.witness(SHARED + "test_same_locator_in_new_message_does_not_share_original", each)

    busy = telegram.folder / "full-late-edit"
    busy.touch()
    event, data = fresh(stage, telegram, "late-edit")
    native = telegram.native
    time.sleep(0.5)
    telegram.say([{"type": "text", "text": "换成文字"}], edits=native)
    busy.unlink()
    time.sleep(2)
    never = "a sticker edited away before its original was asked for is never fetched and not collected"
    ctx.equal(never, (telegram.read("late-edit"), kept(stage, data), held(stage, data), stage.o.rows(
        "SELECT state FROM sticker_sources WHERE event=?", event)), (0, False, [False], [("erased",)]))
    ctx.witness(SHARED + "test_stale_collection_does_not_download_an_edited_source", never)


def outlasting(ctx, stage, telegram):
    """An original's time ends while a turn that looked at it goes on."""
    data = picture((120, 41, 14))
    (telegram.folder / "originals" / "outlasted").write_bytes(data)
    event = telegram.say([{"type": "media", "kind": "image", "reference": "outlasted"}])
    look = {"event_id": event, "attachment": 0, "question": "画面"}
    telegram.ask("看看这张图，之后还要接着用")
    stage.studio.call("view_file", look, "look-outlasted")
    named = "a picture is shown with the number of its message, to look at it again by"
    ctx.equal(named, (shown(stage.studio.body, "look-outlasted"),
                      len(notes(stage.studio.body, f"；event_id={event}，attachment=0；"))), ([data], 1))
    change(stage, "UPDATE media_sources SET expires=1 WHERE event=?", event)
    stage.o.op("media", "gc")
    stage.studio.call("read_chat", {}, "after-its-time")
    stays = "a turn keeps the picture it looked at when the original's time ends"
    ctx.equal(stays, (shown(stage.studio.body, "look-outlasted"), notes(stage.studio.body), held(stage, data),
                      stage.o.rows("SELECT state FROM media_sources WHERE event=?", event)),
              ([data], [], [True], [("expired",)]))
    again = stage.studio.call("view_file", look, "look-too-late")
    over = "looking at it again then says it has expired, and it was fetched once"
    ctx.equal(over, ('"expired"' in json.dumps(again), shown(stage.studio.body, "look-too-late"),
                     shown(stage.studio.body, "look-outlasted"), telegram.read("outlasted")), (True, [], [data], 1))
    ended(stage)
    stage.o.op("media", "gc")
    ctx.equal("when the turn is over nothing holds the picture", held(stage, data), [False])
    ctx.witness(FROZEN + "test_archived_work_pixels_survive_raw_cache_expiry", stays, over)


def forgotten(ctx, stage, event, data):
    """Who a picture is from is forgotten while the model looks at it. Nothing can be asked by them afterwards."""
    o = stage.o
    reply(stage.studio.answer, calls=[call("look-before-forgetting", "view_file",
                                           {"event_id": event, "attachment": 0, "question": "看一下"})])
    body, answer = o.wire(stage.http)
    (execution, author), = o.rows("SELECT x.id,x.original_actor FROM executions x WHERE x.source=?", stage.studio.event)
    asked = "SELECT count(*) FROM model_requests WHERE activation='main:'||?"
    before = o.rows(asked, execution)
    o.op("privacy", "forget", "author-of-a-picture", author)
    reply(answer, calls=[call("after-forgetting", "read_chat", {})])
    time.sleep(1)
    gone = "once who a picture is from is forgotten, no request carries it, and the model is not asked again"
    ctx.equal(gone, (shown(body, "look-before-forgetting"), stage.http.wires.empty(), o.rows(asked, execution) == before,
                     o.rows("SELECT count(*) FROM media_reads WHERE execution=? AND digest IS NOT NULL", execution)),
              ([data], True, True, [(0,)]))
    ctx.witness(FROZEN + "test_real_person_forget_still_revokes_selected_pixels", gone)


def stopped(ctx, stage, telegram, other):
    """Two turns want an original on its way, and the one that asked the platform for it is stopped. What came is kept
    for the other only while that one may read it."""
    o = stage.o

    def two(name, data):
        """The picture's event, the first turn and the second, which both look at it while it is on its way."""
        (telegram.folder / "originals" / name).write_bytes(data)
        (telegram.folder / f"hold-{name}").touch()
        event = telegram.say([{"type": "media", "kind": "image", "reference": name}])
        look = {"event_id": event, "attachment": 0, "question": "画面"}
        first = telegram.ask("看看这张图")
        reply(stage.studio.answer, calls=[call("look-first", "view_file", look)])
        o.until(lambda: telegram.read(name))
        stage.studio.event = other.say([{"type": "text", "text": "看看那边的图"}], accept=True)
        stage.studio.body, stage.studio.answer = o.wire(stage.http)
        reply(stage.studio.answer, calls=[call("look-second", "view_file", look)])
        time.sleep(1)
        return event, first, stage.studio.execution()

    def stop(bot, execution):
        bot.say([{"type": "text", "text": "/ai stop"}], accept=True)
        o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND cancelled", execution))

    data = picture((7, 77, 177))
    _, first, _ = two("stopped", data)
    waits = "a second turn that wants an original on its way asks nobody for it"
    ctx.equal(waits, (stage.http.wires.empty(), telegram.read("stopped")), (True, 1))
    stop(telegram, first)
    (telegram.folder / "hold-stopped").unlink()
    stage.studio.body, stage.studio.answer = o.wire(stage.http)
    shared = "stopping the turn that began the download leaves it to the other, which is shown the picture it brought"
    ctx.equal(shared, (shown(stage.studio.body, "look-second"), telegram.read("stopped")), ([data], 1))
    ended(stage)
    ctx.witness(SHARED + "test_consumer_cancel_does_not_cancel_other_original_reader", waits, shared)

    for name, data in (("both-stopped", picture((8, 78, 178))), ("forgotten-on-its-way", picture((9, 79, 179)))):
        event, first, second = two(name, data)
        if name == "both-stopped":
            stop(telegram, first)
            stop(other, second)
        else:
            o.op("privacy", "erase", name, o.actor, json.dumps([event]), name="erase a message two turns wait for")
        (telegram.folder / f"hold-{name}").unlink()
        seen, until = [], time.monotonic() + 12
        while o.rows("SELECT 1 FROM executions WHERE id IN(?,?) AND state IN('pending','running') AND NOT cancelled",
                     first, second) and time.monotonic() < until:
            if stage.http.wires.empty():
                time.sleep(0.05)
                continue
            body, answer = o.wire(stage.http)
            seen += [data in inline(body)]
            reply(answer, "好的")
        time.sleep(1.5)
        ctx.equal(f"an original no waiting turn may read is not kept and shown to none: {name}",
                  (held(stage, data), any(seen), telegram.read(name),
                   o.rows("SELECT count(*) FROM media_sources WHERE event=? AND state='cached'", event)),
                  ([False], False, 1, [(0,)]))


def receivers(ctx, stage, telegram, other, told):
    """A sticker belongs to the bot that received it. Ends with that bot's gateway gone, and with nobody to answer."""
    o, still = stage.o, picture((5, 105, 55))
    event, data = fresh(stage, telegram, "of-one-bot", still)
    taken(stage, event)
    _, pictures = view(stage, telegram, event, "look-with-two-bots")
    mine = "with another bot online a sticker's still picture is fetched once, from the bot that received it"
    ctx.equal(mine, (pictures, telegram.read("still-of-one-bot"), (other.folder / "read.log").exists()),
              ([still], 1, False))
    change(stage, "UPDATE media_sources SET expires=1 WHERE event=?", event)
    o.op("media", "gc")
    said, pictures = view(stage, telegram, event, "look-when-over")
    over = "once its time is over it is told as expired, and neither bot is asked again"
    ctx.equal(over, ('"expired"' in said, pictures, telegram.read("of-one-bot"), telegram.read("still-of-one-bot"),
                     (other.folder / "read.log").exists()), (True, [], 1, 1, False))
    ctx.witness(STICKERS + "test_tgs_history_preview_uses_original_presence_and_original_ttl[attachment_tools0]",
                *told, mine, over)

    (telegram.folder / "full-still-of-gone-bot").touch()  # nothing gets its still picture while the bot is there
    event, data = fresh(stage, telegram, "of-gone-bot", still)
    o.until(lambda: o.rows("SELECT 1 FROM sticker_sources WHERE event=? AND state='collected'", event))
    photo = picture((15, 105, 95))
    (telegram.folder / "originals" / "from-elsewhere").write_bytes(photo)
    shared = telegram.say([{"type": "media", "kind": "image", "reference": "from-elsewhere"}])

    def beside(event, identity):
        """A turn in the other bot's chat with the same person."""
        stage.studio.event = other.say([{"type": "text", "text": "看看那边的图"}], accept=True)
        stage.studio.body, stage.studio.answer = o.wire(stage.http)
        said = stage.studio.call("view_file", {"event_id": event, "attachment": 0, "question": "看一下"}, identity)
        pictures = shown(stage.studio.body, identity)
        ended(stage)
        return json.dumps(said, ensure_ascii=False), pictures

    across = "a picture from one conversation is shown in a turn of another, by its number"
    ctx.equal(across, (beside(shared, "look-from-elsewhere")[1], telegram.read("from-elsewhere"),
                       o.rows("SELECT count(DISTINCT entry_id) FROM events WHERE id IN(?,?)", shared, stage.studio.event)),
              ([photo], 1, [(2,)]))
    ctx.witness("tests/integration/test_shared_frozen_media_dispatch.py::"
                "test_cross_conversation_attachment_reaches_main_model", across)
    os.kill(int((telegram.folder / "pid").read_text()), signal.SIGKILL)
    o.until(lambda: not o.rows("SELECT 1 FROM host_installations WHERE plugin='telegram-stand-in' AND online"))
    said, pictures = beside(event, "look-by-other-bot")
    gone = "the still picture of a sticker whose bot is offline is unavailable, and no other bot is asked for it"
    ctx.equal(gone, ("resource_unavailable" in said, pictures, telegram.read("still-of-gone-bot"),
                     (other.folder / "read.log").exists()), (True, [], 0, False))
    ctx.witness(STICKERS + "test_cached_tgs_preview_cannot_switch_to_another_live_bot[attachment_tools0]", gone)
    stage.studio.event = other.say([{"type": "text", "text": "再看看那张图"}], accept=True)
    stage.studio.body, stage.studio.answer = o.wire(stage.http)
    forgotten(ctx, stage, shared, photo)
