"""What a new sticker shows, bought once from the model that reads pictures, on the real owner: the model file's
[vision] connection while the chat model is blind, and the chat model once it sees.

The vision model, the chat model, the sticker plugin, the QQ gateway and the Telegram gateway are local stand-ins."""

import base64
import json
import random
import sqlite3
import struct
import time
import zlib
from contextlib import closing

from tests.harness import sticker_previews
from tests.harness.drawing import GREEN, RED, base, inline, picture
from tests.harness.sticker_platforms import TGS, Telegram
from tests.harness.stickers import QUIET, Stage, sticker
from tests.peers.chat.recorder import Recorder

LIBRARY = "tests/unit/test_sticker_library.py::"
READS = "tests/unit/test_emoji_description_reads.py::"
LIMITS = "tests/integration/test_sticker_vision_admission_e2e.py::"
READ_CAP, PER_SENDER = 16384, 2


def noise(seed, side):
    """A PNG no compressor makes smaller."""
    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + random.Random(seed * 1000 + y).randbytes(side * 3) for y in range(side))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", side, side, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def seen(tags, description="一只猫在笑", ocr="加油"):
    """A vision model's answer."""
    item = {"index": 1, "ocr_text": ocr, "emotion_tags": tags, "usage_scenarios": ["庆祝", *tags]}
    content = json.dumps({"items": [item], "overall_description": description}, ensure_ascii=False)
    return ({"choices": [{"finish_reason": "stop", "message": {"content": content}}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}}, 0)


class Gallery:
    """The stage, and what was bought for each picture."""

    def __init__(self, stage, vision):
        self.stage, self.vision, self.o = stage, vision, stage.o
        self.catalog, self.digests = stage.folder / "catalog.json", {}

    def give(self, name, data, user):
        self.stage.pictures[name] = data
        return self.stage.say([sticker(name, sub_type=1, summary="[原来的]")], QUIET, user=user)

    def collected(self, *events):
        marks = ",".join("?" * len(events))

        def states():
            rows = self.o.rows(f"SELECT state FROM sticker_sources WHERE event IN({marks}) ORDER BY event", *events)
            return len(rows) == len(events) and all(row[0] != "queued" for row in rows) and rows
        states = [row[0] for row in self.o.until(states)]
        self.digests.update(self.o.rows(f"SELECT event,digest FROM media_sources WHERE event IN({marks})", *events))
        return states

    def bought(self, event):
        """What came of its picture's description. A forgotten message is found by the picture it had."""
        rows = (self.o.rows("SELECT state,error FROM sticker_descriptions WHERE event=?", event)
                or self.o.rows("SELECT state,error FROM sticker_descriptions WHERE digest=? AND event IS NULL",
                               self.digests.get(event)))
        return rows[0] if rows else None

    def ended(self, event):
        def over():
            row = self.bought(event)
            return row and row[0] not in ("queued", "sent", "answered") and row
        return self.o.until(over)

    def asked(self):
        path, raw, answer = self.vision.wires.get(timeout=12)
        return path, json.loads(raw), answer

    def silent(self, seconds=1.5):
        time.sleep(seconds)
        return self.vision.wires.empty()

    def tags(self, digest):
        return next((item["tags"] for item in json.loads(self.catalog.read_text(encoding="utf-8")).values()
                     if item["sha256"] == digest), None)

    def kept(self, platform, digest):
        """The collection's tags of a picture for one platform."""
        return json.loads(self.catalog.read_text(encoding="utf-8"))[f"{platform}:{digest}"]["tags"]

    def forget(self, event):
        self.o.op("privacy", "erase", f"sticker-of-{event}", self.o.actor, json.dumps([event]),
                  name="erase a message a sticker came in")

    def edit(self, change):
        items = json.loads(self.catalog.read_text(encoding="utf-8"))
        change(items)
        self.catalog.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

    def digest(self, event):
        return self.o.rows("SELECT digest FROM media_sources WHERE event=?", event)[0][0]


def limited(ctx, gallery):
    """Upstream's limits: two a minute for each sender, one request at a time, and no larger than the read cap."""
    small = [noise(seed, 8) for seed in range(5)]
    large = noise(99, 96)
    ctx.check("the fixture pictures lie on both sides of the read cap",
              max(map(len, small)) < READ_CAP < len(large))
    events = [gallery.give(f"small-{index}", data, 200) for index, data in enumerate(small)]
    events.append(gallery.give("large", large, 201))
    kept = "every sticker is collected, also those that will not be described"
    ctx.equal(kept, gallery.collected(*events), ["collected"] * 6)
    path, body, answer = gallery.asked()
    alone = "a second description is not asked for while one is open"
    ctx.check(alone, gallery.silent())
    content = body["messages"][1]["content"]
    image = base64.b64decode(content[0]["image_url"]["url"].removeprefix("data:image/jpeg;base64,"))
    ctx.equal("a description asks the configured vision model with one picture and its own instruction",
              (path, body["model"], [part["type"] for part in content], image[:3], "共享表情图片" in content[1]["text"],
               gallery.vision.header_shapes[-1]["bearer"]),
              ("/v1/chat/completions", "fixture-vision", ["image_url", "text"], b"\xff\xd8\xff", True, True))
    answer.put(seen(["开心"]))
    _, _, answer = gallery.asked()
    answer.put(seen(["得意"]))
    outcomes = [gallery.ended(event) for event in events]
    bounded = "a sender's stickers beyond the limit and one over the read cap are kept undescribed"
    ctx.equal(bounded, outcomes, [("described", None)] * PER_SENDER + [("skipped", "rate_limited")] * 3
              + [("skipped", "sticker_too_large")])
    later = "a description refused by a limit is not bought later"
    ctx.check(later, gallery.silent())
    ctx.witness(LIMITS + "test_sticker_descriptions_use_vision_limits", kept, alone, bounded, later)
    ctx.equal("what the model saw becomes the sticker's tags, without repeats",
              [gallery.tags(gallery.digest(event)) for event in events[:3]],
              [["开心", "庆祝"], ["得意", "庆祝"], ["[原来的]"]])
    noted = gallery.stage.asked("annotate")[0]
    ctx.equal("the plugin is given the description and the text in the picture",
              (noted["description"], noted["ocr_text"]), ("一只猫在笑", "加油"))
    ctx.equal("a description says nothing in the chat and asks no chat model",
              (gallery.stage.gateway.sent, gallery.stage.paid(vision=False), gallery.stage.http.wires.empty()),
              ([], 0, True))
    ctx.equal("two descriptions are two paid requests", gallery.stage.paid(vision=True), 2)
    return events


def once(ctx, gallery):
    """One picture is bought once, however often and however quickly it comes."""
    red = picture(RED)
    first, second = gallery.give("twin-a", red, 202), gallery.give("twin-b", red, 203)
    gallery.collected(first, second)
    _, _, answer = gallery.asked()
    answer.put(seen(["大笑"]))
    gallery.o.until(lambda: gallery.o.rows("SELECT 1 FROM sticker_descriptions WHERE digest=? AND state='described'",
                                           gallery.digest(first)))
    single = "one picture sent twice at once is described once"
    ctx.equal(single, (gallery.silent(), gallery.o.rows("SELECT count(*) FROM sticker_descriptions WHERE digest=?",
                                                        gallery.digest(first))), (True, [(1,)]))
    ctx.witness(LIBRARY + "test_concurrent_first_create_has_one_optional_caption", single)
    digest = gallery.digest(first)
    gallery.edit(lambda items: next(i for i in items.values() if i["sha256"] == digest).update(tags=["manual_tag"]))
    handed, noted = len(gallery.stage.asked("collect")), len(gallery.stage.asked("annotate"))
    for user in (204, 205):
        gallery.collected(gallery.give(f"again-{user}", red, user))
    repeat = "a known sticker is neither read into the collection again, nor described, nor retagged"
    ctx.equal(repeat, (gallery.silent(), len(gallery.stage.asked("collect")), len(gallery.stage.asked("annotate")),
                       gallery.tags(digest)), (True, handed, noted, ["manual_tag"]))
    ctx.witness(LIBRARY + "test_duplicate_sticker_keeps_first_caption_without_reloading_original", repeat)


def across(ctx, gallery, telegram):
    """A purchase is one of a picture, not of a platform, and it is a paid request like any other."""
    red = picture(RED)
    (telegram.folder / "originals" / "red-too").write_bytes(red)
    event = telegram.say([{"type": "media", "kind": "image", "reference": "red-too", "sticker": {"summary": "😂"}}])
    states = gallery.collected(event)
    gallery.o.until(lambda: gallery.kept("telegram", gallery.digest(event)) != ["😂"])
    ctx.equal("a picture described for one platform is described for the next by the same purchase",
              (states, gallery.kept("telegram", gallery.digest(event)), gallery.silent()),
              (["collected"], ["大笑", "庆祝"], True))
    paid = gallery.o.rows(
        "SELECT r.route_task,t.provider,t.model,t.state,json_extract(t.usage_json,'$.output'),instr(r.request_json,'/9j/') "
        "FROM model_attempts t JOIN model_requests r ON r.id=t.logical JOIN sticker_descriptions d ON d.logical=r.id "
        "WHERE d.digest=?", gallery.digest(event))
    ctx.equal("a description stands in the usage records as one paid request, without the picture",
              [row[:3] + (row[3] in ("response", "paired"),) + row[4:] for row in paid],
              [("vision", "vision", "fixture-vision", True, 3, 0)])


def failing(ctx, gallery):
    """An answer that is no description, or never comes, is paid for once and leaves the sticker as it is."""
    refused = gallery.give("refused", noise(20, 8), 206)
    _, _, answer = gallery.asked()
    answer.put(({"error": {"message": "slow down"}}, 0, 429))
    ctx.equal("a refused description is not asked for again", (gallery.ended(refused), gallery.silent()),
              (("failed", "rate_limited"), True))
    lost = gallery.give("lost", noise(21, 8), 207)
    _, _, answer = gallery.asked()
    answer.put(None)
    ctx.equal("a description whose answer was lost is unknown and not asked for again",
              (gallery.ended(lost), gallery.silent(), gallery.tags(gallery.digest(lost))),
              (("unknown", None), True, ["[原来的]"]))
    slow = gallery.give("slow", noise(22, 8), 211)
    _, _, answer = gallery.asked()
    answer.put(({"error": {"message": "gateway timeout"}}, 0, 504))
    ctx.equal("a description whose gateway stopped waiting may be paid for: it is unknown and not asked for again",
              (gallery.ended(slow), gallery.silent()), (("unknown", None), True))
    torn = gallery.give("torn", noise(23, 8), 220)
    _, _, answer = gallery.asked()
    body, _ = seen(["矛盾"])
    answer.put(({"choices": body["choices"], "error": {"message": "overloaded"}}, 0, 503))
    ctx.equal("a failure that comes with an answer is no plain refusal: it is unknown and not asked for again",
              (gallery.ended(torn), gallery.silent(), gallery.tags(gallery.digest(torn))),
              (("unknown", None), True, ["[原来的]"]))
    deleted = gallery.give("deleted", noise(24, 8), 223)
    gallery.collected(deleted)
    digest = gallery.digest(deleted)
    _, _, answer = gallery.asked()
    gallery.edit(lambda items: items.pop(f"qq:{digest}"))
    answer.put(seen(["白写"]))
    ctx.equal("a description whose sticker was deleted meanwhile is not recorded as written down",
              (gallery.ended(deleted), gallery.silent(), gallery.tags(digest)),
              (("failed", "sticker_metadata_missing"), True, None))
    return lost


def revived(gallery):
    """The plugin ends by itself once and is started again; returns the generation that runs now."""
    o = gallery.o

    def generation():
        rows = o.rows("SELECT generation FROM host_installations WHERE plugin='stickers' AND online")
        return rows and rows[0][0]
    o.until(lambda: not generation())
    o.op("host", "restart", "stickers", name="start the plugin that ended again")
    return o.until(generation)


def interrupted(ctx, gallery):
    """The plugin ends while an original is on its way, and once after it stored one without saying so."""
    o, folder, long, short = gallery.o, gallery.stage.folder, noise(60, 128), noise(61, 8)
    (folder / "quit-part").touch()
    running, = o.rows("SELECT generation FROM host_installations WHERE plugin='stickers' AND online")[0]
    first = gallery.give("cut-short", long, 221)
    again = revived(gallery)
    states = gallery.collected(first)
    whole, = (gallery.stage.studio.workspace / "stickers/qq/files").glob(gallery.digest(first) + ".*")
    ctx.equal("an original whose plugin ended between two parts is handed over whole from its beginning",
              ((folder / "quit-part").exists(), states, whole.read_bytes() == long), (False, ["collected"], True))
    (folder / "quit-last").touch()
    second = gallery.give("unheard", short, 222)
    last = revived(gallery)
    ctx.equal("each time the plugin ended another process of it went on", len({running, again, last}), 3)
    _, _, answer = gallery.asked()
    answer.put(seen(["还在"]))
    ctx.equal("a sticker stored by a plugin that ended before it said so is still described, once",
              ((folder / "quit-last").exists(), gallery.ended(second), gallery.silent(),
               gallery.tags(gallery.digest(second))), (False, ("described", None), True, ["还在", "庆祝"]))


def crowded(ctx, gallery, telegram):
    """A gateway without room has done nothing: it is asked again, for the original and for its still picture."""
    # The Telegram sender is the person who sent the first pictures: their minute is over.
    sticker_previews.change(gallery.stage, "UPDATE sticker_description_limits SET at=at-120000")
    folder, still = telegram.folder, picture((31, 4, 160))
    other, _ = sticker_previews.give(telegram, "let-go")
    gallery.collected(other)
    gallery.ended(other)
    for name in ("full-crowded", "full-still-crowded"):
        (folder / name).touch()
    event, _ = sticker_previews.give(telegram, "crowded", still)
    time.sleep(1.5)
    before = gallery.o.rows("SELECT state FROM sticker_sources WHERE event=?", event)
    (folder / "full-crowded").unlink()
    states = gallery.collected(event)
    waits = gallery.silent(), gallery.bought(event)
    (folder / "hold-forget").touch()
    gallery.forget(other)
    (folder / "full-still-crowded").unlink()
    ctx.equal("a still picture also waits for a gateway that is busy with a forgetting",
              (gallery.silent(5), gallery.bought(event)), (True, ("queued", None)))
    (folder / "hold-forget").unlink()
    _, _, answer = gallery.asked()
    answer.put(seen(["拥挤"]))
    ctx.equal("a sticker and its still picture wait for a gateway that has no room, and nothing is given up",
              (before, states, waits, gallery.ended(event)),
              ([("queued",)], ["collected"], (True, ("queued", None)), ("described", None)))


def elsewhere(ctx, gallery, telegram):
    """The last message with a picture is forgotten while its request is out, and the picture comes from elsewhere."""
    o = gallery.o
    first = gallery.give("elsewhere", noise(43, 8), 219)
    gallery.collected(first)
    digest = gallery.digest(first)
    _, _, answer = gallery.asked()
    logical, = o.rows("SELECT logical FROM sticker_descriptions WHERE digest=?", digest)[0]
    gallery.forget(first)
    (telegram.folder / "originals" / "elsewhere-too").write_bytes(noise(43, 8))
    states = gallery.collected(telegram.say([{"type": "media", "kind": "image", "reference": "elsewhere-too",
                                              "sticker": {"summary": "😂"}}]))
    answer.put(seen(["太迟"]))
    ctx.equal("an answer for a forgotten message is not given to the next one with the same picture",
              (states, gallery.ended(first), gallery.silent(), gallery.kept("telegram", digest)),
              (["collected"], ("skipped", "sticker_source_removed"), True, ["😂"]))
    ctx.equal("a description that is over leads to no message and no conversation",
              o.rows("SELECT m.conversation,x.source,(SELECT count(*) FROM main_dependencies WHERE execution=x.id) "
                     "FROM executions x JOIN main_origins m ON m.ref=x.origin WHERE m.ref=?", logical), [(None, None, 0)])
    second, third = (gallery.give(f"after-{seed}", noise(seed, 8), 219) for seed in (44, 45))
    _, _, answer = gallery.asked()
    answer.put(seen(["又一张"]))
    ctx.equal("forgetting a message does not give its sender another description",
              (gallery.ended(second), gallery.ended(third)), (("described", None), ("skipped", "rate_limited")))


def forgotten(ctx, gallery, telegram):
    """A collected sticker is Yuki's own file. A message that goes takes only what was still to come of it."""
    o = gallery.o

    def left(platform, digest):
        folder = gallery.stage.studio.workspace / f"stickers/{platform}/files"
        return gallery.catalog.read_bytes(), {path.name: path.read_bytes() for path in folder.iterdir()
                                              if path.name.startswith(digest)}

    late = gallery.give("late-answer", noise(41, 8), 214)
    gallery.collected(late)
    digest = gallery.digest(late)
    _, _, answer = gallery.asked()
    gallery.forget(late)
    before = left("qq", digest)
    answer.put(seen(["太迟"]))
    ended = gallery.ended(late)
    (telegram.folder / "originals" / "late-too").write_bytes(noise(41, 8))
    again = telegram.say([{"type": "media", "kind": "image", "reference": "late-too", "sticker": {}}])
    ctx.equal("a description that comes after its only message was forgotten is dropped and not bought again",
              (ended, len(before[1]), gallery.tags(digest), gallery.collected(again), gallery.silent(), o.rows(
                  "SELECT event,result FROM sticker_descriptions WHERE digest=?", digest),
               o.rows("SELECT count(*) FROM model_attempts WHERE response LIKE '%太迟%'")),
              (("skipped", "sticker_source_removed"), 1, ["[原来的]"], ["collected"], True, [(None, None)], [(0,)]))

    (telegram.folder / "originals" / "edited-away").write_bytes(noise(42, 8))
    event = telegram.say([{"type": "media", "kind": "image", "reference": "edited-away", "sticker": {}}])
    native = telegram.native
    gallery.collected(event)
    digest = gallery.digest(event)
    _, _, answer = gallery.asked()
    answer.put(seen(["留着"]))
    gallery.ended(event)
    before = left("telegram", digest)
    telegram.say([{"type": "text", "text": "sticker removed"}], edits=native)
    time.sleep(1.5)
    ctx.equal("editing a collected sticker out of its message leaves Yuki's own file and its description",
              (left("telegram", digest) == before, len(before[1]), gallery.tags(digest)), (True, 1, ["留着", "庆祝"]))

    # As upstream's test_forget_keeps_shared_sticker_files_without_gallery_provenance: the whole person goes.
    person = "00000000-0000-4000-8000-0000000000f1"
    o.op("person", "create", person)
    o.op("account", "open", "qq", "compact", "212", 1, "--person", person, "--start", 1, name="open account 212")
    event = gallery.give("shared", noise(40, 8), 212)
    gallery.collected(event)
    digest = gallery.digest(event)
    _, _, answer = gallery.asked()
    answer.put(seen(["大笑"], description="共享的大笑图片"))
    described = gallery.ended(event)
    before = left("qq", digest)
    o.op("privacy", "forget", "forget-sticker-sender", person)
    time.sleep(1.5)
    ctx.equal("forgetting a person leaves the sticker they sent and what is written down about it, byte for byte",
              (described, left("qq", digest) == before, len(before[1]), gallery.tags(digest)),
              (("described", None), True, 1, ["大笑", "庆祝"]))
    ctx.equal("the forgotten person is gone, the other one is not, and nothing refers to what is missing",
              (o.rows("SELECT name,enabled FROM persons WHERE id=?", person),
               o.rows("SELECT enabled FROM persons WHERE id=?", o.actor), o.rows("PRAGMA foreign_key_check")),
              ([("", 0)], [(1,)], []))
    ctx.equal("nothing says which picture the forgotten message had",
              (o.rows("SELECT summary,state,digest FROM sticker_sources WHERE event=?", event),
               o.rows("SELECT event FROM sticker_descriptions WHERE digest=?", digest)),
              ([("", "collected", None)], [(None,)]))


def itself(ctx, gallery):
    """A chat model that reads pictures describes them on its own route, and the [vision] connection is not asked."""
    http = gallery.stage.http
    event = gallery.give("seen-by-main", noise(50, 8), 215)
    path, raw, answer = http.wires.get(timeout=12)
    body = json.loads(raw)
    answer.put(seen(["自己看"]))
    ctx.equal("the chat model describes a sticker itself when it reads pictures",
              (path, body["model"], [data[:3] for data in inline(body)], "共享表情图片" in raw.decode(),
               gallery.ended(event), gallery.silent(), http.wires.empty(), gallery.tags(gallery.digest(event)),
               gallery.o.rows("SELECT r.route_task,t.model FROM model_attempts t JOIN model_requests r ON r.id=t.logical "
                              "JOIN sticker_descriptions d ON d.logical=r.id WHERE d.event=?", event)),
              ("/v1/chat/completions", "vendor-model", [b"\xff\xd8\xff"], True, ("described", None), True, True,
               ["自己看", "庆祝"], [("vision", "vendor-model")]))

    open_one = gallery.give("queue-open", noise(51, 8), 216)
    _, _, answer = http.wires.get(timeout=12)
    waits, over = gallery.give("queue-waits", noise(52, 8), 217), gallery.give("queue-over", noise(53, 8), 218)
    gallery.collected(waits, over)
    states = gallery.bought(waits), gallery.bought(over)
    answer.put(seen(["第一"]))
    _, _, answer = http.wires.get(timeout=12)
    answer.put(seen(["第二"]))
    ctx.equal("only so many stickers wait to be described: one more is kept undescribed and the others go on",
              (states, gallery.ended(open_one), gallery.ended(waits), gallery.ended(over)),
              ((("queued", None), ("skipped", "queue_full")), ("described", None), ("described", None),
               ("skipped", "queue_full")))


def animated(ctx, gallery, telegram):
    """There is no still picture of a Telegram animation here, so no model is asked about one."""
    (telegram.folder / "originals" / "tgs").write_bytes(TGS)
    event = telegram.say([{"type": "media", "kind": "file", "reference": "tgs", "sticker": {"summary": "😂"}}])
    states = gallery.collected(event)
    kept = "an animated sticker without a preview is kept as it is and no vision model is asked"
    file, = (gallery.stage.studio.workspace / "stickers/telegram/files").iterdir()
    ctx.equal(kept, (states, gallery.bought(event), file.read_bytes() == TGS, gallery.silent(),
                     gallery.tags(gallery.digest(event))), (["collected"], None, True, True, ["😂"]))
    ctx.witness(LIBRARY + "test_tgs_no_preview_stays_original_and_does_not_call_vision", kept)


def changed(ctx, gallery, event, fresh):
    """While the owner is stopped the kept bytes of two originals are damaged: one waits to be described, the other,
    unknown to the collection, to be collected."""
    digest, other = gallery.digest(event), gallery.digest(fresh)
    with closing(sqlite3.connect(gallery.stage.studio.data / "core.sqlite")) as db:
        for name in (digest, other):
            size, = db.execute("SELECT size FROM media_objects WHERE digest=?", (name,)).fetchone()
            db.execute("UPDATE media_objects SET bytes=? WHERE digest=?", (noise(77, 64)[:size], name))
        db.execute("UPDATE sticker_descriptions SET at=at-120000")  # the sender's minute is over
        db.execute("UPDATE sticker_descriptions SET state='queued',error=NULL,at=? WHERE digest=?",
                   (time.time_ns() // 1_000_000, digest))
        db.execute("DELETE FROM sticker_descriptions WHERE digest=?", (other,))
        db.execute("UPDATE sticker_sources SET state='queued',error=NULL WHERE event=?", (fresh,))
        db.commit()
    gallery.edit(lambda items: [items.pop(key) for key in list(items) if items[key]["sha256"] == other])
    return digest, other


def scenes(ctx):
    with Recorder() as http, Recorder() as vision:
        stage = Stage(ctx, http, "described-stickers")
        telegram = Telegram(stage, "described-telegram")
        connection = ["[vision]", "enabled = true", 'protocol = "chat_completions"',
                      f"base_url = {json.dumps(base(vision))}", 'model = "fixture-vision"',
                      'api_key_env = "DRAW_FIXTURE_KEY"', "timeout_seconds = 20.0"]
        stage.studio.profiles({"main": stage.blind()}, extra=connection)
        stage.env.update(VISION_PER_USER_REQUESTS_PER_MINUTE=str(PER_SENDER),
                         VISION_MAX_DOWNLOAD_BYTES=str(READ_CAP))
        gallery = Gallery(stage, vision)
        with stage.running():
            telegram.online()
            events = limited(ctx, gallery)
            once(ctx, gallery)
            lost = failing(ctx, gallery)
            animated(ctx, gallery, telegram)
            across(ctx, gallery, telegram)
            interrupted(ctx, gallery)
            crowded(ctx, gallery, telegram)
            stills = sticker_previews.described(ctx, gallery, telegram, seen)
            elsewhere(ctx, gallery, telegram)
            forgotten(ctx, gallery, telegram)
            cut = gallery.give("cut", picture(GREEN), 208)
            gallery.asked()
        damaged, unread = changed(ctx, gallery, events[2], events[3])
        with stage.running():
            closed = "a description open when the owner stopped is unknown, never asked for again, and its sticker stays"
            refused = gallery.o.until(lambda: (rows := gallery.o.rows(
                "SELECT state,error FROM sticker_descriptions WHERE digest=? AND state='failed'", damaged)) and rows)
            unkept = gallery.collected(events[3])
            stage.pictures["cut-again"] = picture(GREEN)
            again = stage.say([sticker("cut-again", sub_type=1)], QUIET, user=209)
            ctx.equal(closed, (gallery.collected(again), gallery.silent(), gallery.bought(cut), gallery.bought(lost),
                               gallery.tags(gallery.digest(cut))),
                      (["collected"], True, ("unknown", None), ("unknown", None), ["[原来的]"]))
            ctx.witness(LIBRARY + "test_close_cancels_optional_caption_without_retries", closed)
            differs = "an original that changed is not described, and its sticker stays in the collection"
            ctx.equal(differs, (refused, gallery.tags(damaged)), ([("failed", "sticker_original_changed")], ["[原来的]"]))
            ctx.witness(READS + "test_description_rejects_a_changed_original_and_keeps_the_asset", differs)
            untaken = "an original that changed before it was collected never reaches the collection"
            ctx.equal(untaken, (unkept, gallery.o.rows("SELECT error FROM sticker_sources WHERE event=?", events[3]),
                                gallery.tags(unread)), (["failed"], [("sticker_original_changed",)], None))
            ctx.witness(LIBRARY + "test_new_sticker_rejects_changed_cache_before_copy", untaken)
            # Forgotten before anybody looked: the open request keeps the next one waiting.
            first = gallery.give("holding", noise(30, 8), 210)
            _, _, answer = gallery.asked()
            waiting = gallery.give("forgotten", noise(31, 8), 200)
            gallery.collected(waiting)
            stage.o.op("privacy", "erase", "undescribed-sticker", stage.o.actor, json.dumps([waiting]),
                       name="erase the message a sticker not yet described came in")
            answer.put(seen(["稍等"]))
            ctx.equal("a message withdrawn before its sticker was described buys nothing",
                      (gallery.ended(first), gallery.ended(waiting), gallery.silent()),
                      (("described", None), ("skipped", "sticker_source_removed"), True))
        stage.sees(connection)
        stage.env["VISION_QUEUE_MAX_PENDING"] = "1"
        with stage.running():
            telegram.online()
            itself(ctx, gallery)
            sticker_previews.looked(ctx, stage, telegram, *stills)
        return {"vision": "stand-in", "requests": len(vision.header_shapes), "descriptions": stage.o.rows(
            "SELECT state,error,count(*) FROM sticker_descriptions GROUP BY 1,2 ORDER BY 1,2")}
