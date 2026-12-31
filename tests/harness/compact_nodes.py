"""Upstream's compaction scenes: which of the two compactions a turn buys, when, and what the next request carries."""
import json
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise

from tests.harness import capacity_nodes, compact_delivery, continuity_nodes, wake_rebase

from tests.harness.compact_rounds import (EXECUTION_CHECKPOINT, FAR, GOAL, KINDS, PUBLIC_CHECKPOINT, Rounds, calls_of,
                                          followed_below, kinds, recorded, times)

CHOICE = "tests/integration/test_compact_trigger_choice_e2e.py::"
AGAIN = "tests/integration/test_execution_compact_retrigger_e2e.py::"
ESTIMATE = "tests/integration/test_token_estimate_calibration_e2e.py::"
CURRENT = "tests/unit/test_current_context_compaction.py::"
SETTING = "tests/unit/test_compact_trigger_configuration.py::"
CONTINUITY = "tests/integration/test_execution_continuity_e2e.py::"
MIDDLE = "tests/integration/test_public_compact_mid_round_e2e.py::"
ENTRIES = ("ordinary", "work")
# About 33k estimated tokens: one such round alone exceeds the trigger of the scenes that use it.
LARGE = "long part; " * 9000
LARGE_TRIGGER = 30000
ROUND = "round detail; " * 300


def heads(sends):
    return [text.split()[0] for text in sends]


def published(r, play):
    """The public compactions of the turn: what became of each, and how often each was paid for."""
    return r.d.rows("SELECT j.state,j.summary,(SELECT count(*) FROM model_attempts WHERE logical=j.logical) "
                    "FROM compact_jobs j WHERE j.execution=?", play["execution"])


def private(r, play):
    return r.d.rows("SELECT j.state,j.summary,j.work IS NOT NULL,(SELECT count(*) FROM model_attempts "
                    "WHERE logical=j.logical) FROM exec_compacts j WHERE j.execution=?", play["execution"])


def spent(r, play):
    """The Works of the turn, with the requests each was charged for."""
    return r.d.rows("SELECT w.status,(SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation "
                    "WHERE a.execution=r.execution) FROM work_nodes w JOIN work_runs r ON r.work=w.id "
                    "WHERE r.execution=?", play["execution"])


def rebased(facts, bought):
    """The bought request belongs to the chain it compacts, and publishing it starts the next."""
    before, compact, after = facts[bought - 1:bought + 2]
    return (compact["chain"], after["chain"]) == (before["chain"], compact["logical"])


def choice(ctx, r, entry):
    """T1, T2, T3 and T6 of upstream's file."""
    kind, tag = r.kind, f"[{r.kind}-{entry}]"
    label = f"{kind} {entry}: "

    sends = [f"PART_{n} " + ROUND for n in range(1, 7)]
    play = r.play(entry, sends, offset=6000,
                  history=[f"HISTORY_{n} earlier discussion; " + "fact; " * 1200 for n in range(8)])
    round_, trigger = play["round"], play["trigger"]
    once = label + "public history near the trigger buys one public compaction and no private one"
    ctx.equal(once, (round_[0]["estimate"] < trigger, kinds(round_).count("public_compact"),
                     kinds(round_).count("execution_compact"), followed_below(round_, trigger)), (True, 1, 0, True))
    after = round_[kinds(round_).index("public_compact") + 1:]
    below = label + "every request after the public compaction, the next turn's too, stays below the trigger"
    ctx.equal(below, (all(fact["estimate"] < trigger for fact in after + play["next"]), kinds(play["next"])),
              (True, ["main"]))
    kept = label + "the checkpoint is the public one, each part arrives once, and each request is recorded by its kind"
    ctx.equal(kept, (published(r, play), play["delivered"], recorded(play["probe"], round_, play["next"])),
              ([("published", PUBLIC_CHECKPOINT, 1)], heads(sends), True))
    ctx.witness(CHOICE + "test_public_history_near_trigger_buys_one_public_compact" + tag, once, below, kept)

    remark = "HISTORY_0 a short earlier remark."
    play = r.play(entry, [f"PART_{n} " + "long private detail; " * 1500 for n in range(1, 7)], history=[remark],
                  offset=25000, private=True)
    round_, trigger = play["round"], play["trigger"]
    skipped = label + "a private tail the public compaction cannot relieve goes to the private one alone"
    ctx.equal(skipped, (kinds(round_).count("public_compact"), kinds(round_).count("execution_compact") >= 1,
                        followed_below(round_, trigger), published(r, play), play["delivered"],
                        recorded(play["probe"], round_, play["next"])), (0, True, True, [], [], True))
    line = label + "the public history stays in every later request, once"
    ctx.equal(line, {times(fact, remark) for fact in round_[1:] + play["next"] if fact["kind"] == "main"}, {1})
    ctx.witness(CHOICE + "test_large_private_tail_skips_public_compact_for_execution_compact" + tag, skipped, line)

    play = r.play(entry, ["PART_1 " + "one very large private detail; " * 4000], history=[remark], offset=20000,
                  private=True)
    round_ = play["round"]
    alone = label + "a round neither compaction can bring below the trigger goes on without one, on its chain"
    ctx.equal(alone, (any(fact["estimate"] >= play["trigger"] for fact in round_), set(kinds(round_)),
                      len({fact["chain"] for fact in round_}), play["delivered"]), (True, {"main"}, 1, []))
    ctx.witness(CHOICE + "test_no_compaction_when_neither_can_reach_below_trigger" + tag, alone)

    play = r.play(entry, [f"PART_{n} " + "中文工作细节记录，" * 200 for n in range(1, 11)],
                  history=["HISTORY_0 先前的一句简短讨论。"], offset=12000, usage=0.6, private=True)
    round_, trigger = play["round"], play["trigger"]
    first = next((n for n, fact in enumerate(round_) if fact["kind"] != "main"), None)
    ctx.check(label + "the round grows until it is compacted", first is not None and first > 1)
    prior = round_[:first]
    read = [prior[0]["estimate"]] + [a["usage"] + b["estimate"] - a["estimate"] for a, b in pairwise(prior)]
    crossed = [n for n, fact in enumerate(prior) if fact["estimate"] >= trigger]
    growth = max(b["estimate"] - a["estimate"] for a, b in pairwise(prior))
    real = label + "the trigger reads the chain's last real usage and what was added since, not the estimate"
    ctx.equal(real, (bool(crossed) and crossed[0] < first - 1, all(value < trigger for value in read),
                     prior[-1]["usage"] + growth >= trigger, followed_below(round_, trigger), play["delivered"]),
              (True, True, True, True, []))
    ctx.witness(CHOICE + "test_trigger_uses_previous_real_usage_on_the_same_chain" + tag, real)


def by_hand(ctx, r):
    """T4: a trigger below the fixed prefix refuses every automatic public compaction; one asked for is still made."""
    r.group += 1
    r.trigger(FAR)
    for n in range(3):
        r.turn(f"HISTORY_{n} shared earlier discussion.", r.quiet, r.group)
    probe = r.turn("PROBE: no reply needed.", r.quiet, r.group)
    r.trigger(probe[0]["estimate"] - 10**4)
    said = len(r.sent)
    bought = r.turn("/ai compact", r.quiet, r.group, command=True)
    r.d.until(lambda: len(r.sent) > said)
    asked = r.kind + ": a compaction asked for by hand is made whatever the trigger"
    ctx.equal(asked, (kinds(bought), r.d.rows("SELECT j.state,j.summary FROM compact_jobs j JOIN compact_manual m ON "
                                              "m.execution=j.execution JOIN events e ON e.id=m.event "
                                              "WHERE e.source_key=?", r.said), r.sent[said:]),
              (["public_compact"], [("published", PUBLIC_CHECKPOINT)], [(r.group, "已压缩当前会话的公共上下文。")]))
    ctx.witness(CHOICE + f"test_manual_compact_ignores_the_automatic_precheck[{r.kind}]", asked)


def hard(ctx, r):
    """T5: a request above the hard capacity is compacted although the provider counted half of it."""
    history = [f"HISTORY_{n} earlier discussion; " + "fact; " * 1200 for n in range(8)]
    sends = [f"PART_{n} " + "round detail; " * 600 for n in range(1, 5)]
    # The same conversation up to the round, under no limit, says what the prefix is.
    with r.running():
        r.group += 1
        r.trigger(FAR)
        for text in history:
            r.turn(text, r.quiet, r.group)
        capacity = r.turn("PROBE: no reply needed.", r.quiet, r.group)[0]["estimate"] + 4000
    with r.running(f"max_input_tokens={capacity}\n"):
        play = r.play("ordinary", sends, history=history, trigger=FAR, usage=0.5)
    round_ = play["round"]
    bought = next((n for n, kind in enumerate(kinds(round_)) if kind != "main"), None)
    ctx.check(r.kind + ": the hard capacity is met by a compaction", bought is not None and bought > 0)
    mains = [fact for fact in round_ if fact["kind"] == "main"]
    growth = max(b["estimate"] - a["estimate"] for a, b in pairwise(mains) if a["chain"] == b["chain"])
    fits = r.kind + ": real usage below the hard capacity does not let a request above it through"
    ctx.equal(fits, (all(fact["estimate"] <= capacity for fact in mains),
                     round_[bought - 1]["usage"] + growth < capacity, play["delivered"]), (True, True, heads(sends)))
    ctx.witness(CHOICE + f"test_real_usage_does_not_relax_hard_capacity[{r.kind}]", fits)


def retrigger(ctx, r, entry):
    """R1 and R2: the private compaction runs only when it can bring the request below the trigger, and then once."""
    skip, tag, label = int(entry == "work"), f"[{entry}]", f"a round in progress, {entry}: "
    sends = [f"PART_{n} " + LARGE for n in range(1, 7)]
    play = r.play(entry, sends, trigger=LARGE_TRIGGER)
    round_ = play["round"]
    none = label + "nothing is bought while neither compaction reaches below the trigger"
    ctx.equal(none, (all(fact["estimate"] >= LARGE_TRIGGER for fact in round_[skip + 1:]), kinds(round_),
                     len({fact["chain"] for fact in round_}), private(r, play), published(r, play)),
              (True, ["main"] * (len(sends) + 1 + skip), 1, [], []))
    kept = label + "the provider's own state is carried on and every part is delivered"
    ctx.equal(kept, (all("signature-" in fact["raw"] for fact in round_[skip + 1:]), play["delivered"],
                     spent(r, play)), (True, heads(sends), [("active", len(round_))] * skip))
    later = label + "the next turn begins with the public compaction of those parts"
    ctx.equal(later, (kinds(play["next"])[:2], play["next"][1]["estimate"] < LARGE_TRIGGER,
                      recorded(round_, play["next"])), (["public_compact", "main"], True, True))
    ctx.witness(AGAIN + "test_round_that_cannot_compact_below_trigger_continues_without_compaction" + tag,
                none, kept, later)

    sends = ["PART_1 " + LARGE, "PART_2 short", "PART_3 short", "PART_4 short"]
    play = r.play(entry, sends, trigger=LARGE_TRIGGER)
    round_ = play["round"]
    bought = kinds(round_).index("execution_compact")
    once = label + "one private compaction, once the large round has been observed"
    large = round_[bought - 1]
    ctx.equal(once, (kinds(round_).count("public_compact"), kinds(round_).count("execution_compact"),
                     large["kind"], large["estimate"] >= LARGE_TRIGGER, rebased(round_, bought),
                     all(fact["estimate"] < LARGE_TRIGGER for fact in round_[bought + 1:])),
              (0, 1, "main", True, True, True))
    paid = label + "it is paid for once, on the turn's own account, and no part is sent again"
    ctx.equal(paid, (private(r, play), play["delivered"], recorded(round_), spent(r, play)),
              ([("published", EXECUTION_CHECKPOINT, skip, 1)], heads(sends), True, [("active", len(round_))] * skip))
    ctx.witness(AGAIN + "test_compaction_that_reaches_below_trigger_runs_once_in_the_round" + tag, once, paid)


def retained(ctx, r, entry):
    """R3: the soft rule never replaces the known hard capacity failure."""
    skip = int(entry == "work")
    play = r.play(entry, ["PART_1 " + LARGE, "PART_2 never reached"], trigger=LARGE_TRIGGER)
    round_ = play["round"]
    held = f"a round the hard capacity cannot hold, {entry}: only the public history is compacted, and the turn stops"
    ctx.equal(held, (kinds(round_), play["delivered"], published(r, play), private(r, play), r.d.rows(
        "SELECT x.state,t.diagnostic FROM main_turns t JOIN executions x ON x.id=t.execution WHERE x.id=?",
        play["execution"])), (["main"] * (1 + skip) + ["public_compact"], ["PART_1"],
                              [("published", PUBLIC_CHECKPOINT, 1)], [], [("held", "model_request_capacity")]))
    charged = f"a round the hard capacity cannot hold, {entry}: its requests are charged once"
    ctx.equal(charged, spent(r, play), [("active", len(round_))] * skip)
    ctx.witness(AGAIN + f"test_hard_capacity_the_retained_round_cannot_fit_keeps_capacity_failure[{entry}]",
                held, charged)


def middle(ctx, r, entry):
    """A round that crosses the trigger compacts the public history once, whatever the protocol keeps of its own."""
    skip, label = int(entry == "work"), f"{r.kind} {entry}, crossing in the round: "
    sends = [f"PART_{n} " + ROUND for n in range(1, 7)]
    play = r.play(entry, sends, probe="Please record this.", offset=13500,
                  seed="HISTORY_FACT shared earlier discussion; " * 830)
    round_, trigger = play["round"], play["trigger"]
    bought = kinds(round_).index("public_compact")
    before, following = heads(sends)[:bought - skip], play["next"][0]
    public, resumed = round_[bought:bought + 2]

    def parts(fact):
        return [name for name in heads(sends) if name + " " in fact["raw"]]

    once = label + "one public compaction, no private one, and no request at or above the trigger"
    ctx.equal(once, (kinds(play["probe"]), "HISTORY_FACT" in round_[0]["raw"], kinds(round_), kinds(play["next"]),
                     all(fact["estimate"] < trigger for fact in round_ + play["next"] if fact["kind"] == "main")),
              (["main"] * 2, True, ["main"] * bought + ["public_compact"] + ["main"] * (len(sends) + 1 + skip - bought),
               ["main"], True))
    calls = calls_of(resumed["body"])
    evidence = [calls.get(f"part-{play['group']}-{n}", {}) for n in range(1, len(before) + 1)]
    portable = label + "the turn goes on from every earlier call and its result, without the provider's state"
    ctx.equal(portable, (rebased(round_, bought), "signature-" in resumed["raw"], bool(before), parts(resumed),
                         [(c.get("tool"), c.get("result"), name in c.get("arguments", "")) for c, name
                          in zip(evidence, before, strict=True)], r.kind == "chat" or evidence[-1].get("effect_key")),
              (True, False, True, before, [("send", True, True)] * len(before), True))
    shared = label + "the public compaction reads the shared history alone, and the next turn reads its checkpoint"
    ctx.equal(shared, ("signature-" in public["raw"], "HISTORY_FACT" in public["raw"], parts(public),
                       PUBLIC_CHECKPOINT in following["raw"], "HISTORY_FACT" in following["raw"], parts(following),
                       times(following, GOAL)), (False, True, [], True, False, heads(sends), 1))
    paid = label + "it is published and charged once, and each part is delivered once"
    ctx.equal(paid, (published(r, play), private(r, play), recorded(play["probe"], round_, play["next"]),
                     play["delivered"], spent(r, play)),
              ([("published", PUBLIC_CHECKPOINT, 1)], [], True, heads(sends), [("active", len(round_))] * skip))
    ctx.witness(MIDDLE + f"test_round_crossing_the_trigger_compacts_public_history_once[{r.kind}-{entry}]",
                once, portable, shared, paid)


# Upstream's sample lines, and the real rates it measured on production requests.
CJK = "今天的讨论记录已经整理好了大家看看还有什么需要补充的地方我们明天继续推进"
MIXED = "id=20261122 ts=1763800000 v2.1 ok #4096 see example.com/a/7 "


def replayed(body):
    """The prompt tokens a provider reports for a request, by upstream's measured rates."""
    said = [message.get("content") or "" for message in body["messages"]]
    said += [message.get("tool_call_id") or "" for message in body["messages"]]
    text = "".join(said)
    ascii_count = sum(map(str.isascii, text))
    declared = [{name: tool["function"][name] for name in ("name", "description", "parameters")}
                for tool in body["tools"]]
    return round(ascii_count / 2.24 + (len(text) - ascii_count) * 0.804 + 4 * len(body["messages"])
                 + len(json.dumps(declared, ensure_ascii=False).encode()) / 4.75)


def calibrated(ctx, name, ascii_count, cjk_count, expected, node):
    """A group chat that grows under the default trigger is compacted where upstream measured real usage to be.
    Its first lines come twenty to a message: the trigger reads tokens, and near it every message is one line, as
    upstream's are."""
    r = Rounds(ctx, "chat", "calibration-" + name)
    with r.running():
        r.group += 1
        line = (MIXED * (ascii_count // len(MIXED) + 1))[:ascii_count]
        line += (CJK * (cjk_count // len(CJK) + 1))[:cjk_count]
        sizes, first, lines = [], None, 0
        while first is None and lines < 400:
            count = 20 if not sizes or sizes[-1][1] < 80000 else 1
            text = "\n".join(f"{n:05d} {line}" for n in range(lines + 1, lines + count + 1))
            lines += count
            sizes += [(fact["kind"], fact["estimate"], fact["usage"])
                      for fact in r.turn(text, r.quiet, r.group, usage=replayed)]
            first = next((n for n, size in enumerate(sizes) if size[0] == "public_compact"), None)
        ctx.write(f"compact-calibration-{name}.json", sizes)
        ctx.check(f"a growing {name} chat is compacted under the default trigger", first is not None)
        before, bought, after = sizes[first - 1:first + 2]
        near = f"the default trigger compacts a growing {name} chat near upstream's real usage, never below it"
        ctx.equal(near, (before[0], 90000 < before[1] < 96000, bought[1] >= 96000 * 0.95, after[0], after[1] < 96000,
                         expected[0] <= bought[2] <= expected[1],
                         all(size >= used for kind, size, used in sizes if kind == "main")),
                  ("main", True, True, "main", True, True, True))
        ctx.witness(ESTIMATE + f"test_default_trigger_compacts_near_eighty_thousand_real_tokens[{node}]", near)
    return r


KEY = "context.compact_trigger_tokens"


def configured(ctx):
    """The trigger as a variable, then as each scope sets it in chat; a group never reads one person's own."""
    r = Rounds(ctx, "chat", "settings")

    def value(scope="", group=None):
        return r.config_command(f"get {KEY} {scope}".strip(), group).splitlines()[0].removeprefix(KEY + " = ")

    for given in ("2097153", "1", None):
        with r.running(**{"CONTEXT_COMPACT_TRIGGER_TOKENS": given} if given else {}):
            bound = f"a trigger of {given} in the environment is taken as it is" if given \
                else "without one in the environment the trigger is 96000"
            ctx.equal(bound, value(), given or "96000")
            ctx.witness(SETTING + "test_compact_trigger_environment_and_domain_have_only_positive_bound"
                        f"[{given}]", bound)
    with r.running():
        authority(ctx, r)
        zero = r.config_command(f"set {KEY} 0")
        refused = "a trigger of 0 is refused in chat and nothing is stored"
        ctx.equal(refused, ("没有修改" in zero, "已立即生效" in zero, value(),
                            r.d.rows("SELECT count(*) FROM config_overrides WHERE key=?", KEY)),
                  (True, False, "96000", [(0,)]))
        ctx.witness(SETTING + "test_hot_trigger_rejects_nonpositive_values", refused)

        # Between the person's 70000 and the default trigger, so only the person's own value would compact it.
        group = r.group = r.group + 1
        for where in (group, None):
            for n in range(3):
                r.turn(f"HISTORY_{n} " + "fact; " * 10000, r.quiet, where)
        own = "user " + r.admin
        r.config_command(f"set {KEY} 2097153")
        r.config_command(f"set {KEY} 1 group current", group)
        r.config_command(f"set {KEY} 70000 {own}")
        scoped = "everybody, a group and a person each have the trigger set for them, at once"
        ctx.equal(scoped, (value(), value("group current", group), value(own)), ("2097153", "1", "70000"))
        there = r.turn("In the group.", r.quiet, group)
        alone = r.turn("In private.", r.quiet)
        r.config_command(f"unset {KEY} group current", group)
        after = r.turn("In the group again.", r.quiet, group)
        shared = "a person's own trigger compacts their private chat and never the group's, with or without the group's"
        ctx.equal(shared, ([(kinds(facts), facts[0]["estimate"] > 70000) for facts in (there, after)], kinds(alone)),
                  ([(["main"], True)] * 2, ["public_compact", "main"]))
        back = "without its own trigger the group has everybody's again, at once"
        ctx.equal(back, (value("group current", group), value(own)), ("2097153", "70000"))
        ctx.witness(SETTING + "test_hot_trigger_uses_existing_scope_owners_and_reverts_without_restart",
                    scoped, shared, back)
        named(ctx, r)
    return r


def authority(ctx, r):
    """Anyone compacts their own private chat by hand; a group's only an administrator does."""
    group = r.group = r.group + 1
    for where in (None, group):
        r.turn("public decision", r.quiet, where)
    for where, admin, node in ((None, False, "None-1001-True"), (group, False, "2001-1001-False"),
                               (group, True, "2001-9000-True")):
        r.d.svc.command("operator", "person", "set-admin", r.admin, "true" if admin else "false")
        said = len(r.sent)
        bought = r.turn("/ai compact decisions", r.quiet, where, command=True)
        r.d.until(lambda: len(r.sent) > said)
        allowed = where is None or admin
        place, who = "in a group" if where else "in private", "an administrator" if admin else "anyone"
        label = f"/ai compact {place} by {who}: "
        told = label + ("one request and one answer" if allowed else "refused for want of authority, nothing bought")
        ctx.equal(told, (kinds(bought), len(r.sent) - said, r.sent[said][1] == "已压缩当前会话的公共上下文。",
                         "权限不足" in r.sent[said][1]),
                  (["public_compact"] * allowed, 1, allowed, not allowed))
        names = [told]
        if allowed:
            messages = [message["content"] or "" for message in bought[0]["body"]["messages"]]
            names.append(label + "it reads the public history and the focus, not the command")
            ctx.equal(names[1], (any("public decision" in text for text in messages),
                                 any("/ai compact" in text for text in messages[1:]), "decisions" in messages[-1]),
                      (True, False, True))
        ctx.witness(CURRENT + f"test_manual_compact_uses_public_main_and_existing_authority[{node}]", *names)


def named(ctx, r):
    """The model's start after the Host admitted the request names that Work; it never accepts a second one."""
    steps = [("set_short_note", {"slot": 1, "text": "first"}, "first"),
             ("manage_task", {"action": "start", "goal": "模型自己的目标"}, "late"),
             ("manage_task", {"action": "update", "goal": "传输报告到本人电脑"}, "rename")]
    left = iter(steps)

    def respond(body, kind):
        call = next(left, None)
        return ("", call) if call else ("done", None)
    before = {row[0] for row in r.d.rows("SELECT id FROM work_nodes")}
    facts = r.turn("开始", respond)
    works = [row for row in r.d.rows("SELECT w.id,w.status,w.goal,a.admission FROM work_nodes w "
                                     "JOIN work_accept_sources a ON a.work=w.id") if row[0] not in before]
    late = next(json.loads(message["content"]) for message in facts[2]["body"]["messages"]
                if message.get("tool_call_id") == "late")
    one = "a start after the Host admitted the request answers with that Work, running, and accepts no second one"
    ctx.equal(one, (len(works), late.get("work_id") == works[0][0], late.get("status")), (1, True, "running"))
    goal = "the Host's Work ends completed under the goal the model gave it last, and all four requests are its own"
    ctx.equal(goal, (works[0][1:], kinds(facts), r.d.rows(
        "SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation "
        "JOIN work_runs w ON w.execution=a.execution WHERE w.work=?", works[0][0])),
              (("completed", "传输报告到本人电脑", "host"), ["main"] * 4, [(4,)]))
    ctx.witness(CONTINUITY + "test_explicit_accept_after_host_admission_does_not_create_second_work", one, goal)


def protocol(ctx, kind):
    r = Rounds(ctx, kind)
    with r.running():
        for entry in ENTRIES:
            middle(ctx, r, entry)
            if kind in ("chat", "deepseek"):
                choice(ctx, r, entry)
            if kind == "responses":
                retrigger(ctx, r, entry)
        if kind in ("chat", "deepseek"):
            by_hand(ctx, r)
    if kind in ("chat", "deepseek"):
        hard(ctx, r)
    if kind == "responses":
        with r.running("max_input_tokens=40000\n"):
            for entry in ENTRIES:
                retained(ctx, r, entry)
    return r


def scenes(ctx):
    """Each job has an owner, a store and a model of its own, so four of them run side by side, the longest first."""
    jobs = [(kind, protocol, kind) for kind in KINDS] + [
        *(("rebase-" + kind, wake_rebase.scene, kind) for kind in KINDS),
        ("calibration-chinese", calibrated, "chinese", 120, 300, (72000, 90000), "chinese-120-300-expected0"),
        ("calibration-mixed", calibrated, "mixed", 500, 250, (85000, 100000), "mixed-500-250-expected1"),
        ("continuity", continuity_nodes.scenes), ("delivery", compact_delivery.scenes), ("settings", configured),
        ("capacity", capacity_nodes.scenes), ("native-capacity", capacity_nodes.native)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = [(name, pool.submit(job, ctx, *args)) for name, job, *args in jobs]
        rounds = [(name, future.result()) for name, future in done]
    return {name: {"requests": r.calls, "groups": r.group - 700} for name, r in rounds}
