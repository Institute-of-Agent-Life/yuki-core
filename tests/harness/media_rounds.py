"""What a turn's requests carry of the files it looked at, in each wire protocol. Yuki's environment is a stand-in for
its Manager over a real folder, and every model is scripted at its own HTTP path."""

import base64
import hashlib
import itertools
import json
import os
import socketserver
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from tests.harness.compact import Owner
from tests.harness.compact_rounds import EXECUTION, estimate, strings
from tests.harness.drawing import picture
from tests.harness.media_inputs import FRAMES, ROUNDS, STALE, WITHHELD
from tests.harness.model_wire import START
from tests.harness.tool_call_isolation import answer, receipts
from tests.peers.chat.recorder import Recorder

LONG = "tests/integration/test_tool_media_long_loop_e2e.py::"
UNREPRESENTABLE = "tests/integration/test_shared_frozen_media_dispatch.py::test_unrepresentable_event_has_no_attachment"
TITLE = "[Host 工具媒体观察：call_id="
# The protocol a profile names, its path, where a request holds what was said, and upstream's names of it.
WIRES = {
    "chat": ("/v1/chat/completions", "messages", ("chat_completions", "chat_completions_reasoning")),
    "openai_responses": ("/v1/responses", "input", ("responses",)),
    "gemini": ("/v1beta/models/fixture:generateContent", "contents", ("gemini",)),
    "anthropic_messages": ("/v1/messages", "messages", ("anthropic_messages",)),
}


class Room:
    """Yuki's files, as the Manager of her environment reads them."""

    def __init__(self, folder):
        self.folder, self.down, self.asked, self.failed = Path(folder), False, [], []

    def read(self, path):
        file = self.folder / path.removeprefix("/workspace/")
        if not file.exists():
            raise FileNotFoundError
        if not file.stat().st_mode & 0o400:  # whoever runs this
            raise PermissionError
        return file.read_bytes()

    def answer(self, method, args):
        """The line it answers with, and the bytes behind it."""
        if method not in ("files_read", "workspace_media_validate"):
            return {"error": "unknown_method"}, b""
        try:
            data = self.read(args["path"])
        except OSError as error:
            self.failed.append((method, Path(args["path"]).name, type(error).__name__))
            return {"error": type(error).__name__ if method == "workspace_media_validate" else "invalid_request"}, b""
        digest = hashlib.sha256(data).hexdigest()
        if method == "files_read":
            return {"size": len(data), "sha256": digest, "name": Path(args["path"]).name}, data
        return {"path": args["path"], "version": digest, "size": len(data)}, b""

    @contextmanager
    def open(self):
        room = self

        class Session(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(262145)
                if not line or room.down:
                    return
                frame = json.loads(line)
                room.asked.append(frame["method"])
                header, data = room.answer(frame["method"], frame["args"])
                self.wfile.write(json.dumps(header).encode() + b"\n" + data)

        with tempfile.TemporaryDirectory(prefix="ym-") as folder:
            address = str(Path(folder) / "m")
            with socketserver.ThreadingUnixStreamServer(address, Session) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    yield address
                finally:
                    server.shutdown()
                    thread.join()


def urls(value):
    """Every picture of a request as the address it would have, in order, whatever the protocol calls it."""
    if isinstance(value, dict):
        if isinstance(value.get("inlineData"), dict):
            return [f"data:{value['inlineData']['mimeType']};base64,{value['inlineData']['data']}"]
        if value.get("type") == "base64":
            return [f"data:{value['media_type']};base64,{value['data']}"]
        value = list(value.values())
    if isinstance(value, list):
        return [found for item in value for found in urls(item)]
    return [value] if isinstance(value, str) and value.startswith("data:image/") else []


def address(data):
    return "data:image/png;base64," + base64.b64encode(data).decode()


def bare(value):
    """The same without where a provider is told to cache."""
    if isinstance(value, dict):
        return {key: bare(item) for key, item in value.items() if key != "cache_control"}
    return [bare(item) for item in value] if isinstance(value, list) else value


class Loop:
    """An owner whose model speaks one protocol. A turn is played a step at a time."""

    def __init__(self, ctx, protocol, model, room):
        self.ctx, self.protocol, self.model, self.room = ctx, protocol, model, room
        self.key = WIRES[protocol][1]
        self.o = Owner(ctx, "media-rounds-" + protocol, 66)
        self.o.config(model, f'protocol="{protocol}"\nvision_input=true\n')
        settings = self.o.svc.data / "yuki.toml"
        self.config = settings.read_text().replace("root_slots=8\n", "root_slots=60\n").replace(
            "max_input_units=4000000\n", "max_input_units=400000000\n")
        self.index, self.reasoning = 0, False

    @contextmanager
    def running(self, socket, limits, **environment):
        (self.o.svc.data / "yuki.toml").write_text(self.config + limits + "\n[media]\ndownload_origins=[]\n")
        with self.o.svc.running(environment={**os.environ, "YUKI_ENV_MANAGER_SOCKET": socket, **environment}):
            yield

    def open(self, text):
        self.event = self.o.human(text)
        self.body, self.q = self.o.wire(self.model)
        self.bodies = [self.body]

    def say(self, calls=()):
        self.index += 1
        said = answer(self.protocol, [(name, tool, json.dumps(args)) for name, tool, args in calls])
        if self.protocol == "openai_responses":
            said["id"] = f"response-{self.index}"
        if self.reasoning:
            thought = {"type": "reasoning.text", "text": f"step {self.index}"}
            said["choices"][0]["message"]["reasoning_details"] = [thought]
        self.q.put((said, 0))

    def step(self, *calls):
        self.say(calls)
        self.body, self.q = self.o.wire(self.model)
        self.bodies.append(self.body)

    def close(self):
        """Ends the turn. Whether nothing more was asked of the model."""
        self.say()
        self.o.finished(self.event)
        return self.model.wires.empty()

    def pictures(self, body=None):
        return urls((body or self.body)[self.key])

    def said(self, words):
        return [text for text in strings(self.body[self.key]) if words in text]

    def extends(self, earlier, later):
        before = bare(earlier[self.key])
        return bare(later[self.key])[:len(before)] == before


def look(name, path):
    return name, "view_file", {"path": path, "question": "看清画面"}


def stale(ctx, loop, cases):
    """A file Yuki looked at, and what becomes of it before the turn ends."""
    named = WIRES[loop.protocol][2][0]
    first, second, file = picture((10, 200, 10)), picture((250, 10, 10)), loop.room.folder / "a.png"
    for case, reason in cases:
        file.unlink(missing_ok=True)
        file.write_bytes(first)
        sent = len(loop.model.deliveries)
        loop.open("看一下 a.png 再收拾")
        loop.step(look(f"view-{case}", "a.png"))
        ctx.equal(f"{named}, {case}: the file is shown when it is looked at, and named as it was asked for",
                  (loop.pictures(), len(loop.said(f"{TITLE}view-{case}；")), len(loop.said("；path=a.png；"))),
                  ([address(first)], 1, 1))
        if case == "sent_then_cleanup":
            loop.step((f"say-{case}", "send", {"text": "看完了"}))
        if case == "replace":
            file.write_bytes(second)
        elif case == "permission":
            file.chmod(0)
        elif case == "manager_down":
            loop.room.down = True
        elif case != "unchanged":
            file.unlink()
        loop.step(look(f"again-{case}", "a.png") if case == "replace" else (f"read-{case}", "read_chat", {}))
        notes = loop.said(WITHHELD)
        if reason is None:
            what = f"{named}: a file that did not change stays in the turn's requests"
            ctx.equal(what, (loop.pictures(), notes), ([address(first)], []))
        else:
            what = f"{named}, {case}: a file that changed since it was looked at leaves the requests, with the reason"
            ctx.equal(what, (loop.pictures(), len(notes), f"（{reason}）" in "".join(notes),
                             f"{TITLE}view-{case}；" in "".join(notes)),
                      ([address(second)] if case == "replace" else [], 1, True, True))
        proofs = [what]
        if case == "replace":
            proofs.append(f"{named}: a file looked at again is shown as it is now, under the new look")
            ctx.equal(proofs[-1], len(loop.said(f"{TITLE}again-{case}；")), 1)
        steps = 4 if case == "sent_then_cleanup" else 3
        ends = f"{named}, {case}: the turn ends after one request for each step and says nothing twice"
        ctx.equal(ends, (loop.close(), len(loop.bodies), len(loop.model.deliveries) - sent),
                  (True, steps, int(case == "sent_then_cleanup")))
        ctx.witness(f"{STALE}[{case}-{named}]", *proofs, ends)
        loop.room.down = False
    file.unlink(missing_ok=True)


def compacted(ctx, loop, socket, limits):
    """A file Yuki looked at is gone when the turn is compacted for the first time. The same turn without a trigger says
    how long each request is."""
    named, kind = WIRES[loop.protocol][2][0], loop.protocol.removeprefix("openai_").removesuffix("_messages")
    data, file = picture((10, 200, 10)), loop.room.folder / "compacted.png"

    def play(case):
        file.write_bytes(data)
        loop.open("看一下 compacted.png 再收拾")
        loop.step(look(f"view-{case}", "compacted.png"),
                  (f"long-{case}", "get_tasks", {"note": "observed detail; " * 1500}))
        file.unlink()
        failed = len(loop.room.failed)
        loop.step((f"read-{case}", "read_chat", {"limit": 1}))
        while any(text.startswith(EXECUTION) for text in strings(loop.body)):
            loop.say()
            loop.body, loop.q = loop.o.wire(loop.model)
            loop.bodies.append(loop.body)
        whole = loop.close()
        compactions = [any(text.startswith(EXECUTION) for text in strings(body)) for body in loop.bodies]
        return whole, compactions, [loop.pictures(body) for body in loop.bodies], loop.room.failed[failed:]
    with loop.running(socket, limits, CONTEXT_COMPACT_TRIGGER_TOKENS="1000000000"):
        probe = play("probe")
        trigger = estimate(kind, loop.bodies[2]) - 1
    gone = [("workspace_media_validate", "compacted.png", "FileNotFoundError")]
    ctx.equal(f"{named}: without a trigger the turn is three requests, and only the second shows the file", probe,
              (True, [False] * 3, [[], [address(data)], []], gone))
    with loop.running(socket, limits, CONTEXT_COMPACT_TRIGGER_TOKENS=str(trigger)):
        found = play("compacted")
    notes = [text for body in loop.bodies for text in strings(body[loop.key]) if WITHHELD in text]
    once = f"{named}: a file that is gone when the turn is compacted is not in the compaction nor after it"
    ctx.equal(once, found[:3], (True, [False, False, True, False], [[], [address(data)], [], []]))
    reason = f"{named}: that it is gone is found once, and said with its reason"
    ctx.equal(reason, (found[3], all("（FileNotFoundError）" in text for text in notes)), (gone, True))
    ctx.witness("tests/integration/test_compact_stale_media_e2e.py::"
                f"test_old_view_first_failing_at_compact_dispatch_is_withheld[{named}]", once, reason)


def resumed(ctx, loop):
    """A Work goes on after a wait, and a file it looked at is gone by then."""
    named = WIRES[loop.protocol][2][0]
    first, file = picture((20, 190, 60)), loop.room.folder / "earlier.png"
    file.write_bytes(first)
    loop.open("看一下 earlier.png，然后继续")
    loop.step(("start-resumed", "manage_task", START))
    loop.step(look("earlier-view", "earlier.png"))
    before = loop.pictures()
    loop.q.put(({"error": {"code": "rate_limit_exceeded", "message": "Rate limit reached.", "param": None,
                           "type": "requests"}}, 0, 429))
    loop.o.until(lambda: loop.o.rows(
        "SELECT 1 FROM model_attempts t JOIN model_requests r ON r.id=t.logical JOIN activations a ON a.id=r.activation "
        "JOIN executions x ON x.id=a.execution WHERE x.source=? AND t.state='rejected'", loop.event))
    file.unlink()
    loop.body, loop.q = loop.o.wire(loop.model, 20)
    carried = [(loop.pictures(), loop.said(WITHHELD))]
    loop.step(("after-resuming", "read_chat", {}))
    carried.append((loop.pictures(), loop.said(WITHHELD)))
    gone = f"{named}: a Work that goes on after a wait no longer sends a file that is gone, and says why once"
    ctx.equal(gone, (before, [(pictures, len(notes), "（FileNotFoundError）" in "".join(notes),
                               f"{TITLE}earlier-view；" in "".join(notes)) for pictures, notes in carried],
                     loop.close()), ([address(first)], [([], 1, True, True)] * 2, True))
    ctx.witness(f"tests/integration/test_stale_observed_media_e2e.py::"
                f"test_resumed_activation_withholds_old_observation[{named}]", gone)


def awoken(ctx, loop):
    """A Work waits in the same round in which it looked at a picture: the run that goes on has seen neither."""
    named = WIRES[loop.protocol][2][0]
    seen, unseen = picture((60, 20, 190)), picture((60, 190, 20))
    for name, data in (("seen.png", seen), ("unseen.png", unseen)):
        (loop.room.folder / name).write_bytes(data)
    loop.open("看完两张图再继续")
    loop.step(("start-awoken", "manage_task", START))
    loop.step(look("seen-view", "seen.png"))
    before, sent = loop.pictures(), len(loop.bodies)
    loop.step(look("unseen-view", "unseen.png"), ("wait-awoken", "wait", {"for": [{"seconds": 2}]}))
    evidence = [text for text in loop.said("work_unobserved_tool_round") if "unseen-view" in text]
    once = f"{named}: a Work that is woken starts from what is so now, with its last results as evidence, once"
    ctx.equal(once, (before, loop.extends(loop.bodies[sent - 1], loop.body), len(evidence)), ([address(seen)], False, 1))
    follows = f"{named}: the picture of those results follows once, and none that was seen before is sent again"
    ctx.equal(follows, (loop.pictures(), len(loop.said(f"{TITLE}unseen-view；")), len(loop.said(f"{TITLE}seen-view；"))),
              ([address(unseen)], 1, 0))
    looks = loop.o.rows("SELECT count(*) FROM operations WHERE target='view_file' AND namespace IN(SELECT r.execution FROM "
                        "work_runs r JOIN work_runs a ON a.work=r.work JOIN executions x ON x.id=a.execution WHERE x.source=?)",
                        loop.event)
    loop.step(("after-waking", "read_chat", {}))
    kept = f"{named}: it stays there for the run, and nothing was looked at again"
    ctx.equal(kept, (loop.pictures(), looks), ([address(unseen)], [(2,)]))
    loop.say()
    loop.o.until(lambda: not loop.o.rows("SELECT 1 FROM executions WHERE state IN('pending','running') AND NOT cancelled"))


def together(ctx, loop, named):
    """What the model has not seen yet comes before what it has, when there is not room for both."""
    shots = {n: picture((n * 10, 77, 200 - n)) for n in range(1, 23)}
    numbers = {address(data): n for n, data in shots.items()}
    for n, data in shots.items():
        (loop.room.folder / f"shot-{n}.png").write_bytes(data)
    loop.open("看图")
    for steps in (range(1, 5), range(5, 11), range(11, 13), range(13, 23)):
        loop.step(*[look(f"shot-{n}", f"shot-{n}.png") for n in steps])
    seen = [[numbers[url] for url in loop.pictures(body)] for body in loop.bodies]
    room = f"{named}: the pictures of a round are all seen before any makes room, and the newest that fit stay"
    ctx.equal(room, (seen, loop.extends(*loop.bodies[2:4]), loop.close()),
              ([[], [1, 2, 3, 4], [*range(5, 11)], [*range(5, 13)], [*range(15, 23)]], True, True))
    ctx.witness(f"{ROUNDS}[{named}]", room)


def repeated(ctx, loop):
    """A service that gives every call the same ID."""
    numbers = {address((loop.room.folder / f"shot-{n}.png").read_bytes()): n for n in range(1, 11)}
    loop.open("看图")
    for n in range(1, 11):
        loop.step(look("call_0", f"shot-{n}.png"))
    seen = [[numbers[url] for url in loop.pictures(body)] for body in loop.bodies]
    once = "a picture that made room does not hide a later one looked at under the same call ID"
    ctx.equal(once, (seen, loop.close()),
              ([[], [1], [1, 2], [1, 2, 3], [1, 2, 3, 4], [4, 5], [4, 5, 6], [4, 5, 6, 7], [7, 8], [7, 8, 9],
                [7, 8, 9, 10]], True))
    ctx.witness(LONG + "test_a_repeated_call_id_does_not_hide_a_new_image", once)


def sized(ctx, loop, most):
    """The limit is one of bytes."""
    named = WIRES[loop.protocol][2][0]
    loop.open("看图")
    for n in range(1, 13):
        loop.step(look(f"shot-{n}", f"shot-{n}.png"))
    sizes = [sum(map(len, loop.pictures(body))) for body in loop.bodies]
    rewritten = [n for n, pair in enumerate(itertools.pairwise(loop.bodies), start=1) if not loop.extends(*pair)]
    batches = f"{named}: past the byte limit the older half leaves at once, so that few requests change what was sent"
    ctx.equal(batches, (max(sizes) <= most, 1 <= len(rewritten) <= 3, all(sizes[n] <= most / 2 for n in rewritten),
                        all(address((loop.room.folder / f"shot-{n}.png").read_bytes()) == loop.pictures(body)[-1]
                            for n, body in enumerate(loop.bodies[1:], start=1)), loop.close()),
              (True, True, True, True, True))
    ctx.witness(f"{LONG}test_byte_limit_replaces_in_batches[{named}]", batches)


def beyond(ctx, loop):
    """A message number no message can have."""
    loop.open("看看那条消息的图")
    asked, args = len(loop.room.asked), {"event_id": 2**63, "attachment": 0}
    loop.step(("look-beyond", "view_file", args), ("copy-beyond", "copy_file", {**args, "destination": "missing.png"}))
    told, asked = dict(receipts(loop.protocol, loop.body)), [
        method for method in loop.room.asked[asked:] if method.startswith(("files_", "workspace_"))]
    loop.close()
    for tool, name in (("view_file", "look-beyond"), ("copy_file", "copy-beyond")):
        what = f"{tool}: a message number that cannot exist has no attachment, and nothing is read or copied"
        ctx.equal(what, (told[name].get("ok"), told[name].get("error"), asked, loop.pictures(),
                         (loop.room.folder / "missing.png").exists()), (False, "attachment_not_found", [], [], False))
        ctx.witness(f"{UNREPRESENTABLE}[{tool}]", what)


CASES = (("cleanup", "FileNotFoundError"), ("replace", "version_conflict"), ("permission", "PermissionError"),
         ("unchanged", None), ("sent_then_cleanup", "FileNotFoundError"), ("manager_down", "sandbox_unavailable"))


def play(ctx, protocol):
    folder = ctx.working / f"media-rounds-{protocol}-files"
    folder.mkdir()
    room, (path, _, names) = Room(folder), WIRES[protocol]
    with room.open() as socket, Recorder(path) as model:
        loop = Loop(ctx, protocol, model, room)
        limits = f"vision_max_frames_per_turn={FRAMES}\n"
        if protocol != "anthropic_messages":
            compacted(ctx, loop, socket, limits)
        with loop.running(socket, limits):
            if protocol != "anthropic_messages":
                # `files` in media_inputs shows the other cases of the chat protocol, without a Manager.
                stale(ctx, loop, [case for case in CASES
                                  if protocol != "chat" or case[0] in ("permission", "manager_down")])
            if protocol in ("chat", "openai_responses"):
                resumed(ctx, loop)
                awoken(ctx, loop)
            for named in names:
                loop.reasoning = named == "chat_completions_reasoning"
                if named != "chat_completions":
                    together(ctx, loop, named)
            loop.reasoning = False
            if protocol == "chat":
                beyond(ctx, loop)
        if protocol in ("chat", "openai_responses"):
            most = max(len(address((folder / f"shot-{n}.png").read_bytes())) for n in range(1, 13)) * 6
            with loop.running(socket, f"media_max_bytes={most}\n"):
                sized(ctx, loop, most)
        if protocol == "chat":
            with loop.running(socket, "vision_max_frames_per_turn=4\n"):
                repeated(ctx, loop)
        return loop.index


def scenes(ctx):
    with ThreadPoolExecutor(2) as pool:
        answers = {protocol: pool.submit(play, ctx, protocol) for protocol in WIRES}
        return {protocol: found.result() for protocol, found in answers.items()}
