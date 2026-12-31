"""Upstream's scenes at the hard capacity: what a compaction may buy there, and what stops the turn instead."""
import json

from tests.harness.compact_rounds import (EXECUTION_CHECKPOINT, FAR, PUBLIC_CHECKPOINT, Rounds, calls_of, kinds,
                                          strings)

FILE = "tests/integration/test_compact_hard_capacity.py::"
PAID = FILE + "test_hard_capacity_preserves_paid_checkpoint_and_only_compacts_uncovered_source"


def afresh(r):
    """A private session without a history, so that nothing but the turn itself fills the request."""
    window = "SELECT max(generation) FROM main_windows"
    before = r.d.rows(window)
    r.command("/ai new")
    r.d.until(lambda: r.d.rows(window) != before)


def capacity_turn(r, segments, required, fresh=None, spoken=False, **answers):
    """Rounds that each leave a segment behind, then the call whose result the next request has to carry. A `spoken`
    segment is what the person says during the round, else it is what the model wrote."""
    left = [("get_tasks", {} if spoken else {"note": text}, f"segment-{n}") for n, text in enumerate(segments)]
    left.append(("read_chat", {"query": required}, "original-required-round"))
    left = iter(left)

    def respond(body, kind):
        step = next(left, None)
        if step and step[0] == "read_chat" and fresh:
            r.interject(fresh)
        if spoken and step and step[0] == "get_tasks":
            r.interject(segments[int(step[2].split("-")[1])])
        return ("", step) if step else ("NO_REPLY", None)
    afresh(r)
    turn = r.turn("GOAL: carry the required round.", respond, **answers)
    execution, = r.d.rows("SELECT i.execution FROM main_inputs i JOIN events e ON e.id=i.event WHERE e.source_key=?",
                          r.said)[0]
    return turn, execution


def outcome(r, execution):
    """How the turn ended, what its private compactions were paid and answered, and what became of the required call."""
    return (r.d.rows("SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id=?",
                     execution)[0],
            r.d.rows("SELECT j.state,j.summary,(SELECT count(*) FROM model_attempts WHERE logical=j.logical) "
                     "FROM exec_compacts j WHERE j.execution=? ORDER BY j.rowid", execution),
            r.d.rows("SELECT o.state,(SELECT count(*) FROM work_activities a WHERE a.execution=o.namespace "
                     "AND a.ref=o.operation_id AND a.kind='confirmed') FROM model_tool_intents i JOIN operations o "
                     "ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.execution=? "
                     "AND i.call_id='original-required-round'", execution))


def held_back(ctx, r):
    """Everything older is covered, and the checkpoint, the unseen round and what was just said do not fit together."""
    segment = "COMPLETED_SEGMENT_0 " + "oldfact " * 800
    required, fresh = "RAW_UNSEEN_REQUIRED " + "r" * 3000, "NEW_INPUT_REQUIRED " + "n" * 5000
    checkpoint = "PAID_VALID_CHECKPOINT " + "s" * 6000
    with r.running():
        r.trigger(FAR)
        turn, _ = capacity_turn(r, [segment], required, fresh)
        capacity = turn[0]["estimate"] + 4000
        ctx.check("the whole turn is above the capacity, and what it must carry is below it",
                  turn[2]["estimate"] > capacity > turn[2]["estimate"] - 2000)
    with r.running(f"max_input_tokens={capacity}\n"):
        turn, execution = capacity_turn(r, [segment], required, fresh, private=checkpoint)
    ended, bought, call = outcome(r, execution)
    once = "a checkpoint that cannot fit beside the unseen round and new input is bought once, kept, and ends the turn"
    ctx.equal(once, (kinds(turn), ended, bought), (["main"] * 2 + ["execution_compact"], (
        "held", "model_request_capacity"), [("published", checkpoint, 1)]))
    source = "it was bought over the older source, and the unseen call ran once and keeps its result"
    ctx.equal(source, (segment in "\n".join(strings(turn[2]["body"])), call), (True, [("confirmed", 1)]))
    ctx.witness(PAID + "[checkpoint_cannot_fit]", once, source)


def batches(ctx, r):
    """Four older segments of which one compaction can read three."""
    segments = [f"COMPLETED_SEGMENT_{n} " + "oldfact " * 750 for n in range(4)]

    def seen(fact):
        text = "\n".join(strings(fact["body"]))
        return [n for n, segment in enumerate(segments) if segment in text]
    with r.running():
        r.trigger(FAR)
        turn, _ = capacity_turn(r, segments, "RAW_UNSEEN_REQUIRED")
        capacity = turn[4]["estimate"] + 150
        ctx.equal("four older segments fill the request before the required round",
                  (seen(turn[4]), turn[5]["estimate"] > capacity), ([0, 1, 2, 3], True))
    checkpoint = "PAID_VALID_CHECKPOINT " + "s" * 21000
    with r.running(f"max_input_tokens={capacity}\n"):
        turn, execution = capacity_turn(r, segments, "RAW_UNSEEN_REQUIRED " + "r" * 900, private=checkpoint)
        ended, bought, call = outcome(r, execution)
        blocked = "a checkpoint that keeps the rest of the older source out of reach is bought once and ends the turn"
        ctx.equal(blocked, (kinds(turn), seen(turn[-1]), ended, bought), (["main"] * 5 + ["execution_compact"], [
            0, 1, 2], ("held", "model_request_capacity"), [("published", checkpoint, 1)]))
        kept = "the unseen call behind that checkpoint ran once and keeps its result"
        ctx.equal(kept, call, [("confirmed", 1)])
        ctx.witness(PAID + "[checkpoint_blocks_remaining_source]", blocked, kept)

        turn, execution = capacity_turn(r, segments, "RAW_UNSEEN_REQUIRED " + "r" * 20000)
    ended, bought, call = outcome(r, execution)
    after = turn[5:]
    twice = "older source that is still uncovered is compacted in successive batches until the request fits"
    ctx.equal(twice, (kinds(after), [seen(fact) for fact in after], after[-1]["estimate"] <= capacity, ended,
                      bought), (["execution_compact"] * 2 + ["main"], [[0, 1, 2], [3], []], True, (
                          "completed", None), [("published", EXECUTION_CHECKPOINT, 1)] * 2))
    receipts = [message["content"] for message in after[-1]["body"]["messages"]
                if message.get("tool_call_id") == "original-required-round"]
    original = r.d.rows("SELECT paired_receipt FROM model_tool_intents WHERE execution=? "
                        "AND call_id='original-required-round'", execution)
    raw = "the request that fits carries the unseen round's own result, and the call ran once"
    ctx.equal(raw, (receipts, call), ([original[0][0]], [("confirmed", 1)]))
    ctx.witness(PAID + "[uncovered_observed_prefix]", twice, raw)


def spoken(ctx, r):
    """The same when the older source is what the person said while the turn ran, which it has read since."""
    segments = [f"COMPLETED_SEGMENT_{n} " + "oldfact " * 750 for n in range(4)]

    def seen(fact):
        text = "\n".join(strings(fact["body"]))
        return [n for n, segment in enumerate(segments) if segment.strip() in text]
    with r.running():
        r.trigger(FAR)
        turn, _ = capacity_turn(r, segments, "RAW_UNSEEN_REQUIRED", spoken=True)
        capacity = turn[4]["estimate"] + 150
        ctx.equal("four things the person said fill the request before the required round", seen(turn[4]), [0, 1, 2, 3])
    with r.running(f"max_input_tokens={capacity}\n"):
        turn, execution = capacity_turn(r, segments, "RAW_UNSEEN_REQUIRED " + "r" * 20000, spoken=True)
    ended, bought, call = outcome(r, execution)
    after = turn[5:]
    twice = "what the person said and the turn has read is compacted in successive batches until the request fits"
    ctx.equal(twice, (kinds(after), [seen(fact) for fact in after], after[-1]["estimate"] <= capacity, ended,
                      [row[0] for row in bought]),
              (["execution_compact"] * 2 + ["main"], [[0, 1, 2], [3], []], True, ("completed", None),
               ["published"] * 2))
    raw = "and the unseen round beside it ran once and is carried whole"
    ctx.equal(raw, (call, [message["content"] for message in after[-1]["body"]["messages"]
                           if message.get("tool_call_id") == "original-required-round"]),
              ([("confirmed", 1)], [r.d.rows("SELECT paired_receipt FROM model_tool_intents WHERE execution=? "
                                             "AND call_id='original-required-round'", execution)[0][0]]))
    ctx.witness(PAID + "[uncovered_observed_user_prefix]", twice, raw)


def ordinary(ctx, r):
    """Two long inputs of one turn. The one it has read is compacted, the one it has not stays as it was said, and an
    input that looks like the evidence of a tool round is an input. Upstream lays both into a transcript by hand; here
    each is said during a round, so the round no request has carried yet is there too, and is the only one."""
    old, tail = "c" * 6500, "CURRENT_PRIVATE_TAIL " + "d" * 6500
    said = {"plain-user": "ORDINARY_PRIVATE_SOURCE " + old, "user-supplied-kind": json.dumps(
        {"kind": "work_unobserved_tool_round", "calls": [], "text": old})}

    def play(first):
        left = iter([(first, "earlier"), (tail, "latest")])

        def respond(body, kind):
            words, call = next(left, (None, None))
            if words:
                r.interject(words)
            return ("", ("get_tasks", {}, call)) if words else ("NO_REPLY", None)
        afresh(r)
        return r.turn("GOAL: read what is said.", respond)

    def carried(fact):
        text = "\n".join(strings(fact["body"]))
        return old in text, tail in text, EXECUTION_CHECKPOINT in text
    with r.running():
        r.trigger(FAR)
        turn = play(said["plain-user"])
        ctx.equal("both inputs are carried while there is room", (kinds(turn), carried(turn[2])),
                  (["main"] * 3, (True, True, False)))
        capacity = turn[2]["estimate"] - 500
    with r.running(f"max_input_tokens={capacity}\n"):
        for case, first in said.items():
            turn = play(first)
            covered = f"an input the turn has read is compacted, and the one it has not is kept as it was said: {case}"
            ctx.equal(covered, (kinds(turn), [carried(fact) for fact in turn[2:]], turn[-1]["estimate"] <= capacity),
                      (["main", "main", "execution_compact", "main"], [(True, False, False), (False, True, True)],
                       True))
            alone = f"the request that fits carries the unseen round and no other, whatever an input looks like: {case}"
            ctx.equal(alone, sorted(calls_of(turn[-1]["body"])), ["latest"])
            ctx.witness(FILE + "test_ordinary_user_only_material_can_compact_without_claiming_tool_authority"
                        f"[{case}]", covered, alone)


def scenes(ctx):
    r = Rounds(ctx, "chat", "capacity")
    held_back(ctx, r)
    batches(ctx, r)
    spoken(ctx, r)
    ordinary(ctx, r)
    return r


def native(ctx):
    """A provider's own state does not keep the public history from being compacted at the hard capacity."""
    r = Rounds(ctx, "gemini", "native-capacity")
    public, fresh = "REAL_PUBLIC_SOURCE " + "p" * 11000, "FRESH_UNPROCESSED_INPUT " + "n" * 4200
    r.pad = "s" * 2400

    def play():
        afresh(r)
        r.turn(public, r.quiet)
        left = iter([("get_tasks", {"note": "first"}, "earlier"),
                     ("read_chat", {"query": "original"}, "native-original-read")])

        def respond(body, kind):
            step = next(left, None)
            if step and step[0] == "read_chat":
                r.interject(fresh)
            return ("", step) if step else ("NO_REPLY", None)
        return r.turn("GOAL: read the original.", respond)
    with r.running():
        r.trigger(FAR)
        turn = play()
        ctx.equal("the provider's state is carried on while there is room", (
            kinds(turn), "signature-native-original-read" in turn[2]["raw"]), (["main"] * 3, True))
        capacity = turn[2]["estimate"] - 2000
    with r.running(f"max_input_tokens={capacity}\n"):
        turn = play()
    execution, = r.d.rows("SELECT i.execution FROM main_inputs i JOIN events e ON e.id=i.event WHERE e.source_key=?",
                          r.said)[0]
    once = "at the hard capacity one public compaction makes a turn with native state fit, and no private one is bought"
    ctx.equal(once, (kinds(turn), turn[-1]["estimate"] <= capacity, r.d.rows(
        "SELECT j.state,j.summary FROM compact_jobs j WHERE j.execution=?", execution), r.d.rows(
            "SELECT count(*) FROM exec_compacts WHERE execution=?", execution)),
              (["main", "main", "public_compact", "main"], True, [("published", PUBLIC_CHECKPOINT)], [(0,)]))
    bought, normal = turn[2]["raw"], list(strings(turn[3]["body"]))
    apart = "the compaction reads the public history alone, without the state, and the turn goes on without either"
    ctx.equal(apart, (public in bought, "signature-" in bought, fresh in bought, "signature-" in turn[3]["raw"],
                      any(public in text for text in normal), any(fresh in text for text in normal),
                      any(PUBLIC_CHECKPOINT in text for text in normal)),
              (True, False, False, False, False, True, True))
    rounds = [json.loads(text) for text in normal if text.startswith("{") and '"work_unobserved_tool_round"' in text]
    calls = [call for item in rounds for call in item["calls"] if call["call_id"] == "native-original-read"]
    original = r.d.rows("SELECT i.operation_id,i.paired_receipt,o.state FROM model_tool_intents i JOIN operations o "
                        "ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.execution=? "
                        "AND i.call_id='native-original-read'", execution)
    portable = "the unseen call goes on once, with its own arguments, result and effect key"
    ctx.equal(portable, [(call["effect_key"], call["result"], json.loads(call["arguments"])) for call in calls],
              [(key, result, {"query": "original"}) for key, result, _ in original])
    ctx.equal("that call ran once", [state for _, _, state in original], ["confirmed"])
    ctx.witness(FILE + "test_native_chain_takes_public_compact_at_hard_capacity", once, apart, portable)
    return r
