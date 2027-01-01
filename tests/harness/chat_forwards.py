"""read_chat opens one layer of a merged forward through the account that received it, and view_file its files
(upstream `social/history.py`, `read_forwards`)."""

import base64
import itertools
import json
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tests.harness.compact import Owner, call, reply
from tests.harness.drawing import picture
from tests.harness.history_ledger import ids
from tests.harness.own_lines import GROUPS
from tests.harness.send_reach import Reach
from tests.peers.chat.recorder import Recorder
from tests.peers.onebot.peer import Peer

FORWARD = "tests/integration/test_read_chat_forward_e2e.py::"
WORDS = "第一层校验词：蓝鲸731"
IMAGE = {"attachment": 3, "kind": "image", "size": 77}
DOCUMENT = {"attachment": 4, "kind": "file", "name": "report.pdf", "size": 12}


def layer(signature="rkey=signed-secret", image=None):
    """Words, a picture with a file, and a forward inside the forward. QQ signs the addresses anew on each read."""
    address = "https://multimedia.nt.qq.com.cn/download?"
    return {"messages": [
        {"sender": {"user_id": 30001, "nickname": "群友甲"}, "time": 1762560000,
         "message": [{"type": "text", "data": {"text": WORDS}}]},
        {"sender": {"user_id": 30002, "nickname": "群友乙", "card": "乙的群名片"}, "time": 1762560060, "message": [
            {"type": "text", "data": {"text": "看这张图"}},
            {"type": "image", "data": {"file": "inner-photo.png", "file_size": 77, **({"url": address + image} if image else {})}},
            {"type": "file", "data": {"file": "report.pdf", "name": "report.pdf", "url": address + signature, "file_size": 12}}]},
        {"type": "node", "data": {"nickname": "群友丙", "content": [
            {"type": "forward", "data": {"id": "fwd-inner-never-read"}}]}}]}


def forward(locator):
    return {"type": "media", "kind": "forward", "reference": locator}


def exercise(ctx):
    o = Owner(ctx, "chat-forwards", 66)
    with Recorder() as model:
        o.config(model, "root_tool_calls=80\nvision_input=true\n", binding=False)
        path = o.svc.data / "yuki.toml"
        path.write_text(path.read_text(encoding="utf-8")
                        + '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n[qq.groups]\n"700"="open"\n"701"="open"\n'
                        + '[[qq.bots]]\nself_id="100"\nstage=%s\ntoken_env="FORWARDS_QQ"\n' % json.dumps(o.bot["assignment"]),
                        encoding="utf-8")
        with o.svc.running(environment={**os.environ, "FORWARDS_QQ": "forwards-fixture"}):
            room = Room(ctx, o, model)
            room.connect()
            try:
                for scene in (layers, replayed, failures, stopped, erased, oversized):
                    scene(room)
            finally:
                room.qq.close()
    return {"reads": next(room.count)}


class Room(Reach):
    """Main in one group reads what was forwarded in another, while QQ answers what it is asked."""

    def __init__(self, ctx, o, model):
        super().__init__(ctx, o, model, None)
        self.answers, self.asked, self.count = {}, [], itertools.count()

    def connect(self):
        self.qq = Peer(self.o.svc.address, "100", "forwards-fixture")
        self.o.until(lambda: self.o.op("qq", "status", "100")["online"])

    def outer(self, *segments):
        return self.hears(self.o.user, "", space=GROUPS["701"], segments=list(segments))

    def answer(self):
        """Answers one question of the core's, if there is one."""
        if self.qq.idle(0.05):
            return
        frame = self.qq.receive()
        self.asked.append((frame["action"], frame["params"]))
        given = self.answers.get(frame["params"].get("id") or frame["params"].get("file"))
        if callable(given):
            given = given()
        ok = {"status": "ok", "retcode": 0}
        self.qq.send({"echo": frame["echo"], **ok, **(given if given else {"status": "failed", "retcode": 1200, "data": None})})

    def tool(self, q, name, args):
        """One call: its result, the request that carries it, Main's next answer, and what QQ was asked for it."""
        key = str(uuid.uuid4())
        del self.asked[:]
        reply(q, calls=[call(key, name, args)])
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.o.wire, self.model)
            while not pending.done():
                self.answer()
            wire, q = pending.result()
        result = next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == key)
        return result, wire, q, list(self.asked)

    def around(self, q, event, **more):
        return self.tool(q, "read_chat", {"around": event, "context": 0, **more})

    def files(self, event):
        return self.o.rows("SELECT s.slot,s.kind,f.outer_segment,s.state,s.origin FROM forward_media f"
                           " JOIN media_sources s USING(event,slot) WHERE f.event=? ORDER BY s.slot", event)


def pictures(wire):
    return [part for m in wire["messages"] if isinstance(m.get("content"), list) for part in m["content"]
            if part.get("type") == "image_url"]


def layers(room):
    ctx = room.ctx
    encoded = base64.b64encode(picture((200, 30, 30), (4, 4))).decode()
    room.answers = {"fwd-A": {"data": layer()}, "inner-photo.png": {"data": {"base64": encoded}}}
    outer = room.outer(forward("fwd-A"), forward("fwd-A"), forward("fwd-B"), {"type": "opaque", "kind": "yuki_context"})
    asked, _, q = room.turn("上面那份聊天记录里说了什么？", "700")
    history, wire, q, calls = room.around(q, outer)
    shown = {"messages": [
        {"author_name": "群友甲", "occurred_at": "2025-11-08T08:00:00+08:00", "content": WORDS},
        {"author_name": "乙的群名片", "occurred_at": "2025-11-08T08:01:00+08:00", "content": "看这张图",
         "attachments": [IMAGE, DOCUMENT]},
        {"author_name": "群友丙", "nested_forwards": 1}]}
    read = "a forward is read one layer deep, its files are numbered after the message's own, and one that failed says so"
    ctx.equal(read, ("ok" in history, ids(history), history.get("forwards")), (False, [outer], [
        {"segment": 0, **shown}, {"segment": 1, **shown}, {"segment": 2, "error": "forward_read_failed"}]))
    once = "each different forward is asked for once, the one inside never, and no file is fetched"
    ctx.equal(once, (sorted((action, params.get("id")) for action, params in calls), len(pictures(wire))),
              ([("get_forward_msg", "fwd-A"), ("get_forward_msg", "fwd-B")], 0))
    rendered = json.dumps(history, ensure_ascii=False)
    closed = "nothing the platform finds a forward, a file or a person by is shown"
    ctx.equal(closed, [word for word in ("fwd-A", "fwd-B", "fwd-inner", "rkey", "30001", "30002", room.o.bot["assignment"])
                       if word in rendered], [])
    look = {"event_id": outer, "attachment": IMAGE["attachment"], "question": "图里是什么"}
    viewed, wire, q, calls = room.tool(q, "view_file", look)
    seen = "a picture inside a forward is looked at by its number, through the account that received the forward"
    ctx.equal(seen, (calls, viewed.get("ok") is not False, [part["image_url"]["url"].rpartition(",")[2] == encoded
                                                             for part in pictures(wire)]),
              ([("get_image", {"file": "inner-photo.png"})], True, [True]))
    kept = "each file has one place, in the first forward it was seen in"
    ctx.equal(kept, [(slot, kind, segment) for slot, kind, segment, *_ in room.files(outer)], [(3, "image", 0), (4, "file", 0)])
    source = "what the picture is fetched by is the platform's own name of it"
    ctx.equal(source, room.files(outer)[0][3:], ("cached", "inner-photo.png"))
    again = []
    for n in (2, 3):
        room.answers["fwd-A"] = {"data": layer("rkey=round-%d" % n, "rkey=round-%d" % n)}
        history, _, q, _ = room.around(q, outer)
        image, document = room.files(outer)
        again.append((history["forwards"][0]["messages"][1]["attachments"], len(room.files(outer)), image[3:],
                      "rkey=round-%d" % n in document[4]))
    signed = "a later read finds the same files under the same numbers: one that was fetched keeps its source, the other gets the new address"
    ctx.equal(signed, again, [([IMAGE, DOCUMENT], 2, ("cached", "inner-photo.png"), True)] * 2)
    viewed, wire, q, calls = room.tool(q, "view_file", {**look, "question": "再看一次"})
    same = "the picture is looked at again without asking QQ"
    digests = room.o.rows("SELECT count(*),count(DISTINCT digest) FROM media_reads WHERE source=? AND slot=3", outer)
    ctx.equal(same, (calls, viewed.get("ok") is not False, digests), ([], True, [(2, 1)]))
    browse, _, q, calls = room.tool(q, "read_chat", {"target": {"space_id": room.space(GROUPS["701"])}})
    aside = "a page of the history that holds the message opens nothing"
    ctx.equal(aside, (outer in ids(browse), "forwards" in browse, calls), (True, False, []))
    room.end(q, asked)
    order = [0, *range(18), 0, 17]
    repeated = room.outer(*(forward(f"fwd-{n}") for n in order))
    room.answers = {f"fwd-{n}": {"data": {"messages": [{"content": f"消息{n}"}]}} for n in range(18)}
    asked, _, q = room.turn("这些转发有内容吗", "700")
    result, _, q, calls = room.around(q, repeated)
    duplicates = "more than one batch preserves segment order and looks up each distinct forward once"
    expected = [{"segment": pos, "messages": [{"content": f"消息{n}"}]} for pos, n in enumerate(order)]
    ctx.equal(duplicates, (result.get("forwards"), sorted(params["id"] for _, params in calls)),
              (expected, sorted(room.answers)))
    room.end(q, asked)
    ctx.witness(FORWARD + "test_main_reads_first_forward_layer_and_views_inner_image_on_demand",
                read, once, closed, seen, kept, source, signed, same, aside, duplicates)


def replayed(room):
    ctx, o = room.ctx, room.o
    room.answers = {"fwd-A": {"data": layer()}}
    outer = room.outer(forward("fwd-A"))
    asked, _, q = room.turn("读一下转发", "700")
    execution, = o.rows("SELECT id FROM executions WHERE source=?", asked)[0]
    query = ("history", "chat-query", execution, o.actor, json.dumps({"view": "around", "event_id": outer, "before": 0, "after": 0}),
             "--operation", "read-forward")

    def ask():
        del room.asked[:]
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(o.op, *query)
            while not pending.done():
                room.answer()
            return pending.result(), [action for action, _ in room.asked]

    original, calls = ask()
    room.answers = {"fwd-A": {"data": {"messages": []}}}
    replay, later = ask()
    name = "the same call asked for again gives what it read, and QQ is not asked again"
    ctx.equal(name, (original["forwards"][0]["messages"][0]["content"], calls, replay == original, later),
              (WORDS, ["get_forward_msg"], True, []))
    ctx.witness(FORWARD + "test_replayed_receipt_reads_its_stored_forward_result", name)
    room.end(q, asked)


def failures(room):
    ctx, o = room.ctx, room.o
    room.answers = {"fwd-empty": {"data": {"status": "ok", "retcode": 0, "data": {"messages": []}}},
                    "fwd-dead": {"data": {"status": "failed", "retcode": 1200, "data": None}}}
    room.qq.send({"post_type": "message", "message_type": "group", "sub_type": "normal", "self_id": 100, "user_id": 200,
                  "group_id": 701, "message_id": 9900, "time": 1762560000, "sender": {"nickname": "Alice"}, "message": [
                      {"type": "forward", "data": {"id": "fwd-empty"}}, {"type": "forward", "data": {}},
                      {"type": "text", "data": {"text": "看看这两份"}}]})
    _, q = o.wire(room.model)
    mixed, = o.until(lambda: o.rows("SELECT event_id FROM event_locators WHERE native_id='9900'"))[0]
    result, _, q, _ = room.around(q, mixed)
    room.end(q, mixed)
    empty = "an empty forward was read, and one without its number fails alone"
    ctx.equal(empty, (result.get("forwards"), "ok" in result), (
        [{"segment": 0, "messages": []}, {"segment": 1, "error": "forward_locator_missing"}], False))

    dead = room.outer(forward("fwd-dead"))
    asked, _, q = room.turn("那份转发还能看吗", "700")
    result, _, q, _ = room.around(q, dead)
    failed = "when no forward could be read the call failed, and keeps the message and each reason"
    ctx.equal(failed, (result.get("ok"), result.get("error"), result.get("forwards"), ids(result)),
              (False, "forward_read_failed", [{"segment": 0, "error": "forward_read_failed"}], [dead]))
    result, _, q, calls = room.around(q, 999999)
    unknown = "a message that is not there opens nothing"
    ctx.equal(unknown, (result.get("around_status"), "forwards" in result, calls), ("unavailable", False, []))

    bot = o.op("account", "open", "telegram", "compact", "88001", 1, "--start", 1)
    who = str(uuid.uuid4())
    o.op("person", "create", who)
    author = o.op("account", "open", "telegram", "compact", "91001", 1, "--person", who, "--start", 1)
    foreign = room.hears(author, "", bot=bot, reply_bot="88001", segments=[forward("tg-locator")])
    result, _, q, calls = room.around(q, foreign)
    without = "a platform that gives no forwards says so, and nobody is asked"
    ctx.equal(without, (result.get("ok"), result.get("error"), result.get("forwards"), calls),
              (False, "forward_unsupported", [{"segment": 0, "error": "forward_unsupported"}], []))

    room.qq.close()
    o.until(lambda: not o.op("qq", "status", "100")["online"])
    reply(q, calls=[call("forward-offline", "read_chat", {"around": dead, "context": 0})])
    wire, q = o.wire(room.model)
    result = next(json.loads(m["content"]) for m in wire["messages"] if m.get("tool_call_id") == "forward-offline")
    offline = "without the account that received it no forward is read"
    ctx.equal(offline, (result.get("error"), result.get("forwards")),
              ("forward_presence_unavailable", [{"segment": 0, "error": "forward_presence_unavailable"}]))
    room.connect()
    ctx.check("and nobody is asked for it later", room.quiet())
    room.end(q, asked)
    room.failed = [empty, failed, unknown, without, offline, "and nobody is asked for it later"]


def stopped(room):
    """The turn is cancelled while QQ still looks for the forward."""
    ctx, o = room.ctx, room.o
    slow = room.outer(forward("fwd-slow"))
    asked, _, q = room.turn("慢慢读", "700")
    reply(q, calls=[call("forward-slow", "read_chat", {"around": slow, "context": 0})])
    frame = room.qq.receive()
    execution, = o.rows("SELECT id FROM executions WHERE source=?", asked)[0]
    o.op("model", "cancel", execution, name="cancel the turn whose forward is being read")
    room.qq.send({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": layer()})
    # A later read through the same connection: whatever the late answer did is done by then.
    room.answers = {"fwd-next": {"data": layer()}}
    after = room.outer(forward("fwd-next"))
    later, _, q = room.turn("读下一份", "700")
    result, _, q, _ = room.around(q, after)
    room.end(q, later)
    name = "a cancelled read numbers no file and keeps no word"
    ctx.equal(name, (frame["action"], room.files(slow), len(room.files(after)), [body for body, in o.rows(
        "SELECT r.body FROM history_public_rows r WHERE r.execution=? AND r.body LIKE '%蓝鲸731%'", execution)]),
              ("get_forward_msg", [], 2, []))
    room.failed.append(name)


def anywhere(o, words):
    """Every table that holds these words."""
    found = []
    with closing(sqlite3.connect((o.svc.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        for table, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND sql NOT LIKE 'CREATE VIRTUAL%'").fetchall():
            columns = [name for _, name, *_ in db.execute('PRAGMA table_info("%s")' % table)]
            if any(db.execute('SELECT EXISTS(SELECT 1 FROM "%s" WHERE instr(CAST("%s" AS TEXT),?))' % (table, name),
                              (words,)).fetchone()[0] for name in columns):
                found.append(table)
    return found


def erased(room):
    """The message goes while QQ still looks for its forward."""
    ctx, o = room.ctx, room.o
    words = "只在这份转发里的话"
    outer = room.outer(forward("fwd-erased"))

    def answer():
        o.op("privacy", "erase", "forward-erased", o.actor, json.dumps([outer]))
        return {"data": {"messages": [{"nickname": "群友丁", "content": words}, *layer()["messages"]]}}

    room.answers = {"fwd-erased": answer}
    asked, _, q = room.turn("读最后一份", "700")
    result, _, q, _ = room.around(q, outer)
    name = "a forward whose message was erased meanwhile is refused, and nothing of it is shown or numbered"
    ctx.equal(name, (result.get("ok"), result.get("error"), words in json.dumps(result, ensure_ascii=False), room.files(outer)),
              (False, "history_source_changed", False, []))
    room.end(q, asked)
    ctx.equal("nor kept anywhere", anywhere(o, words), [])
    ctx.witness(FORWARD + "test_forward_failures_keep_their_real_errors", *room.failed, name)

    # One that was read before its message was forgotten goes with it.
    words = "忘记之前读过的话"
    room.answers = {"fwd-read": {"data": {"messages": [{"nickname": "群友戊", "content": words}, *layer()["messages"]]}}}
    who, (theirs,) = room.person("71050")
    outer = room.hears(theirs, "", space=GROUPS["701"], segments=[forward("fwd-read")])
    asked, _, q = room.turn("再读一份", "700")
    result, _, q, _ = room.around(q, outer)
    ctx.equal("the forward is read while its message is there", (words in json.dumps(result, ensure_ascii=False),
                                                                  len(room.files(outer))), (True, 2))
    room.end(q, asked)
    o.op("privacy", "forget", "forward-sender", who)
    ctx.equal("when its sender is forgotten, what was read of it is in no history receipt and its files have no source",
              (o.rows("SELECT count(*) FROM history_public_rows WHERE instr(body,?)", words), room.files(outer), o.rows(
                  "SELECT count(*) FROM media_sources WHERE event=? AND origin IS NOT NULL", outer)), ([(0,)], [], [(0,)]))


def oversized(room):
    ctx = room.ctx
    nodes = [{"sender": {"nickname": "群友%d" % n}, "message": "第%d条 " % n + "长" * 2000} for n in range(60)]
    room.answers = {"fwd-long": {"data": {"data": {"messages": nodes}}}}
    outer = room.outer(forward("fwd-long"))
    asked, _, q = room.turn("这份很长", "700")
    path = ["forwards", 0, "messages"]
    preview, _, q, first = room.around(q, outer)
    begun = "a long forward is begun, and the rest of it can be read"
    ctx.equal(begun, (preview.get("truncated"), bool(preview.get("artifact_handle")),
                      len(json.dumps(preview, ensure_ascii=False)) < 64000), (True, True, True))
    page, _, q, second = room.tool(q, "read_result", {**next(more for more in preview["read_more"] if more["path"] == path),
                                                      "limit": 3})
    shown = len(preview["preview"]["value"]["messages"])
    on = "the next page goes on with the first message that was not shown, and QQ was asked once"
    ctx.equal(on, ("ok" in page, page.get("path"), [node["author_name"] for node in page.get("value", ())],
                   [action for action, _ in first + second]),
              (False, path, ["群友%d" % n for n in range(shown, shown + 3)], ["get_forward_msg"]))
    room.end(q, asked)
    ctx.witness(FORWARD + "test_oversized_forward_layer_goes_through_the_common_result_budget", begun, on)
