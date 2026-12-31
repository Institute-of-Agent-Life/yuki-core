"""A picture leaves as its own message, with its own receipt, and nothing of a send that failed part-way is sent again."""
import json

UPSTREAM = "tests/integration/test_send_image_separately.py::"
FAILED = {"status": "failed", "retcode": 100}
OUTCOMES = {"picture_failed": ["confirmed", "failed"], "text_failed": ["failed", "prepared"],
            "picture_unknown": ["confirmed", "unknown"]}


def layout(messages):
    return [[segment["type"] for segment in message] for message in messages]


def scenes(ctx, s, peer, pool, execution, event, trigger, ack, expect, quiet):
    """Sends of one turn that has the pictures pic-a and pic-b. It ends with a new connection, which it returns."""
    native = 8300

    def send(operation, payload, answers):
        """The messages of one send as they left, and its receipt. None as an answer loses it with the connection."""
        nonlocal native
        s.intent(execution, operation, payload)
        pending = pool.submit(s.deliver, execution, operation)
        messages = []
        for answer in answers:
            frame = expect(peer, "send_group_msg")
            messages.append(frame["params"]["message"])
            if answer is None:
                peer.close()
                break
            native += 1
            ack(peer, frame, {} if answer else {"message_id": native}, **answer)
        return messages, pending.result(timeout=15)

    def states(receipt):
        return [part["state"] for part in receipt["parts"]]

    def kept(receipt):
        """What the ledger keeps of each message that arrived."""
        rows = [s.rows("SELECT body FROM social_outbound WHERE namespace=? AND child=?", execution, part["child"])
                for part in receipt["parts"]]
        return layout([json.loads(row[0][0])["message"] for row in rows if row])

    picture = {"file": {"artifact_id": "pic-a"}}
    wire, receipt = send("f1", {"text": "看这个", **picture}, [{}, {}])
    name = "a text and its picture are two messages, each with its own receipt and its own line in the ledger"
    ctx.equal(name, (layout(wire), wire[0][0]["data"]["text"], states(receipt),
                     len({part["locator"] for part in receipt["parts"]}), len({p["child"] for p in receipt["parts"]}),
                     kept(receipt)),
              ([["text"], ["image"]], "看这个", ["confirmed"] * 2, 2, 2, [["text"], ["image"]]))
    ctx.witness(UPSTREAM + "test_f1_text_and_picture_are_two_messages_with_own_receipts", name)

    first, one = send("f2-picture", picture, [{}])
    second, two = send("f2-text", {"text": "然后"}, [{}])
    name = "a picture and the text sent after it stay apart and in order"
    ctx.equal(name, (layout(first + second), states(one) + states(two)), ([["image"], ["text"]], ["confirmed"] * 2))
    ctx.witness(UPSTREAM + "test_f2_picture_then_text_keeps_order_and_separation", name)

    first, _ = send("f4-first", {"text": "两张", **picture}, [{}, {}])
    second, _ = send("f4-second", {"file": {"artifact_id": "pic-b"}}, [{}])
    name = "each of several pictures is one message"
    ctx.equal(name, layout(first + second), [["text"], ["image"], ["image"]])
    ctx.witness(UPSTREAM + "test_f4_several_pictures_are_each_one_message", name)

    quote = {"type": "reply", "data": {"id": str(trigger["message_id"])}}
    wire, receipt = send("f5", {"text": "@Alice 看这个", **picture, "reply_to": event}, [{}, {}])
    name = "the quote and the @ are on the first message only, on the wire and in the ledger"
    ctx.equal(name, (layout(wire), wire[0][:2], states(receipt), kept(receipt)),
              ([["reply", "at", "text"], ["image"]], [quote, {"type": "at", "data": {"qq": "200"}}], ["confirmed"] * 2,
               [["reply", "at", "text"], ["image"]]))
    ctx.witness(UPSTREAM + "test_f5_reply_and_mention_stay_on_first_message_only", name)

    wire, receipt = send("f6", {**picture, "reply_to": event}, [{}])
    name = "a picture alone is one message with its quote and one receipt"
    ctx.equal(name, (layout(wire), states(receipt)), ([["reply", "image"]], ["confirmed"]))
    ctx.witness(UPSTREAM + "test_f6_picture_only_is_unchanged_single_message", name)

    for text, count, param in (("只有文字", 1, r"\u53ea\u6709\u6587\u5b57-1"),
                               ("第一句\n第二句", 2, r"\u7b2c\u4e00\u53e5\n\u7b2c\u4e8c\u53e5-2")):
        wire, receipt = send("f7-%d" % count, {"text": text, "reply_to": event}, [{}] * count)
        name = "text without a picture is quoted and split as ever: %d" % count
        ctx.equal(name, (layout(wire), states(receipt)),
                  ([["reply", "text"]] + [["text"]] * (count - 1), ["confirmed"] * count))
        ctx.witness(UPSTREAM + "test_f7_text_only_is_unchanged[%s]" % param, name)

    records = ("SELECT child,state,locator FROM social_part_receipts WHERE namespace=? ORDER BY child,state",
               "SELECT child,state,locator FROM social_parts WHERE namespace=? ORDER BY operation_id,ordinal")
    results = {}
    for failure, answers in (("picture_failed", [{}, FAILED]), ("text_failed", [FAILED]), ("picture_unknown", [{}, None])):
        wire, receipt = send(failure, {"text": "先发字", **picture}, answers)
        shape = [["text"]] if failure == "text_failed" else [["text"], ["image"]]
        results[failure] = (receipt, [layout(wire) == shape, states(receipt) == OUTCOMES[failure]])
        if failure != "picture_unknown":
            results[failure][1].append(s.deliver(execution, failure) == receipt and quiet(peer))
    s.until(lambda: not s.status()["online"])
    before = [s.rows(sql, execution) for sql in records]
    for failure, (receipt, found) in results.items():
        found.append(s.deliver(execution, failure) == receipt)
    peer = s.connect(s.key)
    results["picture_unknown"][1].append(
        s.deliver(execution, "picture_unknown") == results["picture_unknown"][0] and quiet(peer))
    unchanged = [s.rows(sql, execution) for sql in records] == before
    for failure, (receipt, found) in results.items():
        name = "a send that failed part-way is answered from its receipts, connected or not, and sends nothing: " + failure
        ctx.equal(name, (found, unchanged), ([True] * 4, True))
        ctx.witness(UPSTREAM + "test_f8_replay_after_a_failed_part_sends_nothing_again[%s]" % failure, name)
    return peer
