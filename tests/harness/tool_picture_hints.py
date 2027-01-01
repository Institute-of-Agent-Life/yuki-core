"""T4226 to T4229: which pictures of a request say at what resolution the provider is to read them. One turn looks at a
file of Yuki's own and draws; its last request carries both pictures, and only the drawing is a tool's.

Upstream builds one payload for each profile (tests/unit/test_tool_image_hints.py). Here each profile is the real
owner's, and the payload is what the vendor receives."""

import json

from tests.harness.drawing import BLUE, GREEN, Studio, base, drawn, inline, picture, profile
from tests.harness.model_fallback import Vendor, spoken
from tests.harness.tool_call_isolation import answer
from tests.peers.chat.recorder import Recorder

UNIT = "tests/unit/test_tool_image_hints.py::"
NAMES = {"chat_completions": "chat", "responses": "openai_responses", "gemini": "gemini",
         "anthropic_messages": "anthropic_messages"}
# What a picture is made of in each protocol. Anything else in it is a hint.
PLAIN = {"chat_completions": {"url"}, "responses": {"type", "image_url"}, "gemini": {"inlineData"},
         "anthropic_messages": {"type", "source"}}


def parts(protocol, body):
    """Each picture part of a request as the provider reads its fields, in order."""
    turns = body[{"responses": "input", "gemini": "contents"}.get(protocol, "messages")]
    kind = {"chat_completions": "image_url", "responses": "input_image", "anthropic_messages": "image"}.get(protocol)
    found = [part for turn in turns for part in turn.get("parts" if protocol == "gemini" else "content") or ()
             if isinstance(part, dict) and ("inlineData" in part if protocol == "gemini" else part.get("type") == kind)]
    return [part["image_url"] for part in found] if protocol == "chat_completions" else found


def pixels(part):
    source = part.get("source")
    return inline(f"data:image/png;base64,{source['data']}" if source else part)


class Scene:
    def __init__(self, ctx):
        self.ctx, self.own, self.made = ctx, picture(BLUE), picture(GREEN)
        self.studio = Studio(ctx, "tool-picture-hints", Recorder(), {"head": profile("http://127.0.0.1:9/v1")})
        self.studio.file("/workspace/own.png").write_bytes(self.own)

    def steps(self, protocol):
        """The turn's answers: it looks, draws, and ends."""
        def calls(*given):
            said = answer(NAMES[protocol], given)
            if protocol == "responses":
                said["id"] = "response-" + (given[0][0] if given else "end")
            return said
        return (calls(("look", "view_file", json.dumps({"path": "own.png", "question": "看清画面"}))),
                calls(("paint", "draw", json.dumps({"prompt": "一只猫"}))), calls())

    def turn(self, profiles, chain=()):
        with Vendor((200, drawn(self.made)[0])) as artist:
            self.studio.profiles({**profiles, "art": profile(base(artist), model="art-model")}, ["art"],
                                 ["[fallbacks]", f"chat_agent = {json.dumps(chain)}"] if chain else ())
            with self.studio.o.svc.running():
                event = self.studio.o.human("看看这张图，再画一张")
                return self.studio.o.until(lambda: self.studio.o.rows(
                    "SELECT state FROM executions WHERE source=? AND state IN('completed','held')", event))[0][0]

    def hints(self, protocol, body):
        """What the last request says of the file of her own, and of the drawing."""
        found = parts(protocol, body)
        own = [part for part in found if pixels(part) == [self.own]]
        made = [part for part in found if pixels(part) != [self.own]]
        assert len(own) == len(made) == 1, [sorted(part) for part in found]
        return [{key: value for key, value in part.items() if key not in PLAIN[protocol]} for part in own + made]

    def sent(self, provider, protocol="chat_completions", **options):
        fields = {**spoken(protocol), "provider": provider,
                  **{f"wire_options.{name}": value for name, value in options.items()}}
        with Vendor(*self.steps(protocol)) as vendor:
            state = self.turn({"head": profile(base(vendor), model="chat-model", **fields)})
            return state, len(vendor.bodies), self.hints(protocol, vendor.bodies[-1])


def run(ctx):
    s = Scene(ctx)
    original, high = {"detail": "original"}, {"detail": "high"}
    said = "only the tool's picture says how it is to be read, as its profile or vendor asks: "
    seen = {}

    def told(names, title, cases):
        shown = {}
        for case, (provider, protocol, options, hint) in cases.items():
            shown[case] = (s.sent(provider, protocol, **options), ("completed", 3, [{}, hint]))
        name = said + title
        seen[title] = {case: found for case, (found, _) in shown.items()}
        ctx.equal(name, seen[title], {case: expected for case, (_, expected) in shown.items()})
        for node in names:
            ctx.witness(UNIT + node, name)

    chat = "chat_completions"
    told(["test_openai_chat_completions_marks_only_tool_images_original"], "Chat Completions", {
        "openai": ("openai", chat, {}, original), "azure_openai": ("azure_openai", chat, {}, original),
        **{vendor: (vendor, chat, {}, {}) for vendor in ("openai_compatible", "qwen", "zhipu", "openrouter")},
        "qwen, asked": ("qwen", chat, {"tool_image_detail": "high"}, high)})
    # A model file has no null, so the profile that turns OpenAI's own hint off is a unit test's
    # (src/model/profile_store/wire.rs) and T4227 is not witnessed.
    told([], "Responses", {
        "openai": ("openai", "responses", {}, original), "compatible": ("openai_compatible", "responses", {}, {}),
        "compatible, asked": ("openai_compatible", "responses", {"tool_image_detail": "high"}, high)})
    told(["test_gemini_media_resolution_is_a_profile_setting_for_tool_images_only"], "Gemini", {
        "default": ("gemini", "gemini", {}, {}),
        "asked": ("gemini", "gemini", {"tool_image_media_resolution": "ultra_high"},
                  {"mediaResolution": {"level": "MEDIA_RESOLUTION_ULTRA_HIGH"}})})
    told(["test_anthropic_images_carry_no_resize_hints"], "Messages", {
        "anthropic": ("anthropic", "anthropic_messages", {}, {})})

    look, paint, end = s.steps(chat)
    with Vendor(look, paint, 429) as head, Vendor(end) as spare:
        state = s.turn({"head": profile(base(head), "qwen", "head-model"),
                        "spare": profile(base(spare), "openai", "spare-model")}, ["spare"])
        hops = [s.hints(chat, body) for body in (head.bodies[-1], spare.bodies[-1])]
    ctx.equal("a picture first sent by a profile that asks for no resolution gets the next profile's own hint",
              (state, len(head.bodies), len(spare.bodies), hops), ("completed", 3, 1, [[{}, {}], [{}, original]]))
    seen["fallback"] = hops
    return seen
