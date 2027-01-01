"""Upstream's scene of a Work that waits, over and over, while its conversation goes on: each wake begins at the public
composition the latest turn of the conversation saw, in each wire protocol."""
import json

from tests.harness.compact_rounds import FAR, Rounds, _sequence, kinds, recorded, strings

NODE = ("tests/integration/test_work_wake_rebase_e2e.py::"
        "test_paired_work_wake_starts_from_current_public_composition")
WAKES, ROUNDS = 4, 3
HISTORY = "HISTORY_FACT shared earlier discussion; " * 520
CHAT = "CHAT_FACT a later public exchange; " * 180
ROUND = "private round detail; " * 120
GOAL = "WORK_GOAL: hourly check"
# What the public history may grow by before it is compacted: the history and about two of the exchanges. Upstream's
# trigger is a number that fits its own fixed prefix.
ROOM = 11000
CONTEXT = "<runtime_context>\n"


def items(kind, body):
    """The request as an ordered list, the unit a provider keeps by prefix, without the marks that ask it to."""
    found = []
    for message in _sequence(kind, body):
        parts = message.get("parts") or [message]
        found += [{"role": message.get("role"), "part": part} for part in parts]

    def bare(value):
        if isinstance(value, dict):
            return {key: bare(part) for key, part in value.items() if key != "cache_control"}
        return [bare(part) for part in value] if isinstance(value, list) else value
    return bare(found)


def composition(kind, body):
    """What stands before the request's own runtime context."""
    found = items(kind, body)
    return found[:next(n for n, item in enumerate(found) if any(CONTEXT in text for text in strings(item)))]


def context(body):
    """The parts of the last runtime context, laid together."""
    said = [text for text in strings(body) if CONTEXT in text][-1]
    state = json.loads(said.split(CONTEXT, 1)[1].split("\n</runtime_context>", 1)[0])
    return {key: value for part in state.get("materials", [state]) for key, value in part.items()}


def rounds(phase, before=None):
    """A model that makes its private rounds and waits an hour, after a first call if there is one."""
    left = [before] if before else []
    left += [("set_short_note", {"slot": 1, "text": f"{phase} round {n} " + ROUND}, f"{phase}-r{n}")
             for n in range(1, ROUNDS + 1)]
    left = iter([*left, ("wait", {"for": [{"seconds": 3600}]}, f"{phase}-wait")])
    return lambda body, kind: ("", next(left))


def says(text, call):
    left = iter([("send", {"text": text}, call)])

    def respond(body, kind):
        step = next(left, None)
        return ("", step) if step else ("NO_REPLY", None)
    return respond


def scene(ctx, kind):
    r = Rounds(ctx, kind, "rebase-" + kind)
    phases = ["start", *(f"wake{n}" for n in range(1, WAKES + 1))]
    with r.running():
        r.trigger(FAR)
        seed = r.turn("Please record this.", says(HISTORY, "seed-history"))
        trigger = seed[0]["estimate"] + ROOM
        r.trigger(trigger)
        turns = [r.turn("Check this every hour.", rounds("start", (
            "manage_task", {"action": "start", "goal": GOAL}, "accept")))]
        (work,), = r.d.rows("SELECT id FROM work_nodes WHERE goal=?", GOAL)
        woken, seen, states = [], [], []
        for n in range(1, WAKES + 1):
            turns.append(r.turn(f"Unrelated question {n}.", says(f"CHAT_{n} " + CHAT, f"chat{n}")))
            seen.append(composition(kind, [f for f in turns[-1] if f["kind"] == "main"][-1]["body"]))
            woken.append(r.wake(work, rounds(f"wake{n}")))
            states += [status for status, in r.d.rows("SELECT status FROM work_nodes WHERE id=?", work)]
    begun, starts, unread, public = [], [], [], []
    chains = {fact["chain"] for fact in seed + turns[0]}
    for n, facts in enumerate(woken, 1):
        first = next(fact for fact in facts if fact["kind"] == "main")
        chains |= {fact["chain"] for fact in turns[n]}
        begun.append((first["chain"] not in chains, "signature-" in first["raw"]))
        chains |= {fact["chain"] for fact in facts}
        shared = seen[n - 1]
        starts.append((len(shared) > 1, items(kind, first["body"])[:len(shared)] == shared))
        unread.append([(call["call_id"], bool(call.get("effect_key")))
                       for call in context(first["body"]).get("unobserved_tool_round", {}).get("calls", [])])
        texts = [list(strings(fact["body"])) for fact in facts]
        own = list(strings(first["body"]))
        public.append((sum(GOAL in text for text in own if CONTEXT in text),
                       [f"{phase} round {k}" for phase in phases for k in range(1, ROUNDS + 1)
                        if any(f"{phase} round {k} private" in text for text in own)],
                       sum(text.count(f"CHAT_{n} ") for text in texts[0]),
                       max(sum(text.count(f"CHAT_{k} ") for text in said) for said in texts
                           for k in range(1, WAKES + 1))))
    every = [("the Work is open and waits again after each wake", states, ["active"] * WAKES),
             ("a wake is a new chain, with no state of an earlier one", begun, [(True, False)] * WAKES),
             ("its first request begins with what the latest turn of the conversation saw", starts,
              [(True, True)] * WAKES),
             ("the round the last run ended on is carried once, with its key", unread,
              [[(f"{phase}-wait", True)] for phase in phases[:-1]]),
             ("the goal is told once, no earlier round of its own is carried, and what was said meanwhile is there "
              "once", public, [(1, [], 1, 1)] * WAKES),
             ("no private compaction is bought and at most one public one a wake, the history having grown past the "
              "trigger", ([("execution_compact" in kinds(facts), kinds(facts).count("public_compact") < 2)
                           for facts in woken],
                          any("public_compact" in kinds(facts) for facts in turns + woken)),
              ([(False, True)] * WAKES, True)),
             ("each call ran once, and each request is on record as what it was",
              (sorted(r.d.rows("SELECT i.call_id,count(*) FROM model_tool_intents i JOIN work_runs w "
                               "ON w.execution=i.execution WHERE w.work=? AND i.call_id!='accept' GROUP BY i.call_id",
                               work)), recorded(seed, *turns, *woken)),
              (sorted((f"{phase}-{call}", 1) for phase in phases for call in ("r1", "r2", "r3", "wait")), True))]
    for what, actual, expected in every:
        ctx.equal(f"{kind}: {what}", actual, expected)
    ctx.witness(f"{NODE}[{kind}]", *(f"{kind}: {what}" for what, _, _ in every))
    ctx.write(f"wake-rebase-{kind}.json", {"trigger": trigger, "wakes": [
        [{key: fact[key] for key in ("kind", "estimate", "chain")} for fact in facts] for facts in woken]})
    return r
