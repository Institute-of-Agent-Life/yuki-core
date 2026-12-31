"""One sender's messages that follow each other within five minutes stand under one header in Main's history."""

import json
import re

from tests.harness.compact import Owner, reply
from tests.peers.chat.recorder import Recorder

TIME = "tests/unit/test_history_time_projection.py::"
IDENTITY = "tests/unit/test_event_prompt_canonical_identity.py::"
SECOND, MINUTE = 1000, 60_000
NOON, NIGHT, SIX = 1790316131000, 1790351970000, 1790316000000  # 14:02:11, 23:59:30 and 14:00:00 in Shanghai


def exercise(ctx):
    o = Owner(ctx, "history-groups", 66)
    spaces = {
        "capped": [(0, NOON, "今晚提醒我"), (0, NOON + 5 * MINUTE - SECOND, "八点开始"),
                   (0, NOON + 5 * MINUTE, "还有一件事"), (0, NOON + 8 * MINUTE, "刚才说错了")],
        "midnight": [(0, NIGHT, "消息"), (0, NIGHT + 2 * MINUTE, "消息"), (0, NIGHT + MINUTE, "消息")],
        "backward": [(0, SIX, "消息"), (0, SIX + 4 * MINUTE, "消息"), (0, SIX + 3 * MINUTE, "消息")],
        "bindings": [(0, NOON, "消息"), (1, NOON + SECOND, "消息")]}
    with Recorder() as model:
        o.config(model, binding=False)
        path = o.svc.data / "yuki.toml"
        # The messages of one group are all taken into one turn, so none is in the history of another.
        path.write_text(path.read_text(encoding="utf-8").replace("merge_ms=2\n", "merge_ms=6000\n"), encoding="utf-8")
        with o.svc.running():
            accounts = [o.user, o.op("account", "open", "qq", "compact", "201", 1, "--person", o.actor, "--start", 1)]
            serial = 0

            def say(space, who, at, text):
                nonlocal serial
                serial += 1
                return o.op("ingress", "record", json.dumps({
                    "source": "grouped-%d" % serial, "account": accounts[who]["account"], "bot_stage": o.bot["assignment"],
                    "reply_bot": "100", "kind": "message", "space": space, "occurred": at, "observed": at,
                    "sender": {"card": "阿明"}, "segments": [{"type": "text", "text": text}]}, ensure_ascii=False),
                    "--accept")["event"]

            events, read = {}, {}
            for space, messages in spaces.items():
                events[space] = [say(space, *message) for message in messages]
                _, q = o.wire(model)
                reply(q, "NO_REPLY")
                o.finished(events[space][0])
                last = say(space, 0, NIGHT, "现在")
                wire, q = o.wire(model)
                reply(q, "NO_REPLY")
                o.finished(last)
                read[space] = [m["content"] for m in wire["messages"][1:-2]]
    ctx.write("history-groups.json", {"events": events, "read": read})
    ctx.equal("the scene's messages were taken into one turn for each group",
              o.rows("SELECT count(DISTINCT execution) FROM main_inputs"), [(2 * len(spaces),)])
    who = "｜阿明|person:%s]\n" % o.actor

    def message(clock, *lines):
        return "[" + clock + who + "\n".join("#%d>%s" % line for line in lines)

    def groups(space):
        return [[int(n) for n in re.findall(r"^#(\d+)>", text, re.MULTILINE)] for text in read[space]]

    first, near, boundary, later = events["capped"]
    name = "messages up to five minutes after the first stand under its time, and a later one under its own"
    ctx.equal(name, read["capped"], [message("14:02:11", (first, "今晚提醒我"), (near, "八点开始"), (boundary, "还有一件事")),
                                     message("14:10:11", (later, "刚才说错了"))])
    ctx.witness(TIME + "test_history_time_uses_first_event_and_caps_the_whole_group_at_five_minutes", name)
    name = "a new day, and a time before the last, each begin a message of their own"
    ctx.equal(name, read["midnight"], [message(clock, (event, "消息")) for clock, event in
                                       zip(("23:59:30", "00:01:30", "00:00:30"), events["midnight"], strict=True)])
    ctx.witness(TIME + "test_history_starts_new_group_at_local_midnight_and_on_backward_event_time", name)
    first, forward, backward = events["backward"]
    name = "a time before the last begins a message of its own within the five minutes too"
    ctx.equal(name, (groups("backward"), read["backward"][1]), ([[first, forward], [backward]],
                                                               message("14:03:00", (backward, "消息"))))
    ctx.witness(TIME + "test_backward_time_splits_a_group_even_inside_the_first_five_minutes", name)
    name = "one person's messages from two accounts stand under one header"
    ctx.equal(name, (groups("bindings"), read["bindings"][0].count("person:" + o.actor)), ([events["bindings"]], 1))
    ctx.witness(IDENTITY + "test_one_person_across_real_bindings_keeps_one_immutable_sender_group", name)
    return {"events": sum(map(len, events.values()))}
