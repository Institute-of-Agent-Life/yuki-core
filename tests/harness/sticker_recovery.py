"""Stickers whose turn, person, account, text or owner changes between the request and the picture.

The scenes of tests/harness/stickers.py run first, on the same owner and the same local stand-ins."""

import json
import os
import signal
import sqlite3
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from tests.harness.compact import call, reply
from tests.harness.stickers import (ADMISSION, CHAT, HAPPY, OTHER_KEY, RECOVERY, SOCIAL, Gateway, Stage, collecting,
                                    illustrating, outcomes, pictured, restarts, revoking)
from tests.peers.chat.recorder import Recorder

PUBLICATION = "tests/unit/test_sticker_publication_recovery.py::"
TWO = "第一句\n第二句"
SLOW = {"goal": "慢慢来 开心"}


def edit(stage, sql, *args):
    with closing(sqlite3.connect(stage.studio.data / "core.sqlite", timeout=10)) as db:
        db.execute(sql, args)
        db.commit()


def quiet(stage, seconds=0.8):
    """Ends whatever a turn still says to the model, until nothing has come for `seconds`."""
    since = time.monotonic()
    while time.monotonic() - since < seconds:
        if stage.http.wires.empty():
            time.sleep(0.05)
            continue
        _, answer = stage.o.wire(stage.http)
        reply(answer, "done")
        since = time.monotonic()


def renewed(stage):
    event = stage.say([{"type": "text", "data": {"text": "/ai new"}}])
    stage.o.until(lambda: stage.o.rows("SELECT 1 FROM main_controls WHERE event=?", event))


def deliver(stage, execution, operation, actor=None):
    return stage.o.op("social", "deliver", execution, operation, actor or stage.o.actor)


def texts_of(stage, execution, operation):
    return [row[0] for row in stage.o.rows("SELECT state FROM social_parts WHERE namespace=? AND operation_id=? "
                                           "ORDER BY ordinal", execution, operation)]


def page(stage, execution, size=100):
    """As many pictures again as one upstream page holds, all waiting on the same slow choice."""
    with closing(sqlite3.connect(stage.studio.data / "core.sqlite", timeout=10)) as db:
        def copy(table, where, args, **changes):
            names = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
            values = [f":{n}" if n in changes else f'"{n}"' for n in names]
            assert set(changes) <= set(names), (table, changes)
            db.execute(f"INSERT INTO {table}({','.join(chr(34) + n + chr(34) for n in names)}) "
                       f"SELECT {','.join(values)} FROM {table} WHERE {where}", {**args, **changes})

        operation, child = db.execute("SELECT operation_id,child FROM social_images WHERE namespace=?",
                                      (execution,)).fetchone()
        for index in range(size):
            asked, picture = f"page-{index}", f"page-{index}-image"
            of = "namespace=:run AND operation_id=:was"
            copy("operations", of, {"run": execution, "was": operation}, operation_id=asked, parent=None,
                 ordinal=None)
            copy("operations", of, {"run": execution, "was": child}, operation_id=picture, parent=asked)
            copy("social_plans", of, {"run": execution, "was": operation}, operation_id=asked)
            copy("social_images", of, {"run": execution, "was": operation}, operation_id=asked, child=picture)
        db.commit()


def crowded(ctx, stage):
    """A page of slow choices, and a text still leaving, hold up no other sticker."""
    o, gateway = stage.o, stage.gateway
    stage.hold(words="慢慢来")
    slow, _ = stage.once("慢的一张", {"sticker": SLOW})
    fast, _ = stage.once("快的一张", {"sticker": {"goal": "开心"}})
    passed = "a sticker still being chosen holds up no other"
    ctx.equal(passed, (stage.settled(fast)["state"], stage.image(slow)["state"]), ("confirmed", "pending"))
    page(stage, slow)
    o.until(lambda: len(stage.asked("select", "asked")) - len(stage.asked("select")) > 100)
    sent = len(gateway.sent)
    fast, _ = stage.once("一整页以后的一张", {"sticker": {"goal": "开心"}})
    crossed = "a sticker asked for after a whole page of waiting ones is sent before them"
    ctx.equal(crossed, (stage.settled(fast)["state"], len(gateway.sent) - sent, stage.image(slow)["state"],
                        o.rows("SELECT count(*) FROM social_images WHERE namespace=? AND state='pending'", slow)),
              ("confirmed", 1, "pending", [(101,)]))
    ctx.witness(RECOVERY + "test_pending_discovery_crosses_a_page_of_active_intents", crossed)

    # A text of two messages, each held at the gateway in turn, with the page still waiting.
    gateway.fate = lambda params: {} if pictured(params) else None
    execution = stage.ask("两句话配图")
    event, identity = stage.studio.event, stage.start_send({"text": TWO, "sticker": {"goal": "开心"}})
    o.until(lambda: len(gateway.held) == 1)
    other, _ = stage.once("别人的一张", {"sticker": {"goal": "开心"}}, group=True)
    independent = "a text still at the gateway holds up no other sticker"
    ctx.equal(independent, (stage.settled(other)["state"], stage.receipts(other), stage.receipts(execution)),
              ("confirmed", [("confirmed",)], []))

    def release():
        held, gateway.held = gateway.held, []
        for frame in held:
            gateway.answer(frame, {})

    pictures = len(gateway.images())
    release()
    o.until(lambda: gateway.held)
    time.sleep(0.6)
    waits = "a sticker waits until every message of its text has its outcome"
    ctx.equal(waits, (stage.image(execution)["state"], len(gateway.images()) - pictures), ("chosen", 0))
    release()
    stage.told(identity)
    stage.studio.event = event
    stage.close()
    ended = stage.settled(execution)
    last = "the sticker of a text of two messages comes after both, alone"
    ctx.equal(last, (ended["state"], len(gateway.images()) - pictures, pictured(gateway.sent[-1][1]),
                     gateway.texts()[-2:]), ("confirmed", 1, True, ["第一句", "第二句"]))
    ctx.witness(ADMISSION + "test_inflight_text_does_not_release_image_or_block_another_intent",
                independent, waits, last, crossed)
    gateway.fate = None
    edit(stage, "UPDATE social_images SET state='failed',error='page_removed' WHERE namespace=? "
                "AND operation_id LIKE 'page-%'", slow)
    stage.hold(False)
    released = "the slow sticker is sent once its choice comes"
    ctx.equal(released, stage.settled(slow)["state"], "confirmed")
    ctx.witness(RECOVERY + "test_slow_illustration_does_not_block_another_intent[selection]", passed, released)


def repeated(ctx, stage):
    """The same send asked for again: while it waits, from several callers, and after a failed store."""
    o, gateway = stage.o, stage.gateway
    stage.hold()
    sent, chosen = len(gateway.sent), len(stage.asked("select"))
    execution, said = stage.once("再问一次", HAPPY)
    operation = said["operation_id"]
    deliver(stage, execution, operation)
    ctx.equal("a send asked for again while its sticker waits sends no text again", len(gateway.sent) - sent, 1)
    stage.hold(False)
    woken = "a send asked for again while its sticker waits gives one choice and one sticker"
    ctx.equal(woken, (stage.settled(execution)["state"], len(gateway.sent) - sent, len(stage.asked("select")) - chosen),
              ("confirmed", 2, 1))
    ctx.witness(RECOVERY + "test_original_request_replay_wakes_its_persisted_pending_intent", woken,
                "a send asked for again while its sticker waits sends no text again")

    # Four callers of the picture's own send, with the picture at the gateway.
    gateway.fate = lambda params: None if pictured(params) else {}
    execution, _ = stage.once("图还在路上", HAPPY)
    o.until(lambda: gateway.held)
    image, sent = stage.image(execution), len(gateway.images())
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(subprocess.run, [*o.svc.checked_argv(), "operator", "social", "deliver", execution,
                                             image["delivery"], o.actor], capture_output=True, timeout=20)
                for _ in range(4)]
        answered = [job.result().returncode for job in jobs]
    during = "callers of a sticker already at the gateway are told it is there and send nothing"
    ctx.equal(during, (answered, stage.image(execution)["state"], len(gateway.images()) - sent), ([0] * 4, "sending", 0))
    gateway.release()
    versions = o.rows("SELECT count(*) FROM media_versions WHERE execution=? AND operation=?", execution, image["delivery"])
    shared = "every caller of one sticker shares one frozen file and one message"
    ctx.equal(shared, (stage.settled(execution)["state"], versions, len(gateway.images()) - sent), ("confirmed", [(1,)], 0))
    ctx.witness(RECOVERY + "test_two_illustration_owners_share_the_original_dispatch_claim", during, shared)
    ctx.witness(PUBLICATION + "test_two_illustration_owners_share_actual_manual_file_publication[False]", during, shared)

    # The store refuses the picture's record: the text it belongs to does not go without it.
    execution = stage.ask("记不下来")
    o.op("effect", "intent", execution, "unrecorded", o.actor, "external", "send", json.dumps(HAPPY, ensure_ascii=False),
         name="record a send whose sticker the store will refuse")
    sent = len(gateway.sent)
    edit(stage, "CREATE TRIGGER refuse_sticker BEFORE INSERT ON social_images BEGIN SELECT RAISE(ABORT,'injected'); END")
    o.svc.command("operator", "social", "deliver", execution, "unrecorded", o.actor, accepted=False,
                  name="a send whose sticker cannot be recorded is not sent")
    atomic = "a send whose sticker cannot be recorded leaves no text sent and nothing half recorded"
    ctx.equal(atomic, (len(gateway.sent) - sent, stage.image(execution), texts_of(stage, execution, "unrecorded")),
              (0, None, []))
    edit(stage, "DROP TRIGGER refuse_sticker")
    deliver(stage, execution, "unrecorded")
    after = "the same send goes whole once the store takes it"
    ctx.equal(after, (stage.settled(execution)["state"], len(gateway.sent) - sent), ("confirmed", 2))
    ctx.witness(ADMISSION + "test_failed_atomic_admission_does_not_dispatch_text_or_leave_orphan_intent", atomic, after)
    stage.close()

    # A list of waiting pictures that cannot be read for a while.
    gateway.fate = lambda params: {} if pictured(params) else None
    sent, chosen = len(gateway.images()), len(stage.asked("select"))
    execution = stage.ask("读不出来")
    identity = stage.start_send(HAPPY)
    o.until(lambda: gateway.held and (stage.image(execution) or {}).get("state") == "chosen")
    edit(stage, "UPDATE social_images SET emotion=x'ff' WHERE namespace=?", execution)
    gateway.release()
    stage.told(identity)
    stage.close()
    time.sleep(0.8)
    ctx.equal("nothing is sent while the waiting stickers cannot be read", len(gateway.images()) - sent, 0)
    edit(stage, "UPDATE social_images SET emotion='高兴' WHERE namespace=?", execution)
    survived = "waiting stickers that could not be read for a while are still sent, chosen once"
    ctx.equal(survived, (stage.settled(execution)["state"], len(gateway.images()) - sent, len(stage.asked("select")) - chosen),
              ("confirmed", 1, 1))
    ctx.witness(SOCIAL + "test_database_discovery_failure_does_not_kill_pending_delivery", survived,
                "nothing is sent while the waiting stickers cannot be read")


def endings(ctx, stage):
    """How the turn and its Work ended decides only where upstream lets it."""
    o, gateway, http = stage.o, stage.gateway, stage.http

    def work(text):
        execution = stage.ask(text)
        reply(stage.studio.answer, calls=[call("start-work", "manage_task", {"action": "start", "goal": text})])
        stage.studio.body, stage.studio.answer = o.wire(http)
        said = stage.send(HAPPY)
        ((identity,),) = o.rows("SELECT id FROM work_nodes WHERE owner_execution=?", execution)
        return execution, said["operation_id"], identity

    stage.hold()
    execution, _, identity = work("做完再配图")
    reply(stage.studio.answer, calls=[call("finish-work", "manage_task", {"action": "finish", "result": "完成"})])
    o.until(lambda: o.rows("SELECT 1 FROM work_nodes WHERE id=? AND status='completed'", identity))
    quiet(stage)
    stage.hold(False)
    completed = "a sticker is sent after the Work that asked for it is complete"
    ctx.equal(completed, (stage.settled(execution)["state"], stage.receipts(execution)), ("confirmed", [("confirmed",)]))
    ctx.witness(SOCIAL + "test_completed_work_releases_lease_but_real_revocation_stops_image[completed]", completed)

    stage.hold()
    execution, operation, identity = work("取消的工作")
    images = len(gateway.images())
    revision = o.op("control", "read", "work.get", json.dumps({"id": identity}), name="read the Work to cancel")["revision"]
    o.op("control", "write", "work.cancel", json.dumps({"id": identity, "request_id": str(uuid.uuid4()),
                                                        "expected_revision": revision}), name="cancel the Work")
    reply(stage.studio.answer, "done")
    quiet(stage)
    stage.hold(False)
    image = stage.settled(execution)
    cancelled = "a sticker is not sent after its Work is cancelled"
    ctx.equal(cancelled, (image["state"], image["error"], len(gateway.images()) - images,
                          texts_of(stage, execution, operation)),
              ("failed", "emoji_source_cancelled", 0, ["confirmed"]))
    ctx.witness(SOCIAL + "test_completed_work_releases_lease_but_real_revocation_stops_image[work_cancel]", cancelled)

    # Main's own later failure leaves the sticker it had asked for.
    refused = ({"error": {"message": "synthetic refusal", "type": "invalid_request_error"}}, 0, 400)
    stage.hold()
    sent = len(gateway.sent)
    execution = stage.ask("后来失败了")
    operation = stage.send(HAPPY)["operation_id"]
    stage.studio.answer.put(refused)
    o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", execution))
    stage.hold(False)
    failed = "a sticker is sent though the turn that asked for it failed later"
    ctx.equal(failed, (stage.settled(execution)["state"], len(gateway.sent) - sent), ("confirmed", 2))
    deliver(stage, execution, operation)
    time.sleep(0.5)
    ctx.equal("asking again after the failed turn sends nothing more", len(gateway.sent) - sent, 2)
    ctx.witness(SOCIAL + "test_later_main_failure_does_not_revoke_an_accepted_illustration", failed,
                "asking again after the failed turn sends nothing more")
    quiet(stage)

    # A subtask's failure takes its sticker back.
    stage.hold()
    images = len(gateway.images())
    stage.ask("派一个子任务")
    reply(stage.studio.answer, calls=[call("hand-out", "start_subtask", {"goal": "由子任务发图"})])
    requests = [o.wire(http) for _ in range(2)]
    requests.sort(key=lambda one: any(m.get("tool_call_id") == "hand-out" for m in one[0]["messages"]))
    (_, child), (_, parent) = requests
    reply(parent, "done")
    ((run,),) = o.rows("SELECT r.execution FROM work_runs r JOIN work_nodes w ON w.id=r.work "
                       "WHERE w.goal='由子任务发图'")
    reply(child, calls=[call("child-send", "send", HAPPY)])
    child = o.wire(http)[1]
    child.put(refused)
    o.until(lambda: o.rows("SELECT 1 FROM executions WHERE id=? AND state='held'", run))
    stage.hold(False)
    image = stage.settled(run)
    revoked = "a sticker a failed subtask had asked for is not sent, and its text stays sent"
    ctx.equal(revoked, (image["state"], image["error"], len(gateway.images()) - images,
                        texts_of(stage, run, image["operation"])), ("failed", "emoji_source_cancelled", 0, ["confirmed"]))
    ctx.witness(SOCIAL + "test_worker_failure_that_revokes_child_epoch_stops_its_pending_image", revoked)
    quiet(stage)


def people(ctx, stage):
    """The picture goes where its text went, whoever that person or account has become since."""
    o, gateway = stage.o, stage.gateway

    def account(native, person):
        return o.op("account", "open", "qq", "compact", native, 1, "--person", person, "--start", 1,
                    name=f"open account {native}")["assignment"]

    def recipients(since):
        return [(action, params.get("user_id")) for action, params in gateway.sent[since:]]

    # Two of Yuki's accounts are online; the person is reached by the one that asked.
    other = Gateway(o.svc.address, stage.pictures, "101", OTHER_KEY)
    try:
        o.until(lambda: o.op("qq", "status", "101")["online"])
        sent = len(gateway.sent)
        execution, _ = stage.once("私下告诉我", {**HAPPY, "target": {"person_id": o.actor}}, group=True)
        same = "with two of Yuki's accounts online, text and sticker leave from the one that was asked"
        ctx.equal(same, (stage.settled(execution)["state"], recipients(sent), other.sent),
                  ("confirmed", [("send_private_msg", 200)] * 2, []))
        ctx.witness(RECOVERY + "test_same_binding_uses_original_presence_among_two_connected_accounts", same)
    finally:
        other.close()

    # One person with two accounts, and the one that was named.
    second = account("201", o.actor)
    stage.ask("这是我的小号", user=201)
    stage.close()
    named = {**HAPPY, "target": {"binding_id": second}}
    for moved in (False, True):
        sent = len(gateway.sent)
        stage.hold()
        execution, _ = stage.once("发到小号", named)
        if moved:  # the account that would now be taken for this person is the first one
            stage.ask("我又用回大号了")
            stage.close()
        stage.hold(False)
        kept = ("a sticker for a named account goes to it"
                + (" though the person has since written from the other" if moved else ""))
        ctx.equal(kept, (stage.settled(execution)["state"], recipients(sent)),
                  ("confirmed", [("send_private_msg", 201)] * 2))
        ctx.witness(f"{SOCIAL}test_illustration_preserves_explicit_account_among_same_person_same_presence[{moved}]", kept)

    # The account the text went to is given up, while another of the same person is still there.
    sent = len(gateway.sent)
    stage.hold()
    execution, said = stage.once("小号私下说", {**HAPPY, "target": {"person_id": o.actor}}, group=True, user=201)
    o.op("account", "end", second, 1_900_000_000, name="end the account the text went to")
    stage.hold(False)
    image = stage.settled(execution)
    ctx.equal("a sticker does not go to another account of the person when the one its text went to is given up",
              (image["state"], recipients(sent), texts_of(stage, execution, said["operation_id"])),
              ("failed", [("send_private_msg", 201)], ["confirmed"]))

    # A person becomes part of another between the request and the picture.
    bob, carol = (f"00000000-0000-4000-8000-0000000000{n}" for n in ("b1", "c1"))
    for person in (bob, carol):
        o.op("person", "create", person)
    account("202", bob)
    stage.ask("你好", user=202)
    stage.close()
    stage.hold()
    sent = len(gateway.sent)
    execution = stage.ask("私下告诉我", group=True, user=202)
    stage.send({**HAPPY, "target": {"person_id": bob}})
    prepared = {f"merge-{len(lines)}": {"text": "\n".join(lines), "target": {"person_id": bob}}
                for lines in (["合并前写好的"], ["合并前写好的", "还有一句"])}

    def intent(operation, args, **options):
        return o.svc.command("operator", "effect", "intent", execution, operation, bob, "external", "send",
                             json.dumps(args, ensure_ascii=False), **options)

    for operation, args in prepared.items():
        intent(operation, args, name=f"record {operation} before the merge")
    o.op("person", "merge", bob, carol)
    stage.hold(False)
    merged = "a sticker goes to the account its text went to after the person became part of another"
    ctx.equal(merged, (stage.settled(execution)["state"], recipients(sent)), ("confirmed", [("send_private_msg", 202)] * 2))
    ctx.witness(SOCIAL + "test_person_merge_preserves_accepted_original_target", merged)
    for operation, args in prepared.items():
        sequence, sent = "\n" in args["text"], len(gateway.sent)
        intent(operation, args, name=f"{operation} is the same request after the merge")
        deliver(stage, execution, operation, bob)
        deliver(stage, execution, operation, bob)
        whole = f"a {'text of two messages' if sequence else 'text'} written before a merge is sent once after it, as it was"
        ctx.equal(whole, (recipients(sent), gateway.texts()[-len(args["text"].split("\n")):],
                          set(texts_of(stage, execution, operation))),
                  ([("send_private_msg", 202)] * (1 + sequence), args["text"].split("\n"), {"confirmed"}))
        intent(operation, {**args, "text": "换了一句"}, accepted=False,
               name=f"another text under {operation} is refused after the merge")
        ctx.witness(f"{RECOVERY}test_prepared_person_merge_keeps_original_request_hash[{sequence}]", whole,
                    f"{operation} is the same request after the merge",
                    f"another text under {operation} is refused after the merge")
    stage.close()

    # The account becomes another person's.
    dave, erin = (f"00000000-0000-4000-8000-0000000000{n}" for n in ("d1", "e1"))
    for person in (dave, erin):
        o.op("person", "create", person)
    handed = account("203", dave)
    stage.ask("你好", user=203)
    stage.close()
    stage.hold()
    sent = len(gateway.sent)
    execution, said = stage.once("私下告诉我", {**HAPPY, "target": {"person_id": dave}}, group=True, user=203)
    o.op("account", "transfer", handed, 1_900_000_000, 1_900_000_000, "--person", erin, name="hand the account on")
    stage.hold(False)
    image = stage.settled(execution)
    gone = "a private sticker does not reach an account that became another person's, and its text stays sent"
    ctx.equal(gone, (image["state"], recipients(sent), texts_of(stage, execution, said["operation_id"])),
              ("failed", [("send_private_msg", 203)], ["confirmed"]))
    ctx.witness(RECOVERY + "test_account_transfer_does_not_retarget_a_pending_illustration[True]", gone)


def withdrawn(ctx, stage):
    """Yuki's own account is taken out of use between the request and the picture."""
    o, gateway = stage.o, stage.gateway
    turns = iter(range(1_900_000_001, 1_900_000_100))

    def in_use(enabled):
        o.op("account", "enabled", o.bot["assignment"], str(enabled).lower(), next(turns),
             name=f"Yuki's account is {'back in' if enabled else 'taken out of'} use")

    def again():
        in_use(True)
        if not o.op("qq", "status", "100")["online"]:
            gateway.close()
            stage.gateway = Gateway(o.svc.address, stage.pictures)
            o.until(lambda: o.op("qq", "status", "100")["online"])

    stage.hold()
    execution, said = stage.once("换号之前", HAPPY)
    images = len(gateway.images())
    in_use(False)
    stage.hold(False)
    image = stage.settled(execution)
    retired = "a sticker is not sent once Yuki's account is out of use, and its text stays sent"
    ctx.equal(retired, (image["state"], len(gateway.images()) - images, texts_of(stage, execution, said["operation_id"])),
              ("failed", 0, ["confirmed"]))
    ctx.witness(SOCIAL + "test_deferred_effect_keeps_real_actor_source_and_presence[presence_retired]", retired)
    again()

    gateway = stage.gateway
    gateway.fate = lambda params: None
    images, texts = len(gateway.images()), len(gateway.texts())
    execution = stage.ask("说到一半")
    stage.start_send({"text": TWO, "sticker": {"goal": "开心"}})
    o.until(lambda: gateway.held)
    in_use(False)
    gateway.release()
    image = stage.settled(execution)
    halfway = "a text cut short because Yuki's account is out of use ends its sticker too"
    ctx.equal(halfway, (image["state"], bool(image["error"]), len(gateway.images()) - images, gateway.texts()[texts:]),
              ("failed", True, 0, ["第一句"]))
    ctx.witness(ADMISSION + "test_later_text_preflight_exit_does_not_leave_image_pending_forever", halfway)
    again()
    quiet(stage)
    stage.hold()
    return halved(stage, "说到一半取消再关机")


def halved(stage, text):
    """A turn cancelled between the two messages of its text, with its sticker not chosen."""
    o, gateway = stage.o, stage.gateway
    gateway.fate = lambda params: None
    execution = stage.ask(text)
    stage.start_send({"text": TWO, "sticker": {"goal": "开心 等一等"}})
    o.until(lambda: gateway.held)
    o.op("model", "cancel", execution, name="cancel a turn between its two messages: " + text)
    gateway.release()
    o.until(lambda: texts_of(stage, execution, stage.image(execution)["operation"])[0] == "confirmed")
    return execution


def cut(ctx, stage, closed):
    """Owners killed between two durable steps, and stickers revoked before the plugin was ever asked."""
    o = stage.o
    happy = {"text": "正文先到", "sticker": {"goal": "开心"}}

    # Killed with every kind of request waiting.
    stage.hold(words="等一等 先别发")
    with stage.killed() as gateway:
        whole, said = stage.once("两句都到了", {"text": TWO, "sticker": {"goal": "开心 等一等"}})
        whole_operation = said["operation_id"]
        alone, said = stage.once("只要图", {"sticker": {"goal": "开心 等一等"}})
        alone_operation = stage.image(alone)["operation"]
        ctx.equal("before the kill the sticker alone was accepted and nothing was sent for it",
                  (said.get("sticker"), gateway.images()), ({"status": "accepted"}, []))

        half = halved(stage, "说到一半取消再断电")
        ctx.equal("of a text cancelled between its two messages the second is not sent",
                  gateway.texts(), ["第一句", "第二句", "第一句"])

        # The file is frozen for its send, and the gateway goes before that send leaves.
        frozen, _ = stage.once("封好再断电", {"text": "正文先到", "sticker": {"goal": "开心 先别发"}})
        gateway.close()
        o.until(lambda: not o.op("qq", "status", "100")["online"])
        stage.hold(words="等一等")
        versions = o.until(lambda: o.rows("SELECT v.id FROM media_versions v JOIN social_images i ON i.namespace=v.execution "
                                          "AND i.delivery=v.operation WHERE i.namespace=?", frozen))
        ctx.equal("a sticker frozen for its send has not left without its gateway",
                  (stage.image(frozen)["state"], gateway.images()), ("sending", []))
        chosen = len(stage.asked("select", "asked"))
    stage.hold(False)

    with stage.killed() as gateway:
        states = [stage.settled(run)["state"] for run in (whole, alone, frozen)]
        time.sleep(0.6)
        resumed = "after a kill each waiting sticker is sent once and no confirmed text again"
        ctx.equal(resumed, (states, len(gateway.images()), gateway.texts()), (["confirmed"] * 3, 3, []))
        once = "a sticker frozen before a kill is sent from the same frozen file, not chosen or copied again"
        ctx.equal(once, (o.rows("SELECT v.id FROM media_versions v JOIN social_images i ON i.namespace=v.execution "
                                "AND i.delivery=v.operation WHERE i.namespace=?", frozen),
                         len(stage.asked("select", "asked")) - chosen), (versions, 2))
        ctx.witness(PUBLICATION + "test_two_illustration_owners_share_actual_manual_file_publication[True]", once, resumed)
        parts = texts_of(stage, whole, whole_operation)
        for run, operation in ((whole, whole_operation), (alone, alone_operation)):
            deliver(stage, run, operation)
        time.sleep(0.5)
        replayed = "asking again after the kill for what was sent sends nothing"
        ctx.equal(replayed, (len(gateway.sent), parts, stage.image(alone)["operation"]),
                  (3, ["confirmed"] * 2, alone_operation))
        ctx.witness(ADMISSION + "test_startup_keeps_fully_confirmed_text_sequence_parent_facts", resumed, replayed)
        accepted = "before the kill the sticker alone was accepted and nothing was sent for it"
        ctx.witness(RECOVERY + "test_emoji_only_admission_preserves_unknown_commit_and_original_intent",
                    accepted, resumed, replayed)
        ctx.witness(RECOVERY + "test_admission_commit_acknowledgement_loss_wakes_an_already_sleeping_owner",
                    accepted, resumed, replayed)
        ctx.witness(ADMISSION + "test_committed_first_admission_cancel_wakes_and_settles_unattempted_text[False]",
                    accepted, resumed)
        for run, clean in ((half, False), (closed, True)):
            image = stage.settled(run)
            stopped = (f"a text cancelled between its two messages gets no sticker after a {'shutdown' if clean else 'kill'}")
            ctx.equal(stopped, (image["state"], image["error"], stage.receipts(run),
                                texts_of(stage, run, image["operation"])[0]),
                      ("failed", "emoji_source_cancelled", [], "confirmed"))
            ctx.witness(f"{ADMISSION}test_shutdown_between_text_parts_preserves_original_image_without_resending_text"
                        f"[{clean}-True]", stopped, resumed,
                        "of a text cancelled between its two messages the second is not sent")
        quiet(stage)

        gateway.fate = lambda params: {"data": {}} if pictured(params) else {}
        lost, _ = stage.once("回执又丢了", happy)
        ctx.equal("the sticker whose receipt is lost ends unknown", stage.settled(lost)["state"], "unknown")
        gateway.fate = None

        # From here the plugin is dead, so no choice can have been asked for before its request is revoked.
        log = [json.loads(line) for line in (stage.folder / "observed.jsonl").read_text(encoding="utf-8").splitlines()]
        os.kill([line["pid"] for line in log if line["kind"] == "ready"][-1], signal.SIGKILL)
        o.until(lambda: not o.rows("SELECT 1 FROM host_installations WHERE plugin='stickers' AND online"))
        chosen, images = len(stage.asked("select", "asked")), len(gateway.images())

        gateway.fate = lambda params: None
        flying = stage.ask("正文还没到")
        stage.start_send(happy)
        o.until(lambda: gateway.held)
        renewed(stage)
        image = stage.settled(flying)
        obsolete = "a sticker of a conversation that ended closes while its text is still at the gateway, never chosen"
        ctx.equal(obsolete, (image["state"], image["error"], len(gateway.images()) - images,
                             len(stage.asked("select", "asked")) - chosen),
                  ("failed", "emoji_source_obsolete", 0, 0))
        ctx.witness(ADMISSION + "test_obsolete_source_closes_while_its_text_transport_is_still_pending", obsolete)
        gateway.release()
        quiet(stage)

        runs, texts = {}, len(gateway.texts())
        for revocation in ("generation", "cancel", None):
            for split in (False, True):
                execution, said = stage.once("正文到了就断电", {**happy, "text": TWO if split else "第一句"})
                runs[revocation, split] = execution, said["operation_id"]
                if revocation == "cancel":
                    o.op("model", "cancel", execution, name=f"cancel a turn whose text of {1 + split} is confirmed")
            if revocation == "generation":
                renewed(stage)
        ctx.equal("every text of the interrupted turns arrived once",
                  [text for text in gateway.texts()[texts:] if text in TWO], ["第一句", "第一句", "第二句"] * 3)

    # What an owner that died between a receipt and its record leaves, and a send from before stickers.
    for run, state in ((whole, "confirmed"), (lost, "unknown")):
        child = stage.image(run)["child"]
        edit(stage, "UPDATE operations SET state='intent',result=NULL WHERE namespace=? AND operation_id=? AND state=?",
             run, child, state)
        edit(stage, "UPDATE social_images SET state='sending',error=NULL WHERE namespace=?", run)
    edit(stage, "UPDATE operations SET result=NULL WHERE namespace=? AND operation_id=?", frozen,
         stage.image(frozen)["operation"])
    old_operation = stage.image(frozen)["operation"]
    edit(stage, "DELETE FROM social_images WHERE namespace=?", frozen)

    with stage.running() as gateway:
        for (revocation, split), (execution, operation) in runs.items():
            image = stage.settled(execution)
            expected = {None: ("confirmed", None), "generation": ("failed", "emoji_source_obsolete"),
                        "cancel": ("failed", "emoji_source_cancelled")}[revocation]
            name = (f"a confirmed text of {1 + split} interrupted by a kill "
                    + ("still gets its sticker" if revocation is None else f"gets none after {revocation}"))
            ctx.equal(name, ((image["state"], image["error"]), set(texts_of(stage, execution, operation)),
                             len(stage.receipts(execution))), (expected, {"confirmed"}, int(revocation is None)))
        time.sleep(0.6)
        total = "only the two requests nobody revoked are ever chosen, and no text is sent again"
        ctx.equal(total, (len(stage.asked("select", "asked")) - chosen, len(gateway.images()), gateway.texts()), (2, 2, []))
        for revocation, split in runs:
            name = (f"a confirmed text of {1 + split} interrupted by a kill "
                    + ("still gets its sticker" if revocation is None else f"gets none after {revocation}"))
            ctx.witness(f"{ADMISSION}test_confirmed_text_interruption_recovers_only_original_illustration"
                        f"[{revocation}-{split}]", name, total, "every text of the interrupted turns arrived once")

        for run, state in ((whole, "confirmed"), (lost, "unknown")):
            uncertain = state == "unknown"
            restored = f"a sticker whose {'lost' if uncertain else 'confirmed'} receipt was not yet recorded takes it as it is"
            ctx.equal(restored, (stage.settled(run)["state"], stage.receipts(run)), (state, [(state,)]))
            ctx.witness(f"{RECOVERY}test_original_dispatch_restores_without_source_or_manager[{uncertain}]", restored, total)
        ctx.witness(RECOVERY + "test_original_social_cas_survives_committed_acknowledgement_loss[finish]",
                    "a sticker whose confirmed receipt was not yet recorded takes it as it is", total)

        sent = len(gateway.sent)
        deliver(stage, frozen, old_operation)
        time.sleep(0.6)
        legacy = "a send finished before it had a sticker of its own gains none when asked for again"
        ctx.equal(legacy, (stage.image(frozen), len(gateway.sent) - sent, texts_of(stage, frozen, old_operation)),
                  (None, 0, ["confirmed"]))
        ctx.witness(SOCIAL + "test_legacy_finished_request_does_not_gain_new_illustration", legacy)
        quiet(stage)


def scenes(ctx):
    with Recorder() as http:
        stage = Stage(ctx, http)
        with stage.running():
            source = collecting(ctx, stage)
            illustrating(ctx, stage)
            outcomes(ctx, stage)
            crowded(ctx, stage)
            repeated(ctx, stage)
            endings(ctx, stage)
            people(ctx, stage)
            revoking(ctx, stage)
            closed = withdrawn(ctx, stage)
        cut(ctx, stage, closed)
        restarts(ctx, stage, source)
        # What a kill between two durable steps showed there is also what these ask of a lost acknowledgement.
        kept = "a sticker chosen before a kill is sent as it was chosen, and its text is not sent again"
        unknown = "a sticker at the gateway when the owner died stays unknown and is never sent again"
        ctx.witness(RECOVERY + "test_emoji_worker_resumes_original_receipt_after_real_commit_ack_loss[selection]", kept)
        ctx.witness(RECOVERY + "test_emoji_worker_resumes_original_receipt_after_real_commit_ack_loss[claim]", unknown)
        ctx.witness(RECOVERY + "test_original_social_cas_survives_committed_acknowledgement_loss[claim]", unknown)
        return {"gateway": "synthetic stand-in for SnowLuma", "plugin": "stand-in for the sticker plugin",
                "images": stage.o.rows("SELECT state,error,count(*) FROM social_images GROUP BY state,error ORDER BY 1,2")}
