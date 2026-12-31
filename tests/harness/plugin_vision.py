"""What a plugin may ask of the pictures in the message it is called for, on the real owner, and what becomes of a
message's pictures when it is edited.

The plugin, the vision model, the chat model, the Telegram and the QQ gateway are local stand-ins."""

import json
import queue
import sys
from concurrent.futures import ThreadPoolExecutor

from tests.harness import media_index, media_inputs, sticker_previews
from tests.harness.compact_rounds import strings
from tests.harness.drawing import base, inline, picture, shown
from tests.harness.sticker_platforms import Telegram
from tests.harness.sticker_previews import change, digest
from tests.harness.stickers import Chat, Stage
from tests.peers.chat.recorder import Recorder

EDITS = "tests/integration/test_plugin_vision_source_edits.py::"
SHARED = "tests/unit/test_shared_inbound_media.py::"
FAILS = "tests/unit/test_vision_retry_configuration.py::test_vision_failure_makes_one_http_request"
LONG = "tests/integration/test_tool_media_long_loop_e2e.py::"
PER_SENDER = 6


class Eyes(queue.Queue):
    """A vision model that answers at once with the digest of what it is shown, or drops the request."""

    def __init__(self):
        super().__init__()
        self.asked, self.lose, self.refuse, self.stalled, self.meanwhile = [], False, 0, None, None

    def put(self, item, *args, **kwargs):
        body = json.loads(item[1])
        self.asked.append(body)
        if self.meanwhile:
            self.meanwhile()
        if self.stalled is not None:
            return self.stalled.append(item[2])
        if self.lose:
            return item[2].put(None)
        if self.refuse:
            return item[2].put(({"error": {"message": "no"}}, 0, self.refuse))
        content = json.dumps({"items": [{"index": n + 1, "description": digest(each)} for n, each in enumerate(inline(body))],
                              "overall_description": digest(inline(body)[0])})
        item[2].put(({"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                      "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}}, 0))


class Looker:
    def __init__(self, stage, telegram, eyes):
        self.stage, self.telegram, self.eyes, self.o = stage, telegram, eyes, stage.o
        with (stage.studio.data / "yuki.toml").open("a") as settings:
            settings.write('\n[[plugins]]\nid="looker"\nnamespace="looker"\nprogram=' + json.dumps(sys.executable)
                           + "\nargs=" + json.dumps([str(stage.ctx.root / "tests/peers/stickers/looker.py"),
                                                     str(stage.ctx.root / "sdk/python")])
                           + '\ngrants=["tool.call","media.publish","observe.metadata","vision.analyze","forget.owner"]\n'
                           '[[plugins.tools]]\nname="look_closer"\ndescription="Look at the picture."\n'
                           'parallel_read=false\ncacheable=false\nschema={type="object"}\n'
                           '[[plugins.tools]]\nname="click"\ndescription="Click on the screen."\n'
                           'parallel_read=false\ncacheable=false\nschema={type="object"}\n')

    def online(self):
        self.o.until(lambda: self.o.rows("SELECT 1 FROM host_installations WHERE plugin='looker' AND online"))

    def photo(self, name, color=None):
        if color:
            (self.telegram.folder / "originals" / name).write_bytes(picture(color))
        return {"type": "media", "kind": "image", "reference": name}

    def open(self, *segments):
        """A turn about this message, which stays open."""
        stage = self.stage
        stage.studio.event = self.telegram.say([*segments, {"type": "text", "text": "看看这张"}], accept=True)
        stage.studio.body, stage.studio.answer = self.o.wire(stage.http)
        stage.studio.execution()
        return stage.studio.event, self.telegram.native

    def look(self, **args):
        """What the plugin is told, for each time it asks."""
        said = self.stage.studio.call("look_closer", args)
        return said.get("data", said)["answers"]

    def seen(self, **args):
        answer, = self.look(**args)
        return answer["observation"]["overall_description"] if answer.get("ok") else answer

    def shown(self):
        """What the vision model was shown last."""
        return digest(inline(self.eyes.asked[-1])[0])

    def rested(self):
        change(self.stage, "UPDATE sticker_description_limits SET at=at-120000")


def sources(ctx, looker):
    """The same picture is bought once for the same question, wherever it is, and an edited picture is another one."""
    telegram, asked, same = looker.telegram, looker.eyes.asked, {"question": "describe the current image"}
    caption = {"type": "text", "text": "caption changed; same original"}
    photo = looker.photo("same-photo", (200, 30, 30))
    for edit in (False, True):
        before = len(asked)
        _, native = looker.open(photo if not edit else looker.photo("captioned-photo", (30, 200, 30)))
        first = looker.seen(**same)
        if edit:
            telegram.say([caption, looker.photo("captioned-photo")], edits=native)
        second = looker.seen(**same)
        looker.stage.close()
        name = "captioned-photo" if edit else "same-photo"
        once = f"a plugin that asks the same of {'a message whose caption was edited' if edit else 'a message'} buys one look"
        ctx.equal(once, (first == second == looker.shown(), len(asked) - before, telegram.read(name)), (True, 1, 1))
        ctx.witness(EDITS + "test_same_original_reuses_public_vision_without_another_purchase"
                    f"[{'caption-only' if edit else 'unchanged'}]", once)

    before = len(asked)
    event, native = looker.open(looker.photo("old-photo", (30, 30, 200)))
    first, was = looker.seen(**same), looker.shown()
    telegram.say([looker.photo("new-photo", (200, 200, 30))], edits=native)
    second, now = looker.seen(**same), looker.shown()
    looker.stage.close()
    replaced = "a plugin that asks about a message whose picture was edited is told of the new picture, by a new look"
    ctx.equal(replaced, (first == was, second == now, was != now, len(asked) - before, telegram.read("old-photo"),
                         telegram.read("new-photo")), (True, True, True, 2, 1, 1))
    left = "what was seen of the picture before the edit stays what it was"
    kept = [json.loads(row[0])["overall_description"] for row in looker.o.rows("SELECT result FROM vision_observations")]
    ctx.equal(left, (was in kept, now in kept), (True, True))
    ctx.witness(EDITS + "test_native_photo_replacement_invalidates_the_public_vision_source_cache", replaced, left)

    looker.rested()
    before, told, events = len(asked), [], []
    for color in ((90, 90, 200), None):
        events.append(looker.open(looker.photo("twin-photo", color))[0])
        told.append(looker.seen(**same))
        looker.stage.close()
    twins = "two messages with the same picture are fetched each and looked at once"
    ctx.equal(twins, (len(set(events)), told, len(asked) - before, telegram.read("twin-photo")),
              (2, [looker.shown()] * 2, 1, 2))
    ctx.witness(EDITS + "test_distinct_native_events_reuse_the_same_content_hash_observation", twins)
    ctx.witness(SHARED + "test_same_locator_in_new_message_does_not_share_original", twins)
    return event, (once, replaced)


def unread(ctx, looker):
    """A tool that did something and shows it to a model that reads no pictures."""
    screen, studio = ctx.working / "clicked-screen.png", looker.stage.studio
    screen.write_bytes(picture((40, 40, 90)))
    looker.open()
    bodies, told = [studio.body], []
    for _ in range(2):
        told.append(studio.call("click", {"x": 10, "screen": str(screen)}))
        bodies.append(studio.body)
    looker.stage.close()
    stands = "a click stays in its receipt when the model cannot read its picture, and the receipt says so"
    ctx.equal(stands, [(one["data"]["action"], one["data"]["x"], one["media_read"], one["media_error"]) for one in told],
              [("click", 10, False, "image_capability_unavailable")] * 2)
    nothing = "no picture and no observation reaches a model that reads no pictures"
    ctx.equal(nothing, [(inline(body), "[Host 工具媒体观察：call_id=" in json.dumps(body, ensure_ascii=False))
                        for body in bodies], [([], False)] * 3)
    ctx.witness(LONG + "test_model_without_image_input_keeps_click_effect", stands, nothing)


def stored(ctx, looker):
    """A picture a tool gave is kept with its result, once; a file of Yuki's own is not, and neither is one read again."""
    screen, studio = ctx.working / "stored-screen.png", looker.stage.studio
    shot, mine = picture((15, 95, 165)), picture((165, 95, 15))
    screen.write_bytes(shot)
    studio.file("/workspace/own.png").write_bytes(mine)
    looker.open()
    clicked = studio.call("click", {"x": 10, "screen": str(screen)}, "stored-click")
    handle = clicked.get("media_artifact_handle")
    kept = "a tool's picture is kept with its result, which tells the handle, and is shown"
    ctx.equal(kept, (bool(handle), shown(studio.body, "stored-click")), (True, [shot]))
    own = studio.call("view_file", {"path": "own.png", "question": "画面"}, "stored-own")
    plain = "a file of Yuki's own is shown and no result is kept for it"
    ctx.equal(plain, ("media_artifact_handle" in own, shown(studio.body, "stored-own")), (False, [mine]))
    studio.call("read_result", {"handle": handle}, "stored-again")
    title = [text for text in strings(studio.body["messages"]) if text.startswith("[Host 工具媒体观察：call_id=stored-again；")]
    again = "a kept picture that is read again is shown under the same handle, and nothing more is kept"
    ctx.equal(again, (shown(studio.body, "stored-again"), [f"；media_artifact_handle={handle}；" in text for text in title],
                      looker.o.rows("SELECT handle FROM tool_artifacts WHERE execution=?", studio.execution())),
              ([shot], [True], [(handle,)]))
    looker.stage.close()
    studio.file("/workspace/own.png").unlink()
    ctx.witness(LONG + "test_device_view_file_archives_and_read_result_does_not", kept, plain, again)


def withdrawn(ctx, looker):
    """A picture that leaves its message, or whose gateway may not give it any more, while a plugin looks at it."""
    o, telegram, eyes = looker.o, looker.telegram, looker.eyes
    gone = [{"ok": False, "observation": None, "error": "vision.no_current_media"}]
    looker.rested()
    _, native = looker.open(looker.photo("leaving-photo", (70, 20, 120)))
    known = len(eyes.asked)
    eyes.meanwhile = lambda: telegram.say([{"type": "text", "text": "图撤掉了"}], edits=native)
    answer = looker.look(question="看的时候撤掉")
    eyes.meanwhile = None
    looker.stage.close()
    ctx.equal("what was seen of a picture that an edit took out meanwhile is not told",
              (answer, len(eyes.asked) - known), (gone, 1))

    _, native = looker.open(looker.photo("held-photo", (20, 120, 70)))
    hold, known = telegram.folder / "hold-held-photo", len(eyes.asked)
    hold.touch()

    def edit():
        o.until(lambda: telegram.read("held-photo"))
        telegram.say([{"type": "text", "text": "图撤掉了"}], edits=native)
        hold.unlink()

    with ThreadPoolExecutor(1) as pool:
        edited = pool.submit(edit)
        answer = looker.look(question="下载的时候撤掉")
        edited.result()
    looker.stage.close()
    ctx.equal("a picture that an edit took out while it was fetched is not bought", (answer, len(eyes.asked) - known),
              (gone, 0))

    looker.open(looker.photo("revoked-photo", (120, 70, 20)))
    first, known = looker.look(question="还能看")[0]["ok"], len(eyes.asked)
    name = telegram.plugin
    grants = o.rows("SELECT grants FROM host_installations WHERE plugin=?", name)[0][0]
    fewer = json.dumps([grant for grant in json.loads(grants) if grant != "gateway.media"])
    change(looker.stage, "UPDATE host_installations SET grants=? WHERE plugin=?", fewer, name)
    answers = looker.look(question="还能看") + looker.look(question="不能看了")
    change(looker.stage, "UPDATE host_installations SET grants=? WHERE plugin=?", grants, name)
    again = looker.look(question="还能看")[0]["ok"]
    looker.stage.close()
    ctx.equal("a kept picture is not looked at while its gateway may not give it",
              (first, [each["error"] for each in answers], again, len(eyes.asked) - known),
              (True, ["vision.resource_unavailable"] * 2, True, 0))


def bounds(ctx, looker, photo, vision):
    """Who may ask, of what, how often, and what forgetting takes."""
    o, telegram, asked = looker.o, looker.telegram, looker.eyes.asked
    looker.rested()
    before = len(asked)
    event, native = looker.open(looker.photo("asked-photo", (10, 90, 90)))
    looker.look(question="")
    change(looker.stage, "UPDATE vision_observations SET prompt='an earlier wording' WHERE execution="
           "(SELECT execution FROM vision_observations ORDER BY rowid DESC LIMIT 1)")
    questions = ["不用看文字，只看颜色", "不关心奶龙，只看背景", "No OCR.\n  Only colours.", ""]
    for question in (*questions, questions[0]):
        looker.look(question=question)
    texts = [body["messages"][1]["content"][-1]["text"] for body in asked[before:]]
    literal = "a plugin's question reaches the vision model as it is, and without one the picture is described"
    ctx.equal(literal, [text.split("\n\n只根据图片中可见")[0] for text in texts],
              ["描述图片的主要内容。", *questions[:3], "描述图片的主要内容。"])
    plain = "a plugin's look asks for no mode of its own"
    ctx.equal(plain, ["analysis_mode" in json.dumps(body) for body in asked[before:]], [False] * 5)
    ctx.witness(EDITS + "test_question_and_media_reach_vision_without_guessed_modes", literal, plain)
    twice = looker.look(question="两次一起问", times=2)
    ctx.equal("two that ask the same at once are told the same by one look",
              (twice[0] == twice[1], twice[0]["ok"], len(asked) - before), (True, True, 6))
    ctx.equal("one more look than a sender has in a minute is refused, and what is known is still told",
              (looker.look(question="又一个问题"), looker.look(question="")[0]["ok"], len(asked) - before),
              ([{"ok": False, "observation": None, "error": "vision.rate_limited"}], True, 6))
    looker.stage.close()
    looker.rested()

    looker.open()
    ctx.equal("a message without a picture has nothing to look at",
              (looker.look(), looker.look(event=event)[0]["ok"], looker.look(event=1 << 40), len(asked) - before),
              ([{"ok": False, "observation": None, "error": "vision.no_current_media"}], True, [{"denied": -32003}], 6))
    looker.stage.close()
    looker.open({"type": "reply", "native_id": native})
    ctx.equal("a message without a picture is asked about with the one it answers", looker.seen(question=""),
              digest(inline(asked[-1])[0]))
    looker.stage.close()

    looker.eyes.lose = True
    looker.open(looker.photo("lost-photo", (120, 10, 90)))
    lost = looker.look()
    looker.eyes.lose = False
    ctx.equal("a look whose answer was lost is told as unknown and stays so in the records",
              (lost, len(asked) - before, o.rows(
                  "SELECT x.state,t.state FROM executions x JOIN model_attempts t ON t.logical=x.origin "
                  "WHERE x.origin LIKE 'plugin-aux:vision:%' ORDER BY x.rowid DESC LIMIT 1")),
              ([{"ok": False, "observation": None, "error": "vision.outcome_unknown"}], 7, [("held", "unknown")]))
    looker.stage.close()
    looker.open(looker.photo("refused-photo", (10, 90, 10)))
    for status in (401, 429, 503):
        looker.eyes.refuse, known = status, len(asked)
        answer, = looker.look(question=f"状态 {status}")
        once = f"a look the vision model answers with {status} is one request and no observation"
        ctx.equal(once, (answer["ok"], answer["observation"], len(asked) - known), (False, None, 1))
        ctx.witness(f"{FAILS}[{status}]", once)
    looker.eyes.refuse = 0
    looker.rested()
    looker.eyes.stalled, known = [], len(asked)
    answer, = looker.look(question="没有回音")
    for waiting in looker.eyes.stalled:
        waiting.put(None)
    looker.eyes.stalled = None
    once = "a look the vision model does not answer in time is one request and no observation"
    ctx.equal(once, (answer["ok"], answer["observation"], len(asked) - known), (False, None, 1))
    ctx.witness(f"{FAILS}[timeout]", once)
    looker.stage.close()
    ctx.equal("every look stands in the usage records as one paid request, without the picture",
              o.rows("SELECT count(*),sum(r.route_task='vision'),max(instr(r.request_json,'/9j/')) FROM model_attempts t "
                     "JOIN model_requests r ON r.id=t.logical WHERE t.logical LIKE 'plugin-aux:vision:%'"),
              [(len(asked), len(asked), 0)])

    mine = "SELECT count(*) FROM vision_observations v JOIN main_dependencies d ON d.execution=v.execution WHERE d.event=?"
    held = o.rows(mine, photo)[0][0]
    o.op("privacy", "erase", "looked-at-photo", o.actor, json.dumps([photo]), name="erase a message a plugin looked at")
    ctx.equal("forgetting a message takes what was seen of it, before and after its edit",
              (held, o.rows(mine, photo)[0][0], o.rows(
                  "SELECT count(*) FROM media_sources WHERE state!='erased' AND (event=?1 OR event IN("
                  "SELECT event FROM media_edits WHERE original=?1))", photo)[0][0]), (2, 0, 0))

    # From here on nobody listens where the vision model was.
    vision.server.shutdown()
    vision.server.server_close()
    looker.rested()
    looker.open(looker.photo("unheard-photo", (90, 10, 10)))
    tries = "SELECT count(*),count(DISTINCT logical) FROM model_attempts WHERE logical LIKE 'plugin-aux:vision:%'"
    known, = o.rows(tries)
    answer, = looker.look(question="没有人听")
    now, = o.rows(tries)
    once = "a look that cannot reach the vision model is tried once and brings no observation"
    ctx.equal(once, (answer["ok"], answer["observation"], (now[0] - known[0], now[1] - known[1])), (False, None, (1, 1)))
    ctx.witness(f"{FAILS}[connect]", once)
    looker.stage.close()


def scenes(ctx):
    with Recorder() as http, Recorder() as vision:
        eyes = vision.wires = Eyes()
        stage = Stage(ctx, http, "plugin-vision")
        with stage.opening():
            telegram = Telegram(stage, "plugin-vision-telegram")
            other = Telegram(stage, "plugin-vision-other", "80003", "telegram-other", "stand-in-two")
        looker = Looker(stage, telegram, eyes)
        connection = ["[vision]", "enabled = true", 'protocol = "chat_completions"',
                      f"base_url = {json.dumps(base(vision))}", 'model = "fixture-vision"',
                      'api_key_env = "DRAW_FIXTURE_KEY"', "timeout_seconds = 4.0"]
        stage.studio.profiles({"main": stage.blind()}, extra=connection)
        stage.env.update(VISION_PER_USER_REQUESTS_PER_MINUTE=str(PER_SENDER))
        with stage.running():
            telegram.online()
            looker.online()
            photo, photos = sources(ctx, looker)
            withdrawn(ctx, looker)
            unread(ctx, looker)
            bounds(ctx, looker, photo, vision)
        looks = len(eyes.asked)
        stage.sees(connection)
        http.wires = Chat()
        stage.env.update(VISION_MAX_FRAMES_PER_TURN=str(media_inputs.FRAMES))
        with stage.running():
            telegram.online()
            other.online()
            looker.online()
            captioned = sticker_previews.edited(ctx, stage, telegram)
            sticker_previews.edited_photo(ctx, stage, telegram)
            media_inputs.files(ctx, stage, telegram)
            media_inputs.rounds(ctx, stage, telegram)
            told = media_inputs.stickers(ctx, stage, telegram, eyes.asked)
            media_inputs.moving(ctx, stage, telegram, eyes.asked)
            media_inputs.raw(ctx, stage, telegram)
            stored(ctx, looker)
            media_index.told(ctx, stage, telegram)
            media_index.observed(ctx, stage, telegram)
            media_inputs.unindexed(ctx, stage, telegram)
            media_inputs.together(ctx, stage, telegram)
            media_inputs.outlasting(ctx, stage, telegram)
            media_inputs.stopped(ctx, stage, telegram, other)
            media_inputs.receivers(ctx, stage, telegram, other, told)
        ctx.witness("tests/unit/test_emoji_chain_repairs.py::test_attachment_origin_ignores_caption_and_segment_text",
                    *photos, *captioned)
        ctx.equal("a chat model that sees leaves the separate vision connection alone", len(eyes.asked), looks)
        return {"vision": "stand-in", "looks": looks, "edits": stage.o.rows("SELECT count(*) FROM media_edits")}
