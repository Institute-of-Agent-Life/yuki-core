"""An account that proves itself with a code joins the person the code is of, and where that person is written to of
Yuki's own accord goes with them, as the original's own tests have it."""
import json
import uuid

CLIENT = "tests/integration/test_client_person_identity.py::"
ROUTES = "tests/unit/test_person_merge_routes.py::"
MERGED = "身份已合并，原入口、会话和执行记录继续保留。"
JOINED = "账号已绑定到目标身份。"
UNUSABLE = "绑定码或当前身份不可用；码只可使用一次，过期后失效。"


def key():
    return str(uuid.uuid4())


def answered(o, event):
    """What a typed command says."""
    found = o.until(lambda: o.rows(
        "SELECT o.payload FROM memory_command_events c JOIN operations o ON o.namespace=c.execution"
        " AND o.operation_id='memory-reply:'||c.event WHERE c.event=? AND o.target='send'", event))
    return json.loads(found[0][0])["text"]


def typed(o, account, text):
    """This account types a command in private; returns the answer."""
    mine, o.user = o.user, account
    try:
        return answered(o, o.human(text))
    finally:
        o.user = mine


def device_code(app, device):
    return app.ok("/client/v1/link-codes", device, dict(request_id=key(), purpose="chat"))["code"]


def apps(ctx, app):
    """`/ai link <code>` from one person's QQ account with the code of another person's App."""
    o, one, two = app.o, app.person("Claiming"), app.person("Claimed")
    (a, me_a), (b, me_b) = app.pair(one), app.pair(two)
    account = app.account("claim-1001", one)
    code = device_code(app, b)
    said = typed(o, account, "/ai link " + code)
    merged = "a code of another person's App typed in QQ makes the two one person, the App's"
    ctx.equal(merged, (said, app.get(one)["root"]), (MERGED, two))
    same = "each App keeps the person, binding and conversation it was paired with"
    ctx.equal(same, [(me["person_id"], me["source_person_id"], me["binding_id"], me["conversation_id"])
                     for me in (app.ok("/client/v1/me", device) for device in (a, b))],
              [(two, me["person_id"], me["binding_id"], me["conversation_id"]) for me in (me_a, me_b)])
    stage = "the QQ account keeps its binding and the person it was bound to"
    ctx.equal(stage, app.bound("claim-1001"), [(account["assignment"], one, "active")])
    again = "a code of the same person merges nobody and leaves the binding"
    ctx.equal(again, (typed(o, account, "/ai link " + device_code(app, b)), app.get(one)["root"], app.bound("claim-1001")),
              (JOINED, two, [(account["assignment"], one, "active")]))
    ctx.witness(CLIENT + "test_claim_account_merges_two_apps_without_changing_their_original_credentials",
                merged, same, stage, again)
    ctx.check("what was typed is kept without the code",
              not o.rows("SELECT 1 FROM events WHERE instr(envelope,?)", code)
              and o.rows("SELECT 1 FROM events WHERE instr(envelope,'/ai link sha256:')"))
    ctx.equal("a code that was used is refused, and so are two words",
              (typed(o, account, "/ai link " + code), typed(o, account, "/ai link one two")),
              (UNUSABLE, "用法：/ai link，或 /ai link <绑定码>。"))
    boss = app.account("claim-superuser", app.person("Superuser", admin=True))
    code = device_code(app, b)
    refused = typed(o, boss, "/ai link " + code)
    ctx.equal("a superuser's account is not taken into a person who is none, and the code stays unused",
              ("不能把超管身份并入对方" in refused, app.bound("claim-superuser")[0][1] != two,
               typed(o, app.account("claim-other", app.person("Other")), "/ai link " + code)), (True, True, MERGED))


def written_to(o, person):
    return o.rows("SELECT r.entry,r.enabled,v.revision FROM proactive_routes r JOIN proactive_versions v ON v.person=r.person"
                  " WHERE r.person=?", person)


def reachable(app, native, name):
    """Somebody with one QQ account and its private conversation."""
    who = app.person(name)
    account = app.account(native, who)
    event = app.hears(account, app.o.bot, "hello", accept=False)["event"]
    return who, account, app.o.rows("SELECT entry_id FROM events WHERE id=?", event)[0][0]


def routes(ctx, app):
    """Where a merged person is written to of Yuki's own accord: at their own place while it works or they paused it,
    else at the other one's if that works."""
    o = app.o
    cases = [("live", True), ("paused", False), ("missing", False), ("missing", True), ("disabled_binding", False),
             ("disabled_binding", True)]
    for by in ("admin", "claim"):
        for number, (state, live) in enumerate(cases):
            if by == "claim" and not live:
                # A paused person is heard only by the QQ gateway: tests/harness/person_ingress.py `places`.
                continue
            case = "%s-%s-%s" % (by, state, live)
            source, source_account, source_entry = reachable(app, "route-%s-%d-s" % (by, number), "Source " + case)
            target, target_account, target_entry = reachable(app, "route-%s-%d-t" % (by, number), "Target " + case)
            o.op("main", "proactive-route", source, source_entry)
            if state != "missing":
                o.op("main", "proactive-route", target, target_entry)
            if state == "paused":
                o.op("main", "proactive-route", target)
            if state == "disabled_binding":
                # Later than what was already heard from it.
                o.op("account", "enabled", target_account["assignment"], "false", 1000)
            if not live:
                app.enabled(source, False)
            before, request = written_to(o, target), key()
            if by == "admin":
                first = app.control("write", "person.merge", id=source, to_person=target, request_id=request)
                done = (first["person_id"], first["replay"])
            else:
                code = o.op("personal", "issue", target, key(), "chat")["code"]
                done = (typed(o, source_account, "/ai link " + code), app.get(source)["root"])
            whole = "the two people are one: " + case
            ctx.equal(whole, done, (target, False) if by == "admin" else (MERGED, target))
            if state in ("live", "paused"):
                expected = before
            elif live:
                expected = [(source_entry, 1, 1 if state == "missing" else before[0][2] + 1)]
            else:
                expected = []
            place = "the person is written to at their own place, else at the one that works, else nowhere: " + case
            ctx.equal(place, (written_to(o, target), written_to(o, source)), (expected, []))
            if by == "admin":
                repeated = app.control("write", "person.merge", id=source, to_person=target, request_id=request)
                again = (repeated["replay"], repeated["person_id"])
            else:
                again = typed(o, source_account, "/ai link " + code)
            once = "the same request again changes nothing: " + case
            ctx.equal(once, (again, written_to(o, target)), ((True, target) if by == "admin" else UNUSABLE, expected))
            ctx.witness(ROUTES + "test_merge_keeps_live_target_or_inherits_only_available_source[%s]" % case, whole, place, once)


def transferred(ctx, app):
    """An operator gives an account of a merged person to somebody else."""
    o = app.o
    one, account, entry = reachable(app, "claim-moved", "Account's owner")
    event = o.rows("SELECT id,raw_actor,envelope FROM events WHERE entry_id=?", entry)
    o.op("main", "proactive-route", one, entry)
    two, other = app.person("Who claims"), app.person("Who gets it")
    merged = "the account's person is taken into the code's"
    code = o.op("personal", "issue", two, key(), "chat")["code"]
    ctx.equal(merged, (typed(o, account, "/ai link " + code), app.get(one)["root"]), (MERGED, two))
    given = app.control("write", "binding.transfer", id=account["assignment"], to_person=other)
    moved = "the account is somebody else's under a new binding, and the old one ends with who it was bound to"
    ctx.equal(moved, (given["person_id"], app.bound("claim-moved")),
              (other, [(account["assignment"], one, "ended"), (given["binding_id"], other, "active")]))
    paused = "the merged person's route still names the old binding's conversation and is paused"
    ctx.equal(paused, [row[:2] for row in written_to(o, two)], [(entry, 0)])
    kept = "what was said before is still the first person's"
    ctx.equal(kept, o.rows("SELECT id,raw_actor,envelope FROM events WHERE id=?", event[0][0]), event)
    ctx.witness(CLIENT + "test_operator_transfer_pauses_current_root_route_without_moving_history", merged, moved, paused, kept)


def run(ctx, app):
    apps(ctx, app)
    routes(ctx, app)
    transferred(ctx, app)
