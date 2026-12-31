"""What admission keeps when it is interrupted, repeated or contradicted, and who a message of Yuki's own account is from."""

import json
import subprocess

from tests.harness.history_ledger import Ledger, ids, media, text

INGRESS = "tests/unit/test_canonical_ingress.py::"


def exercise(ctx):
    o = Ledger(ctx, "ingress-facts")
    with o.svc.running():
        bot = o.account("8000")
        for scene in (interrupted, contradicted, raced, retired, own):
            scene(o, bot)
    return {"events": o.rows("SELECT count(*) FROM events")[0][0]}


def stored(o, frame):
    """The rows that hold this message, with the text each kept."""
    return [(event, "".join(s.get("text", "") for s in json.loads(envelope)["segments"])) for event, envelope in
            o.rows("SELECT id,envelope FROM events WHERE source_key=? ORDER BY id", frame["source"])]


def interrupted(o, bot):
    who = o.person()
    frame = o.frame(who, "fenced", bot, native_id="fence-1")
    before = [o.rows("SELECT count(*) FROM " + table) for table in ("events", "entries", "history_items")]
    # The message's row is written before its native number, so this fails inside the admitting transaction.
    o.write(lambda db: db.execute("CREATE TRIGGER fixture_fence BEFORE INSERT ON event_locators"
                                  " BEGIN SELECT RAISE(ABORT,'fixture fence'); END"))
    o.record(frame, ok=False)
    after = [o.rows("SELECT count(*) FROM " + table) for table in ("events", "entries", "history_items")]
    o.write(lambda db: db.execute("DROP TRIGGER fixture_fence"))
    o.ctx.equal("an admission that fails half way leaves no message, conversation or history", (stored(o, frame), after),
                ([], before))
    event = o.record(frame)
    o.ctx.equal("the same message is then admitted once, however often it comes", (o.record(frame), stored(o, frame)),
                (event, [(event, "fenced")]))
    o.ctx.witness(INGRESS + "test_fence_failpoint_is_same_immediate_and_receipt_dedupe",
                  "an admission that fails half way leaves no message, conversation or history",
                  "the same message is then admitted once, however often it comes")


def contradicted(o, bot):
    who = o.person()
    frame = o.frame(who, "original-body", bot, native_id="ingress-conflict-1")
    event = o.record(frame)
    said = o.record({**frame, "segments": [text("tampered-body")]}, ok=False)
    o.ctx.equal("another text under a stored message's key is refused, unquoted, and the first text stays",
                ("tampered" in said, stored(o, frame)), (False, [(event, "original-body")]))
    o.ctx.witness(INGRESS + "test_canonical_ingress_content_conflict_keeps_original",
                  "another text under a stored message's key is refused, unquoted, and the first text stays")
    frame = o.frame(who, "payload", bot, native_id="ingress-payload-1")
    event = o.record(frame)
    # The text is the same; what else the message is made of, or when it was sent, is not.
    o.record({**frame, "segments": [text("payload"), media("image")]}, ok=False)
    o.record({**frame, "segments": [text("two")]}, ok=False)
    o.ctx.equal("other segments under a stored message's key are refused", stored(o, frame), [(event, "payload")])
    o.record({**frame, "occurred": frame["occurred"] + 60_000, "observed": frame["observed"] + 120_000}, ok=False)
    o.ctx.equal("another sending time under a stored message's key is refused",
                (stored(o, frame), o.rows("SELECT occurred_at FROM events WHERE id=?", event)),
                ([(event, "payload")], [(frame["occurred"],)]))
    o.ctx.witness(INGRESS + "test_canonical_ingress_segments_or_occurred_at_conflict_fails_closed",
                  "other segments under a stored message's key are refused",
                  "another sending time under a stored message's key is refused")


def raced(o, bot):
    who = o.person()
    frame = o.frame(who, "race-winner", bot, native_id="ingress-race-1")
    command = [*o.svc.checked_argv(), "operator", "ingress", "record", json.dumps(frame)]
    together = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(6)]
    answers = [process.communicate(timeout=20)[0] for process in together]
    o.ctx.equal("copies of one message sent at once are all accepted", [p.returncode for p in together], [0] * 6)
    kept = stored(o, frame)
    o.ctx.equal("they are one message, and each answer names it",
                (len(kept), {json.loads(answer)["event"] for answer in answers}), (1, {kept[0][0]}))
    o.record({**frame, "segments": [text("race-loser")]}, ok=False)
    o.ctx.equal("a later copy with another text is refused and leaves one message with one native number",
                (stored(o, frame), o.rows("SELECT count(*) FROM event_locators WHERE native_id='ingress-race-1'")),
                ([(kept[0][0], "race-winner")], [(1,)]))
    o.ctx.witness(INGRESS + "test_canonical_ingress_race_rereads_winner",
                  "copies of one message sent at once are all accepted",
                  "they are one message, and each answer names it",
                  "a later copy with another text is refused and leaves one message with one native number")


def authors(o, read, events):
    rows = {row["event_id"]: (row["author_kind"], row["person_id"], row["author_presence_id"])
            for row in read(limit=50)["events"]}
    return [rows[event] for event in events]


def retired(o, bot):
    reader = o.person()
    read = o.reader(reader, o.say(reader, "hello", bot, 3101, accept=True))
    mine = o.account("8001")
    yuki = ("yuki", None, mine["assignment"])
    before = o.frame(mine, "before", bot, 3101, native_id="before-retirement")
    first = o.record(before)
    o.ctx.equal("another of Yuki's accounts speaking in a group is Yuki, not a person or a stranger's bot",
                authors(o, read, [first]), [yuki])
    o.at += 1000
    o.op("account", "enabled", mine["assignment"], "false", o.at)
    again = o.record(before)
    second = o.say(mine, "after", bot, 3101, native_id="after-retirement")
    third = o.say(mine, "after again", bot, 3101, native_id="after-binding-created")
    o.ctx.equal("retired, it is still Yuki in what it said before and says after, and makes no person",
                (again, authors(o, read, [first, second, third])), (first, [yuki] * 3))
    o.ctx.equal("a search for Yuki's messages finds them",
                ids(read(view="search", author_kind="yuki", order="oldest")), [first, second, third])
    o.ctx.equal("the retired account keeps its number and has no person",
                o.rows("SELECT a.native,s.kind,s.status,s.original_person FROM accounts a JOIN assignments s"
                       " ON s.account_id=a.id WHERE a.id=?", mine["account"]), [("8001", "self", "disabled", None)])
    o.ctx.witness(INGRESS + "test_retired_presence_sender_becomes_person_without_rewriting_history",
                  "another of Yuki's accounts speaking in a group is Yuki, not a person or a stranger's bot",
                  "retired, it is still Yuki in what it said before and says after, and makes no person",
                  "the retired account keeps its number and has no person")


def own(o, bot):
    reader = o.person()
    read = o.reader(reader, o.say(reader, "hello", bot, 3102, accept=True))
    for enabled, native in ((False, "8011"), (True, "8012")):
        mine = o.account(native)
        if not enabled:
            o.at += 1000
            o.op("account", "enabled", mine["assignment"], "false", o.at)
        state = "enabled" if enabled else "disabled"
        o.op("account", "open", "qq", "ledger", native, 1, "--person", reader["person"], "--start", 1, ok=False,
             why="giving a person Yuki's own %s account" % state)
        said = o.say(mine, "still mine", bot, 3102)
        name = "Yuki's own %s account stays hers: it goes to no person, and what it says is hers" % state
        o.ctx.equal(name, (o.rows("SELECT kind,original_person FROM assignments WHERE account_id=?", mine["account"]),
                           authors(o, read, [said])), ([("self", None)], [("yuki", None, mine["assignment"])]))
        o.ctx.witness(INGRESS + "test_ensure_person_only_conflicts_with_current_presence[%s]" % enabled, name,
                      "giving a person Yuki's own %s account rejects" % state)
