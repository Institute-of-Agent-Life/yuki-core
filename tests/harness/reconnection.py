"""What QQ said while a Bot was away, read back from the platform's history. The window that is asked about opens when
the Bot was lost, on a new connection as on one that stayed, and closes only after every conversation answered."""

import queue
import sqlite3
import threading
import time
from contextlib import closing

from tests.harness.adopted_bot import Deployment, ack, prove
from tests.harness.compact import reply
from tests.harness.group_names import BOT, Groups
from tests.peers.chat.recorder import Recorder

NODE = "tests/integration/test_snowluma_lifecycle_e2e.py::test_onebot_"
ASKS = {"get_group_msg_history": ("group", "group_id"), "get_friend_msg_history": ("private", "user_id")}


def serve(ctx, peer, history, done, limit=40):
    """Answer the core until `done`, and whose history it asked for meanwhile. `history` has the messages of each
    conversation, or None for one the platform cannot give; what it does not name is empty."""
    asked, deadline = [], time.monotonic() + limit
    while time.monotonic() < deadline:
        if peer.idle(0.1):
            if ctx.poll(lambda: done(asked)):
                return asked
            continue
        frame = peer.receive()
        if frame is None:
            raise AssertionError("the core closed the connection")
        if frame["action"] not in ASKS:
            ack(peer, frame, {"message_id": 970000 + peer.answered})
            peer.answered += 1
            continue
        kind, field = ASKS[frame["action"]]
        place = (kind, frame["params"][field])
        asked.append(place)
        said = history.get(place, [])
        if callable(said):
            said = said()
        if said is None:
            peer.send({"echo": frame["echo"], "status": "failed", "retcode": 100, "data": None, "message": "onebot_timeout"})
        else:
            ack(peer, frame, {"messages": said})
    raise AssertionError(f"the history was not read back in time: {asked}")


def quiet(seconds):
    """Done once nothing has been asked for that long."""
    seen = [None, time.monotonic()]

    def done(asked):
        if seen[0] != len(asked):
            seen[:] = [len(asked), time.monotonic()]
        return time.monotonic() - seen[1] >= seconds
    return done


def status(peer, kind, well):
    """The platform says that QQ is there or is not, in one of its three ways."""
    if kind == "notice":
        peer.send({"post_type": "notice", "notice_type": "bot_status", "sub_type": "online" if well else "offline",
                   "self_id": 100, "user_id": 100, "time": int(time.time())})
    else:
        peer.send({"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 100, "interval": 30000,
                   "status": {"online": well or kind == "stalled", "good": well}})


def windows(ctx):
    """Neither a new live message nor a connection that lasted a moment moves the window."""
    def said(d, text, ago, user=200):
        packet = d.packet(text)
        packet["time"] -= ago
        packet["user_id"] = user
        return packet

    def joined(d):
        d.until(lambda: not d.state()[1]["connected"])
        peer = d.connect()
        peer.answered = 0
        prove(peer, "100")
        d.until(lambda: d.state()[1]["good"])
        return peer

    def heard(d, peer, packet):
        peer.send(packet)
        d.until(lambda: d.event(packet))

    def order(d, *packets):
        keys = [str(p["message_id"]) for p in packets]
        rows = d.rows("SELECT source_key FROM events WHERE source_key IN(%s) ORDER BY id" % ",".join("?" * len(keys)), *keys)
        return [row[0] for row in rows], keys

    def both(d, missed):
        """Both people's histories were read, and the message is in."""
        return lambda asked: {("private", 200), ("private", 201)} <= set(asked) and d.event(missed)

    def seeded(name):
        d = Deployment(ctx, name, ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS="3600")
        first = said(d, "said before the restart", 1200)
        with d.running(), closing(joined(d)) as peer:
            heard(d, peer, said(d, "somebody else before it", 1300, 201))
            heard(d, peer, first)
        return d, first

    def missed_in(d, peer, gap, ago, *before):
        """A live message, then one that only the history has, which is older."""
        live = said(d, "live again", 0, 201)
        heard(d, peer, live)
        missed = said(d, "said while the Bot was away", ago)
        asked = serve(ctx, peer, {("private", 200): [missed]}, both(d, missed))
        name = f"a live message does not hide the older one that was missed, which is read back after it: {gap}"
        got, want = order(d, *before, live, missed)
        ctx.equal(name, got, want)
        return asked, name

    d, first = seeded("window-cold")
    with d.running():
        with closing(joined(d)) as peer:
            _, name = missed_in(d, peer, "cold", 300, first)
            ctx.witness(NODE + "recovery_window_e2e[cold]", name)
            # The answers are through before the Bot is lost.
            serve(ctx, peer, {}, quiet(1))
            lost = int(time.time())
        time.sleep(13)
        with closing(joined(d)):
            pass
        with closing(joined(d)) as peer:
            _, name = missed_in(d, peer, "short_retry", int(time.time()) - lost + 20)
            ctx.witness(NODE + "recovery_window_e2e[short_retry]", name)
            serve(ctx, peer, {}, quiet(1))
            for gap in ("notice", "heartbeat", "stalled"):
                status(peer, gap, False)
                d.until(lambda: not d.state()[1]["good"])
                missed = said(d, "said while QQ was away", 0)
                live = said(d, "live while QQ was away", 0, 201)
                heard(d, peer, live)
                status(peer, gap, True)
                for kind in ("notice", "heartbeat", "notice", "heartbeat"):
                    status(peer, kind, True)
                d.until(lambda: d.state()[1]["good"])
                asked = serve(ctx, peer, {("private", 200): [missed]}, both(d, missed))
                asked += serve(ctx, peer, {}, quiet(4))
                once = f"a connection that stayed reads back once what QQ missed, however often it says it is well: {gap}"
                ctx.equal(once, (order(d, live, missed)[0], sorted(asked)),
                          (order(d, live, missed)[1], [("private", 200), ("private", 201)]))
                ctx.witness(NODE + f"recovery_window_e2e[{gap}]", once)
    d, first = seeded("window-cold-retry")
    with d.running():
        with closing(joined(d)):
            pass
        with closing(joined(d)) as peer:
            _, name = missed_in(d, peer, "cold_retry", 300, first)
            ctx.witness(NODE + "recovery_window_e2e[cold_retry]", name)
    return {"rows": d.rows("SELECT source_key,observed_at FROM events ORDER BY id")}


def boundaries(ctx):
    """What of the history comes in, once, and what never does."""
    g = Groups(ctx, "reconnection", {"2001": "mention", "2002": "paused", "2003": "mention"}, 3600)
    o, leaver, over = g.o, "00000000-0000-4000-8000-000000000724", threading.Event()

    def said(group, text, at, **fields):
        return g.packet(group, text, **{"time": at, **fields})

    def keys():
        return {row[0] for row in o.rows("SELECT source_key FROM events WHERE json_extract(envelope,'$.kind')='message'")}

    def pasts(peer, history, done):
        """The Bot says it was away and is back, and what that brought in."""
        before = keys()
        status(peer, "notice", False)
        o.until(lambda: not g.state()["good"])
        status(peer, "notice", True)
        asked = serve(ctx, peer, history, lambda asked: len(set(asked)) == 3 and done(asked))
        return asked, keys() - before

    with Recorder() as model:
        o.config(model, binding=False)

        def answer():
            while not over.is_set():
                try:
                    reply(model.receive(timeout=0.5)[1], "NO_REPLY")
                except queue.Empty:
                    pass

        answering = threading.Thread(target=answer, daemon=True)
        answering.start()
        try:
            with g.running():
                o.op("person", "create", leaver)
                o.op("account", "open", "qq", "compact", "202", 1, "--person", leaver, "--start", 1)
                o.op("person", "set-admin", o.actor, "true")
                with closing(g.connect()) as peer:
                    peer.answered = 0
                    picture = {"type": "image", "data": {"file": "a.png", "url": "http://127.0.0.1:9/a?rkey=LIVE"}}
                    live = g.packet("2001", "already live")
                    live["message"].append(picture)
                    g.deliver(peer, live)
                    erased = g.packet("2001", "to be forgotten", user="202")
                    gone = g.deliver(peer, erased)[0]
                    o.op("privacy", "forget", "reconnection-erasure", leaver)
                    o.until(lambda: o.rows("SELECT source FROM invalidated_sources WHERE source=?", gone))
                    g.deliver(peer, g.packet(None, "before the Bot was lost"))
                    reset = g.packet("2001", "/ai new")
                    reset["message"].insert(0, {"type": "at", "data": {"qq": BOT}})
                    new = g.deliver(peer, reset)[0]
                    serve(ctx, peer, {}, lambda _: o.rows("SELECT 1 FROM session_starts WHERE event=?", new))
                    serve(ctx, peer, {}, quiet(2))
                    known, lost = keys(), int(time.time())
                history = {
                    ("group", 2001): [
                        said("2001", "too old", lost - 300),
                        said("2001", "before the new session", reset["time"] - 5),
                        {**live, "sub_type": "anonymous", "message": [
                            live["message"][0], {"type": "image", "data": {"file": "a.png", "url": "http://127.0.0.1:9/a?rkey=HISTORY"}}]},
                        erased,
                        said("2001", "self echo", lost, user=BOT),
                        said("2001", "/ai forgetme", lost),
                        {**said("2001", "missed in group", lost), "message_id": -305}],
                    ("group", 2002): [said("2002", "paused group", lost)],
                    ("group", 2003): None,
                    ("private", 200): [{**said(None, "bad time", lost), "time": "malformed-time"},
                                       said(None, "missed in private", lost)]}
                missed = history["private", 200][1]
                want = {"-305", str(missed["message_id"])}
                with closing(g.connect()) as peer:
                    peer.answered = 0
                    asked = serve(ctx, peer, history, lambda asked: len(asked) >= 3 and want <= keys())
                    asked += serve(ctx, peer, history, quiet(3))
                    places = "every open group and every person is asked for once, a paused group is not"
                    ctx.equal(places, sorted(asked), [("group", 2001), ("group", 2003), ("private", 200)])
                    only = ("only what was missed comes in: nothing old, said before the new session, known, erased, the Bot's "
                            "own, asking to be forgotten or without a time, and a group that fails stops no other")
                    ctx.equal(only, keys() - known, want)
                    again = "the same history read again brings nothing in"
                    ctx.equal(again, pasts(peer, history, quiet(1))[1], set())
                    peer.send(missed)
                    after = g.packet(None, "after the late delivery")
                    g.deliver(peer, after)
                    late = "a message that was read back and is then delivered is one message"
                    ctx.equal(late, len(g.stored(missed)), 1)
                    raced = {}
                    for sub_type in ("friend", "other"):
                        both = said(None, "delivered and read back at once", lost - 25)

                        def at_once():
                            if not raced.get(sub_type):
                                raced[sub_type] = both
                                peer.send(both)
                            return [{**both, "sub_type": sub_type}]
                        fresh = pasts(peer, {**history, ("private", 200): at_once},
                                      lambda _: o.rows("SELECT 1 FROM executions x JOIN events e ON e.id=x.source "
                                                       "WHERE e.source_key=? AND x.state='completed'", str(both["message_id"])))[1]
                        name = f"a message delivered while it is read back is one message with one turn: {sub_type}"
                        turns = o.rows("SELECT count(*) FROM executions x JOIN events e ON e.id=x.source WHERE e.source_key=?",
                                       str(both["message_id"]))
                        ctx.equal(name, (fresh, turns), ({str(both["message_id"])}, [(1,)]))
                    wrong = [{**missed, "message_id": 504, "font": "bad"}, {**missed, "message_id": 505, "user_id": 202},
                             {**missed, "message_id": 507, "sender": {"user_id": 202}}]
                    other = {("group", 2001): [{**history["group", 2001][-1], "message_id": 506, "group_id": 2002}],
                             ("private", 200): wrong}
                    scope = "what the platform gives of another conversation, or that contradicts itself, does not come in"
                    ctx.equal(scope, pasts(peer, other, quiet(2))[1], set())
                    # Every conversation has answered, so the window begins anew with the next loss.
                    time.sleep(max(0, lost + 12 - time.time()))
                    past = said(None, "older than the last loss", lost - 25)
                    closed = "once every conversation has answered, what is older than the next loss is no longer read back"
                    ctx.equal(closed, pasts(peer, {("private", 200): [past]}, quiet(1))[1], set())
                    changed = {**missed, "sub_type": "other", "message": [{"type": "text", "data": {"text": "altered"}}]}
                    peer.send(changed)
                    time.sleep(1)
                    broken = [{**g.packet(None, "a quote of nothing"), "message": [{"type": "reply", "data": {}}]},
                              {**g.packet(None, "no list"), "message": 5}, {**g.packet(None, "nobody"), "user_id": None}]
                    for packet in broken:
                        peer.send(packet)
                    peer.send(whole := g.packet(None, "after the broken ones"))
                    o.until(lambda: g.stored(whole))
                    ctx.equal("a message that cannot be read is dropped alone, and its connection stays",
                              ([g.stored(packet) for packet in broken], g.stored(whole)[0][1]),
                              ([[], [], []], "after the broken ones"))
                    still = "a message after it comes in on the same connection"
                    ctx.equal(still, g.deliver(peer, g.packet(None, "after the other content"))[1], "after the other content")
                    kept = "another message under a known number does not replace the first"
                    ctx.equal(kept, [row[1] for row in g.stored(missed)], ["missed in private"])
                ctx.witness(NODE + "reconnect_catchup_dedup_privacy_and_boundaries_e2e", places, only, again, late,
                            *(f"a message delivered while it is read back is one message with one turn: {kind}"
                              for kind in ("friend", "other")), scope, closed, kept, still)
        finally:
            over.set()
            answering.join()
    with closing(sqlite3.connect(g.database)) as db:
        return {"messages": db.execute("SELECT source_key,entry_id FROM events ORDER BY id").fetchall()}
