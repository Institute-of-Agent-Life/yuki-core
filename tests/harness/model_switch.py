"""The owner switches the main model by one sentence and never loses the chat, on the real owner. The assertions
follow upstream's tests/integration/test_yuki_model_switch_e2e.py.

One local vendor serves every profile and answers by the model it is asked for."""

import json
import os
import time
import tomllib

from tests.harness.compact import call
from tests.harness.drawing import Studio, base
from tests.harness.model_fallback import Vendor, chat, responses
from tests.peers.chat.recorder import Recorder

E2E = "tests/integration/test_yuki_model_switch_e2e.py::"


def refusal(status, message):
    return status, {"error": {"message": message}}


def connection(url, name, **fields):
    return {"provider": "openai_compatible", "protocol": "chat_completions", "model": f"{name}-model",
            "base_url": url, "api_key_env": "", "timeout_seconds": 5.0, "max_retries": 0,
            "default_temperature": 0.7, "default_max_output_tokens": 2048,
            "capabilities": ["tools", "structured_output"], **fields}


class Scene:
    """One owner, its model file and the vendor. `models` maps a model to what it answers instead of a chat;
    `script` holds the commands the main model still has to call."""

    def __init__(self, ctx, name, names=("main", "second", "third"), more=None, **main):
        self.ctx, self.models, self.script, self.calls = ctx, {}, [], 0
        self.vendor = Vendor(reply=self.answer)
        url = base(self.vendor)
        self.profiles = {n: connection(url, n) for n in names}
        self.profiles[names[0]].update(main)
        self.profiles.update({n: {**connection(url, n), **fields} for n, fields in (more or {}).items()})
        self.studio = Studio(ctx, name, Recorder(), self.profiles)
        self.o, self.file = self.studio.o, self.studio.data / "model_profiles.toml"

    def answer(self, path, body):
        special = self.models.get(body["model"])
        if special:
            return special(body)
        if path.endswith("/responses"):
            return responses({"id": "msg-1", "type": "message", "role": "assistant", "status": "completed",
                              "content": [{"type": "output_text", "text": "OK", "annotations": []}]})
        if self.probe(body) or not self.script:
            return chat("OK")
        self.calls += 1
        return chat(calls=[call(f"yuki-{self.calls}", "yuki", {"command": self.script.pop(0)})])

    @staticmethod
    def probe(body):
        return (body.get("messages") or body["input"])[-1].get("content") == "Reply OK."

    @property
    def probes(self):
        return [body for body in self.vendor.bodies if self.probe(body)]

    @property
    def chats(self):
        return [body for body in self.vendor.bodies if not self.probe(body)]

    def __enter__(self):
        self.vendor.__enter__()
        return self

    def __exit__(self, *exc):
        self.vendor.__exit__(*exc)
        if exc[0] is None:
            self.ctx.equal("the local vendor answered every request as the scene set it", self.vendor.failed, [])

    def running(self, **environment):
        return self.o.svc.running(environment={**os.environ, **environment} if environment else None)

    def owner(self, may=True):
        self.o.op("person", "set-admin", self.o.actor, str(may).lower())

    def reset(self):
        """The file as it was first written, for the next start, and a vendor that answers everything."""
        self.studio.profiles(self.profiles)
        self.calm()

    def calm(self):
        """A vendor that answers everything and has not been asked yet."""
        self.models.clear()
        self.vendor.bodies.clear()

    def say(self, text, *lines):
        """One message whose turn calls these commands, one after another. Gives what each answered."""
        self.script, first = list(lines), self.calls + 1
        event = self.o.human(text)
        self.state = self.o.until(lambda: self.o.rows(
            "SELECT state FROM executions WHERE source=? AND state IN ('completed','held')", event))[0][0]
        shown = {m["tool_call_id"]: m["content"] for body in self.chats for m in body.get("messages", ())
                 if m["role"] == "tool"}
        return [json.loads(shown[f"yuki-{n}"]) for n in range(first, self.calls + 1)]

    def admin(self, line):
        """One typed command, which never reaches a chat."""
        event = self.o.human("/ai admin " + line)
        (payload,), = self.o.until(lambda: self.o.rows(
            "SELECT p.payload FROM memory_command_events c JOIN operations p ON p.namespace=c.execution "
            "AND p.operation_id='memory-reply:'||c.event WHERE c.event=?", event))
        return json.loads(payload)["text"]

    def saved(self):
        return tomllib.loads(self.file.read_text(encoding="utf-8"))

    def routing(self):
        document = self.saved()
        return document["routes"]["chat_agent"], document.get("fallbacks", {}).get("chat_agent", [])


def shown(answer):
    return json.loads(answer["output"])


def switching(ctx, s, seen):
    """T4819."""
    with s.running():
        s.owner()
        current = shown(s.say("现在用的哪个模型", "model show")[0])
        before = "the main model is shown with no fallback"
        ctx.equal(before, (current["main"]["profile"], current["fallbacks"]), ("main", []))
        (switched,) = s.say("换成 second", "model use second")
        text = switched["output"]
        said = "a switch puts the old main first among the fallbacks and says from, to, effect and undo"
        ctx.equal(said, (s.routing(), [part in text for part in (
            "main → second", "兜底：main", "撤回：model rollback", "新对话立即生效")]),
            (("second", ["main"]), [True] * 4))
        declared = [[t["function"]["name"] for t in body["tools"]] for body in s.probes]
        tools = "a switch asks the new model once, with the very tools a chat declares"
        ctx.equal(tools, ([b["model"] for b in s.probes], declared, "yuki" in declared[0]),
                  (["second-model"], [[t["function"]["name"] for t in s.chats[0]["tools"]]], True))
        s.say("你好")
        used = "the next chat goes to the new main model"
        ctx.equal(used, s.chats[-1]["model"], "second-model")
        routes = []
        for text, line in (("再换成 third", "model use third"), ("还是 second 吧", "model use second"),
                           ("撤回", "model rollback"), ("撤回刚才的撤回", "model rollback")):
            s.say(text, line)
            routes.append(s.routing())
        order = "each switch keeps every fallback once, and a rollback can itself be rolled back"
        ctx.equal(order, routes, [("third", ["second", "main"]), ("second", ["third", "main"]),
                                  ("third", ["second", "main"]), ("second", ["third", "main"])])
    seen["switch"] = {"reply": switched["output"], "tools": len(declared[0])}
    ctx.witness(E2E + "test_switching_checks_with_the_real_tools_then_saves_and_can_go_back",
                before, said, tools, used, order)


FAILED = {
    "no-tools": (lambda _: refusal(400, "tools are not supported by this model"), "拒绝"),
    "no-model": (lambda _: (404, {"error": {"code": "model_not_found"}}), "不存在"),
    "down": (lambda _: refusal(503, "overloaded"), "不可用"),
    "bad-key": (lambda _: refusal(401, "invalid api key"), "认证"),
}


def refusals(ctx, s, seen):
    """T4820, T4823, T4829 and T4832: nothing is saved unless the check passed for someone who still may."""
    s.reset()
    with s.running():
        for case, (answer, reason) in FAILED.items():
            s.calm()
            before = s.file.read_bytes()
            s.models["second-model"] = answer
            (refused,) = s.say("换成 second", "model use second")
            told = f"a new main model that fails its check ({case}) is refused with the reason"
            ctx.equal(told, (refused.get("error"), reason in refused["message"], "没有修改" in refused["message"]),
                      ("model_test_failed", True, True))
            kept = f"after that refusal ({case}) the file is as it was and one check was made"
            ctx.equal(kept, (s.file.read_bytes() == before, len(s.probes)), (True, 1))
            s.say("你好")
            still = f"after that refusal ({case}) the original main model answers"
            ctx.equal(still, (s.state, s.chats[-1]["model"], len(s.probes)), ("completed", "main-model", 1))
            seen[f"refused-{case}"] = refused["message"]
            ctx.witness(f"{E2E}test_a_failed_check_saves_nothing[{case}-<lambda>-"
                        f"{reason.encode('unicode_escape').decode()}]", told, kept, still)

        s.calm()
        s.owner(False)
        before = s.file.read_bytes()
        (refused,) = s.say("换成 second", "model use second")
        name = "a member cannot switch the model, learns no profile's name and costs no check"
        ctx.equal(name, (refused.get("error"), "main" in refused["message"], s.file.read_bytes() == before, s.probes),
                  ("superuser_required", False, True, []))
        ctx.witness(E2E + "test_a_member_cannot_switch", name)
        s.owner()

        def revoked(_):
            s.owner(False)
            return chat("OK")

        s.models["second-model"] = revoked
        (refused,) = s.say("换成 second", "model use second")
        name = "someone who lost the role while the new model was asked changes nothing"
        ctx.equal(name, (refused.get("error"), s.routing(), len(s.probes)), ("capability_denied", ("main", []), 1))
        ctx.witness(E2E + "test_role_lost_while_the_model_test_was_running", name)
        s.owner()

        # Last, for the file is no longer the one that was loaded.
        def edited(_):
            with s.file.open("a", encoding="utf-8") as file:
                file.write("\n# edited elsewhere\n")
            return chat("OK")

        s.models["second-model"] = edited
        (refused,) = s.say("换成 second", "model use second")
        name = "a model file changed while the new model was asked is kept, and the switch refused"
        ctx.equal(name, (refused.get("error"), s.file.read_text(encoding="utf-8").endswith("# edited elsewhere\n"),
                         s.routing()), ("version_conflict", True, ("main", [])))
        ctx.witness(E2E + "test_a_file_changed_during_the_check_is_kept", name)


def answering(ctx, s, seen):
    """T4825 to T4827: which failures of the new main its fallback answers, and the way back without a model."""
    gone = {"404-404": (404, "model_not_found"), "400-400": (400, "1211"),
            "403-no-access-403": (403, "Project does not have access to model `second-model`")}
    key = "model_fallback:chat_agent"
    s.reset()
    with s.running():
        s.say("换成 second", "model use second")
        for case, (status, code) in gone.items():
            s.models.clear()
            s.say("先正常答一次")
            well = s.o.op("profiles", "fallbacks")[key]["healthy"]
            s.models["second-model"] = lambda _, answer=(status, {"error": {"code": code}}): answer
            before = len(s.chats)
            s.say("你好")
            answered = f"a main model that is gone ({case}) is answered for by the old one"
            ctx.equal(answered, (s.state, [body["model"] for body in s.chats[before:]]),
                      ("completed", ["second-model", "main-model"]))
            fact = s.o.op("profiles", "fallbacks")[key]
            named = f"the fallback fact, healthy until then, names who answers ({case})"
            ctx.equal(named, (well, fact["state"], fact["healthy"]), (True, "main", False))
            ctx.witness(f"{E2E}test_a_main_model_that_disappeared_is_answered_by_the_fallback[{case}-{code}]",
                        answered, named)

        for message in ("模型输入中引用的附件不存在", "You have access to the model, but input must be a string",
                        "This model does not support image input", "messages: text content blocks must be non-empty",
                        "tool_choice is not supported for this model",
                        "Invalid file: the file for this model request was not found in storage"):
            s.models["second-model"] = lambda _, message=message: refusal(400, message)
            before = len(s.chats)
            s.say("你好")
            name = f"a bad request stays with the main model: {message}"
            ctx.equal(name, (s.state, {body["model"] for body in s.chats[before:]}), ("held", {"second-model"}))
            ctx.witness(f"{E2E}test_other_bad_requests_do_not_reach_the_fallback["
                        f"{message.encode('unicode_escape').decode()}]", name)

        for name in ("main-model", "second-model", "third-model"):
            s.models[name] = lambda _: refusal(503, "down")
        asked = s.vendor.requests
        reply = s.admin("model rollback")
        back = "a typed rollback works while every model is down, and asks none"
        ctx.equal(back, ("second → main" in reply, s.routing(), s.vendor.requests), (True, ("main", []), asked))
        reply = s.admin("model use third")
        stays = "a typed switch to a model that is down changes nothing"
        ctx.equal(stays, ("没有修改" in reply, s.routing()), (True, ("main", [])))
        ctx.witness(E2E + "test_typed_rollback_works_while_every_model_is_down", back, stays)
    seen["rollback"] = reply


def ordering(ctx, s, seen):
    """T4828 and T4830: the fallbacks and the other purposes."""
    s.reset()
    with s.running():
        (checked,) = s.say("third 能用吗", "model test third")
        tried = "a test says the model works and changes nothing"
        ctx.equal(tried, ("可用" in checked["output"], s.routing()), (True, ("main", [])))
        probes = len(s.probes)
        main, unknown, empty = s.say("改兜底", "model fallback main", "model fallback fourth", "model fallback")
        wrong = "the main model, an unknown name and no name are no fallback, and nothing is asked"
        ctx.equal(wrong, ("主模型" in main["message"], "third" in unknown["message"],
                          "用法：model fallback" in empty["message"], len(s.probes), s.routing()),
                  (True, True, True, probes, ("main", [])))
        (added,) = s.say("兜底用 second", "model fallback second")
        one = "a new fallback is asked once and the reply says what changed"
        ctx.equal(one, ("无 → second" in added["output"], s.routing(), len(s.probes)),
                  (True, ("main", ["second"]), probes + 1))
        s.say("third 排第一", "model fallback third second")
        only = "putting another first asks only the one that is new"
        ctx.equal(only, (s.routing(), [body["model"] for body in s.probes[probes:]]),
                  (("main", ["third", "second"]), ["second-model", "third-model"]))
        ctx.witness(E2E + "test_fallback_order_and_connection_check", tried, wrong, one, only)

        s.calm()
        before = s.routing()
        dream, drawing, current = map(shown, s.say(
            "设置梦和画图", "model route memory_dream second third", "model route image_generation third second",
            "model show"))
        chosen = "a purpose gets its own order, a picture route too, and chat keeps its own"
        ctx.equal(chosen, (dream["change"]["from"], drawing["change"]["to"],
                           current["routes"]["memory_dream"], current["routes"]["image_generation"],
                           s.routing(), s.probes),
                  (["main"], ["third", "second"], ["second", "third"], ["third", "second"], before, []))
        file = s.file.read_bytes()
        lines = ("model route chat_agent third", "model route memory_self_reflection missing",
                 "model route plugin_agent_session third third", "model route image_generation third missing")
        refused = [("error" in s.say("改一下", line)[0], s.file.read_bytes() == file) for line in lines]
        bad = "chat, an unknown profile and a repeated one are refused as a purpose's route, each without a change"
        ctx.equal(bad, refused, [(True, True)] * 4)
        auto = shown(s.say("恢复自动", "model route image_generation auto")[0])
        reset = "the picture route goes back to automatic, and no model was asked for any of it"
        ctx.equal(reset, (auto["change"]["to"], "image_generation" in s.saved()["routes"], s.probes),
                  (["auto"], False, []))
        ctx.witness(E2E + "test_route_edits_only_one_purpose_and_never_buys_a_picture", chosen, bad, reset)
    seen["routes"] = {"dream": dream["change"], "automatic": auto["change"]}


def editing(ctx, s, seen):
    """T4835: the model of a profile that answers chats is tried before it is saved."""
    s.reset()
    with s.running():
        s.admin("model fallback second")
        s.models["broken"] = lambda _: refusal(400, "tools are not supported")
        for target in ("main", "second"):
            s.vendor.bodies.clear()
            before = s.file.read_bytes()
            (failed,) = s.say("换成不可用型号", f"model edit {target} model broken")
            kept = f"a model {target} cannot chat with is refused and the file kept"
            ctx.equal(kept, (failed.get("error"), s.file.read_bytes() == before), ("model_test_failed", True))
            changed = shown(s.say("换个可用型号", f"model edit {target} model available")[0])
            chats = s.chats[0]["tools"]
            saved = f"one {target} can chat with is saved, each tried once with a chat's own tools"
            ctx.equal(saved, (changed["change"]["to"], s.routing(), [body["model"] for body in s.probes],
                              all(body["tools"] == chats for body in s.probes)),
                      ("available", ("main", ["second"]), ["broken", "available"], True))
            there = "available" in s.admin("model show")
            s.admin("undo")
            undone = f"the edit of {target} is undone without asking a model"
            ctx.equal(undone, (there, "available" in s.admin("model list"), len(s.probes)), (True, False, 2))
            ctx.witness(f"{E2E}test_editing_a_live_chat_model_probes_candidate_before_save[{target}]",
                        kept, saved, undone)


def unusual(ctx, seen):
    """T4821, T4822, T4837 and T4838: profiles of another kind, and values an environment variable holds."""
    with Scene(ctx, "switch-plain", ("main", "second"),
               {"plain": {"base_url": "http://127.0.0.1:9/v1", "capabilities": []}}) as s, s.running():
        s.owner()
        unknown, plain, same = s.say("换模型", "model use secnd", "model use plain", "model use main")
        name = "an unknown profile, one without tools and the present main are answered without asking a model"
        ctx.equal(name, ("second" in unknown["message"], "用法：model use" in unknown["message"],
                         "工具" in plain["message"], "已经是主模型" in same["output"], s.probes, s.routing()),
                  (True, True, True, True, [], ("main", [])))
        ctx.witness(E2E + "test_unknown_profiles_and_missing_capability_cost_no_request", name)

    with Scene(ctx, "switch-wide", ("main",),
               {"wide": {"provider": "openai", "protocol": "responses"}}) as s, s.running():
        s.owner()
        (switched,) = s.say("换成 wide", "model use wide")
        name = "an old main that cannot follow the new protocol is named as no fallback, and none is left"
        ctx.equal(name, (s.routing(), [part in switched["output"] for part in ("main", "不能兜底", "没有兜底")]),
                  (("wide", []), [True] * 3))
        seen["incompatible"] = switched["output"]
        ctx.witness(E2E + "test_an_incompatible_old_main_is_named", name)

    with Scene(ctx, "switch-effort-env", ("main",), reasoning_effort_env="SYNTHETIC_PRIVATE_LEVEL") as s, \
            s.running(SYNTHETIC_PRIVATE_LEVEL="xhigh"):
        s.owner()
        s.admin("model effort low")
        gone = "a typed effort takes the place of the variable"
        ctx.equal(gone, "reasoning_effort_env" in s.file.read_text(), False)
        answer, main = s.admin("undo"), s.saved()["profiles"]["main"]
        back = "undo puts the variable back and shows neither its name nor its value"
        ctx.equal(back, ("SYNTHETIC_PRIVATE_LEVEL" in answer, "xhigh" in answer, main.get("reasoning_effort_env"),
                         "reasoning_effort" in main), (False, False, "SYNTHETIC_PRIVATE_LEVEL", False))
        s.say("再来")
        used = "the next chat is sent with the variable's value"
        ctx.equal(used, s.chats[-1].get("reasoning_effort"), "xhigh")
        ctx.witness(E2E + "test_undo_restores_environment_indirection_without_rendering_it", gone, back, used)

    with Scene(ctx, "switch-model-env", ("main",), model_env="PRIVATE_CHAT_MODEL") as s, \
            s.running(PRIVATE_CHAT_MODEL="sensitive-name"):
        s.owner()
        before = s.file.read_bytes()
        hidden = "a model named by a variable is not shown"
        ctx.equal(hidden, "sensitive-name" in s.admin("model show"), False)
        s.models["env"] = lambda _: refusal(400, "tools are not supported")
        (failed,) = s.say("改型号", "model edit main model env")
        tried = "a model really called env is tried like any other, and refused without a change"
        ctx.equal(tried, (failed.get("error"), s.probes[-1]["model"], s.file.read_bytes() == before),
                  ("model_test_failed", "env", True))
        s.admin("model effort high")
        history = s.admin("changes model")
        listed = "the changes name the profile and the field"
        ctx.check(listed, "main reasoning_effort" in history)
        ctx.witness(E2E + "test_model_environment_marker_is_not_a_model_identity", hidden, tried, listed)


def run(ctx):
    seen = {}
    with Scene(ctx, "model-switch") as s:
        for scene in (switching, refusals, answering, ordering, editing):
            scene(ctx, s, seen)
    unusual(ctx, seen)
    ctx.write("model-switch.json", seen)
