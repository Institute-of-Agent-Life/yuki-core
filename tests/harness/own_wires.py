"""What Yuki sent stands on her own side of the next request, in every protocol a model may speak (upstream
tests/integration/test_own_line_model_boundary_e2e.py)."""

import json
import os
from contextlib import closing

from tests.harness.compact_rounds import answer
from tests.harness.drawing import base
from tests.harness.model_fallback import READER, Chain, Vendor, spare, spoken
from tests.peers.onebot.peer import Peer

NODE = ("tests/integration/test_own_line_model_boundary_e2e.py::"
        "test_own_sent_line_reaches_next_request_as_model_line[%s]")
# protocol: (how the fixture writes its answers, the upstream node's parameters)
DIALECTS = {"chat_completions": ("chat", "openai_compatible-chat_completions"), "responses": ("responses", "openai-responses"),
            "anthropic_messages": ("anthropic", "anthropic-anthropic_messages"), "gemini": ("gemini", "gemini-gemini")}


def items(body, protocol):
    """Role and text of every item of the conversation, as the request has them."""
    if protocol == "gemini":
        return [(item["role"], "".join(part.get("text", "") for part in item["parts"])) for item in body["contents"]]
    result = []
    for item in body["input" if protocol == "responses" else "messages"]:
        content = item.get("content") or ""
        text = content if isinstance(content, str) else "".join(
            block.get("text", "") for block in content if isinstance(block, dict))
        result.append((item.get("role", item.get("type")), text))
    return result


def exercise(ctx):
    chain = Chain(ctx, "own-wires")
    o, seen = chain.o, {}
    settings = o.svc.data / "yuki.toml"
    settings.write_text(settings.read_text(encoding="utf-8") + '\n[qq]\nnamespace="compact"\ndesignated_ingress="100"\n'
                        + '[[qq.bots]]\nself_id="100"\nstage=%s\ntoken_env="OWN_WIRES_QQ"\n' % json.dumps(o.bot["assignment"]),
                        encoding="utf-8")
    for number, (protocol, (kind, parameters)) in enumerate(DIALECTS.items()):
        line, following, locator = "OWN_LINE_" + protocol, "NEXT_TURN_" + protocol, 9500 + number
        with Vendor(answer(kind, 1, call=("send", {"text": line}, "first-send")), answer(kind, 2, "NO_REPLY")) as vendor:
            chain.write({"head": spare(base(vendor), "head", **spoken(protocol))})
            with o.svc.running(environment={**os.environ, "FALLBACK_READER": READER, "OWN_WIRES_QQ": "own-wires-fixture"}), \
                    closing(Peer(o.svc.address, "100", "own-wires-fixture")) as qq:
                o.until(lambda: o.op("qq", "status", "100")["online"])
                event = o.human("请说一句")
                packet = qq.receive()
                qq.send({"status": "ok", "retcode": 0, "data": {"message_id": locator}, "echo": packet["echo"]})
                o.finished(event)
                first = vendor.requests
                o.finished(o.human(following))
            asked = vendor.requests
            told = items(vendor.bodies[-1], protocol)
        sent, = o.rows("SELECT d.event FROM personal_deliveries d JOIN social_outbound s ON s.id=d.outbound WHERE s.locator=?",
                       str(locator))[0]
        own = [n for n, (_, text) in enumerate(told) if line in text]
        now = next(n for n, (_, text) in enumerate(told) if following in text)
        name = "%s: what she sent is one item of her own side, with its number and hers, before the message that follows" % protocol
        ctx.equal(name, (first, asked, [told[n][0] for n in own],
                         ["presence:" + o.bot["assignment"] in told[n][1] and "#%d>%s" % (sent, line) in told[n][1] for n in own],
                         [n < now for n in own]),
                  (2, 3, ["model" if protocol == "gemini" else "assistant"], [True], [True]))
        kept = "%s: it is kept on her side for the turns after" % protocol
        ctx.equal(kept, o.rows("SELECT DISTINCT json_extract(message,'$.role') FROM compact_view_items WHERE instr(message,?)", line),
                  [("assistant",)])
        ctx.witness(NODE % parameters, name, kept)
        seen[protocol] = [role for role, _ in told]
    return seen
