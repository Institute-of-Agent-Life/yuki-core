"""W17 Plugin API 10 SDK evidence. Execute inside the caller's win Docker lease.

The SDK implements the network-free test doubles. Protocol evidence is a checked
invocation through that implementation. Production Host delivery is out of scope.
"""
import asyncio
from datetime import UTC, datetime
from enum import Enum
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import platform
import runpy
import subprocess
import sys
import tempfile
import traceback
import typing
import unittest

UPSTREAM = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
FIXTURE = "tests/fixtures/CORE-074/plugin-api-10"
# The cp312 Linux amd64 history converter from 704dd0b:uv.lock.
OPENCC = "opencc==1.4.2 --hash=sha256:d90a8b76ea5d1f425a4f2eb16114cb33abd29a73c6a4ec367361c61b1c059a10"
PREFIX = "sdk/yuki_plugin_sdk."
raises = unittest.TestCase().assertRaises


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(root, out, lease=None):
    root, out = Path(root).resolve(), Path(out).resolve()
    if (not __debug__ or sys.version_info[:2] != (3, 12) or platform.machine() != "x86_64"
            or not os.environ.get("YUKI_WIN_IMAGE") or not Path("/.dockerenv").is_file()
            or root != Path("/tmp/yuki/work") or not out.is_relative_to(root.parent)):
        raise RuntimeError("requires Python 3.12 in win Docker")
    public = root / "docs/taskbook/main/audit/public-coverage.json"
    audit = json.loads(public.read_bytes())
    expected = sorted("sdk/" + name for name in audit["sdk"])
    if audit["commit"] != UPSTREAM or len(expected) != 271:
        raise ValueError("wrong SDK inventory")
    out.mkdir(exist_ok=True, parents=True)
    report = out / "sdk-results.json"
    if report.exists():
        raise ValueError("refusing stale SDK evidence")
    summary = dict(scope="API 10 isolated SDK, Protocol consumers and SDK test doubles",
                   host_delivery="not evaluated", upstream=UPSTREAM, public_sha256=sha(public),
                   runner_sha256=sha(Path(__file__)), evidence={}, missing=expected)
    def held():
        if lease is not None and not lease.still_held():
            raise RuntimeError("lost SDK slot")

    held()
    try:
        sdk = runpy.run_path(str(root / "ci/plugin_api10.py"))
        lock = sdk["verify_sources"](root)
        if lock["upstream"] != UPSTREAM:
            raise ValueError("wrong SDK lock")
        summary.update(source_lock_sha256=sdk["SOURCES"], requirements_sha256=sdk["REQUIREMENTS"])
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="sdk-") as temp:
            tmp = Path(temp)
            extra = tmp / "history.txt"
            extra.write_text(OPENCC + "\n")
            deps = tmp / "deps"
            command = [sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                       "--no-cache-dir", "install", "--target", str(deps), "--no-deps", "--no-compile",
                       "--only-binary=:all:", "--require-hashes", "-r", str(root / FIXTURE / "requirements-linux-amd64.txt"),
                       "-r", str(extra)]
            for index in ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"):
                held()
                proc = subprocess.run([*command, "--index-url", index], cwd=tmp, capture_output=True, timeout=180)
                if proc.returncode == 0:
                    break
            if proc.returncode:
                (out / "sdk-install.txt").write_bytes(proc.stderr)
                raise RuntimeError("SDK locked wheel installation failed")
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root / "sdk/plugin-api-10"), str(deps))))
            held()
            tests = subprocess.run([sys.executable, "-B", "-S", str(root / FIXTURE / "check.py")],
                                   cwd=root, env=env, capture_output=True, timeout=90)
            (out / "sdk-consumers.txt").write_bytes(tests.stderr)
            if tests.returncode:
                raise RuntimeError("API 10 SDK consumer regression")
            consumers = json.loads(tests.stdout)
            if (consumers["api_version"] != "10.0" or not consumers["tests"]
                    or consumers["failure_count"] or consumers["skipped_count"]):
                raise RuntimeError("incomplete SDK consumer run")
            summary["consumers"] = consumers["tests"]
            held()
            child = subprocess.run([sys.executable, "-B", "-S", str(Path(__file__).resolve()), "--probe", str(tmp)],
                                   cwd=root, env=env, capture_output=True, timeout=90)
            held()
            if child.returncode:
                (out / "sdk-failure.txt").write_bytes(child.stderr)
                raise RuntimeError("SDK probe failed")
            results = json.loads((tmp / "results.json").read_bytes())
            if results["errors"]:
                summary["errors"] = results["errors"]
            evidence = results["evidence"]
            if evidence.keys() - set(expected):
                raise RuntimeError("SDK evidence outside audited API")
            summary.update(evidence=evidence, missing=sorted(set(expected) - evidence.keys()))
    except Exception as error:
        summary["failure"] = type(error).__name__ + ": " + str(error)[:240]
        report.write_text(json.dumps(summary, indent=2) + "\n")
        raise
    report.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return summary


def symbol(obj):
    return (obj.__module__ + "." + obj.__qualname__).removeprefix("yuki_plugin_sdk.")


class Probe:
    def __init__(self):
        self.public = json.loads(Path("docs/taskbook/main/audit/public-coverage.json").read_bytes())
        self.evidence = {}
        self.errors = {}

    def verified(self, ok, detail, *symbols):
        if not ok:
            raise AssertionError(detail)
        for item in symbols:
            name = item if isinstance(item, str) else symbol(item)
            source = self.public["sdk"]["yuki_plugin_sdk." + name]["source"]
            self.evidence.setdefault(PREFIX + name, dict(check=detail, source=source,
                                                          line=sys._getframe(1).f_lineno))

    async def run(self):
        for check in (self.values, self.facades, self.models, self.registration):
            try:
                await check()
            except Exception:
                self.errors[check.__name__] = traceback.format_exc(limit=5)
        return dict(errors=self.errors, evidence=self.evidence)

    async def values(self):
        from yuki_plugin_sdk import api, errors, features, namespace as ns, permissions
        from yuki_plugin_sdk.testing.fake_services import FakeClock
        compatible = api.is_api_compatible
        self.verified(compatible("10.0") and compatible("10.1", "10.2")
                      and not any(map(compatible, ["9.1", "10.1", "010.0", "v10", "10"])),
                      "10.x additive compatibility and malformed requests", compatible)
        self.verified(ns.is_valid_namespace_id("a.b.c.d.e") and not ns.is_valid_namespace_id("a.b.c.d.e.f")
                      and not ns.is_valid_namespace_id("a" * 65), "namespace depth and length", ns.is_valid_namespace_id)
        self.verified(ns.is_reserved_plugin_namespace("core.sub") and not ns.is_reserved_plugin_namespace("corex"),
                      "reserved first segment only", ns.is_reserved_plugin_namespace)
        self.verified(ns.default_plugin_namespace("a.b") == "plugin.a.b"
                      and ns.default_plugin_namespace("7&Tea") == "plugin.p_7_tea"
                      and ns.sanitize_namespace_segment("...") == "unnamed", "namespace fallback and digit prefix",
                      ns.default_plugin_namespace, ns.sanitize_namespace_segment)
        for name in self.public["sdk"]:
            if name.startswith("yuki_plugin_sdk.errors."):
                cls = getattr(errors, name.rsplit(".", 1)[1])
                with raises(errors.PluginError) as raised:
                    raise cls("test")
                self.verified(str(raised.exception) == "test" and type(raised.exception) is cls,
                              "typed exception caught as PluginError", cls)
        for mod in ("models", "permissions", "events", "sessions"):
            module = importlib.import_module("yuki_plugin_sdk." + mod)
            for name in self.public["sdk"]:
                if name.startswith("yuki_plugin_sdk." + mod + "."):
                    obj = getattr(module, name.split(".")[2])
                    if inspect.isclass(obj) and issubclass(obj, Enum):
                        with raises(ValueError):
                            obj("unknown.invalid")
                        self.verified(len(obj) and all(obj(item.value) is item for item in obj),
                                      f"{len(obj)} enum values round-trip and unknown rejected", obj)
        with raises(ValueError):
            permissions.parse_permissions(["admission.signal.register"])
        names = list(self.public["permissions"])
        allowed = permissions.parse_permissions(names + names[::-1])
        self.verified([item.value for item in allowed] == names and len(allowed) == 44,
                      "44 permissions preserve first occurrence, reject retired grant", permissions.parse_permissions)
        reg = features.FeatureRegistry(api.DEFAULT_FEATURES)
        expected = sorted(self.public["features"])
        for value in expected:
            reg.require(value)
        with raises(errors.FeatureUnavailableError):
            reg.require("admission.signal.v1")
        self.verified(reg.list() == tuple(expected) and all(reg.has(v) for v in expected)
                      and not reg.has("admission.signal.v1"), "8 discovered features and unavailable refusal",
                      type(reg), reg.list, reg.has, reg.require)
        now = datetime(2025, 2, 1, tzinfo=UTC)
        self.verified(FakeClock(now).now() == now, "clock preserves injected instant", FakeClock, FakeClock.now)

    async def facades(self):
        from yuki_plugin_sdk import context, models as m, sessions as s, events
        from yuki_plugin_sdk.testing.fake_context import FakePluginContext
        from yuki_plugin_sdk.testing.fake_services import FakeSecretsFacade
        now = datetime.now(UTC)
        c = FakePluginContext("com.example.echo", secrets=FakeSecretsFacade({"fixture": "local"}))
        msg = m.CurrentMessage(sender_user_id="u", scope_type="private", received_at=now, text="臺灣", event_id=5)
        reply = msg.model_copy(update=dict(event_id=4, text="earlier"))
        c.messages.current, c.messages.reply = msg, reply
        c.messages.recent = [reply, msg]
        for attr, check in (("plugin_id", c.plugin_id == "com.example.echo"),
                            ("current", c.current is msg), ("logger", c.logger.name == "yuki.plugin.test"),
                            ("features", c.features.has("message.history.v2"))):
            self.verified(check and isinstance(getattr(context.PluginContext, attr), property),
                          "context projects " + attr, "context.PluginContext." + attr)
        self.verified(c.current is msg and FakePluginContext("other").current is None,
                      "message context isolated by instance", context.PluginContext, FakePluginContext,
                      "testing.fake_context.FakePluginContext.current")

        async def call(path, validate, *args, **kwargs):
            attr, method = path.split(".")
            service = getattr(c, attr)
            facade = typing.get_type_hints(getattr(context.PluginContext, attr).fget)["return"]
            contract = getattr(facade, method)
            inspect.signature(contract).bind(service, *args, **kwargs)
            concrete = getattr(service, method)
            result = concrete(*args, **kwargs)
            if inspect.iscoroutinefunction(contract):
                result = await result
            line = sys._getframe(1).f_lineno
            self.verified(validate(result), f"{path} via {type(service).__name__}, assertion L{line}",
                          facade, contract, type(service), concrete, "context.PluginContext." + attr)
            return result

        await call("messages.get_current", lambda v: v is msg)
        await call("messages.get_reply", lambda v: v is reply)
        await call("messages.get_recent", lambda v: v == (msg,), 1)
        await call("messages.search_history", lambda v: v == (msg,), "台湾", cursor=6)
        with raises(ValueError):
            await c.messages.search_history("bad", cursor=0)
        await call("messages.send_text", lambda v: v.data["characters"] == 2 and c.messages.sent == ["hi"], "hi")
        await call("messages.send_image", lambda v: v.ok and c.messages.images == [("group", "g", "ref")],
                   target_type="group", target_id="g", media_reference="ref")
        for attr, routed in (("messages", c.messages.routed), ("onebot", c.onebot.sent)):
            for target in ("private", "group"):
                await call(attr + ".send_" + target, lambda v: v.ok and routed[-1] == (target, "id", "text"),
                           "id", "text")
        await call("onebot.send_music_card", lambda v: v.ok and c.onebot.music_cards == [("demo", "item")],
                   provider="demo", resource_id="item")
        url = "https://example.invalid"
        await call("onebot.send_custom_music_card", lambda v: v.ok and c.onebot.custom_music_cards[0]["title"] == "demo",
                   url=url, image=url, title="demo")
        for action in ("read", "mutating"):
            await call("onebot.call_" + action + "_action",
                       lambda v: v.data["ok"] and getattr(c.onebot, action + "_calls") == [action], action, {})
        for attr, field, subject in (("people", "user", "u"), ("groups", "group", "g")):
            entity = getattr(c, attr)
            setattr(entity, "current_" + field + "_id", subject)
            getattr(entity, attr)[subject] = {"name": subject}
            await call(attr + ".get_current", lambda v: v == {"name": subject})
            await call(attr + ".get", lambda v: v == {"name": subject}, subject)
        for _ in range(2):
            await call("people.add_alias", lambda v: v.ok and v.data["updated"], "u", "alias")
        await call("people.list_aliases", lambda v: v == ("alias",), "u")
        c.groups.members["g"] = [{"id": 1}, {"id": 2}]
        await call("groups.list_members", lambda v: v == ({"id": 1},), "g", limit=1)
        await call("groups.set_setting", lambda v: v.ok and v.data["updated"], "g", "mode", False)
        await call("groups.get_settings", lambda v: v == {"mode": False}, "g")
        await call("memory.add", lambda v: v.data["memory"]["content"] == "green tea", scope_type="person",
                   subject_id="u", content="green  tea", source_type="plugin", confidence=0.8)
        await call("memory.add", lambda v: not v.ok and v.error_code == "feature.unavailable", scope_type="group",
                   subject_id="g", content="tea", source_type="plugin", confidence=0.8)
        before = await call("memory.list_person", lambda v: len(v) == 1 and v[0]["status"] == "active", "u")
        c.memory.groups["g"] = [{"status": "invalidated"}, {"status": "active"}]
        await call("memory.list_group", lambda v: v == ({"status": "active"},), "g")
        await call("memory.search", lambda v: v == before, "TEA", scope_type="person", subject_id="u")
        old = before[0]["memory_id"]
        new = await call("memory.update", lambda v: v.data["memory_id"] != old and before[0]["status"] == "superseded",
                         old, content="black tea")
        await call("memory.delete", lambda v: v.ok, new.data["memory_id"])
        await call("memory.delete", lambda v: not v.ok and v.error_code == "memory.not_found", new.data["memory_id"])
        await call("memory.list_person", lambda v: not v, "u")
        await call("agent.run", lambda v: c.agent.calls == ["test"] and v.data["max_model_requests"] == 2,
                   "test", max_model_requests=2)
        missing = lambda v: not v.ok and v.error_code == "work_not_found_or_archived"
        await call("agent.result", missing, "missing")
        await call("agent.resume", missing, "missing", "go", request_id="key")
        req = s.CreateAgentSessionRequest(name="name", instructions="test")
        session = await call("agent_sessions.create", lambda v: v.status == "active" and not v.turn_count, req)
        sid = session.session_id
        turn = s.RunAgentSessionRequest(session_id=sid, user_input="hello")
        answer = await call("agent_sessions.run", lambda v: v.text == "session: hello" and v.session.turn_count == 1, turn)
        await call("agent_sessions.reset", lambda v: v.turn_count == 0 and not c.agent_sessions.history[sid], sid)
        await call("agent_sessions.close", lambda v: v.status == "closed", sid)
        with raises(ValueError):
            await c.agent_sessions.run(turn)
        self.roundtrip(req, session, turn, answer)
        await call("web.search", lambda v: v.data == {"query": "test", "sources": []}, "test")
        await call("web.read", lambda v: v.data["url"] == url and c.web.reads == [(url, "?")], url, "?")
        await call("http.request", lambda v: v.data["status_code"] == 200 and c.http.requests == [("GET", url)],
                   "GET", url)
        c.vision.observation = {"label": "sample"}
        await call("vision.analyze_current_media", lambda v: v.data == c.vision.observation, "label?")
        c.media.current = [{"preview": False}]
        await call("media.get_current", lambda v: v == ({"preview": False},))
        handle = await call("media.create_artifact", lambda v: v.sha256 == hashlib.sha256(b"abc").hexdigest()
                            and v.byte_size == 3, data=b"abc", content_type="text/plain", filename="a.txt")
        target = m.NotificationTarget(target_type="private", target_id="u")
        request = m.PublishNotificationRequest(event_key="key", event_type="test", external_source="demo",
                                               target=target, occurred_at=now, summary="hello", text="test")
        grant = await call("notifications.grant_target", lambda v: v.enabled and v.target_id == "u",
                           target, bot_user_id="bot")
        await call("notifications.list_grants", lambda v: v == (grant,))
        receipt = await call("notifications.publish", lambda v: v.delivery_enqueued and not v.agent_turn_enqueued, request)
        await call("notifications.status", lambda v: v == {"grants": 1, "published": 1})
        await call("notifications.revoke_target", lambda v: v is True, target)
        await call("notifications.revoke_target", lambda v: v is False, target)
        self.roundtrip(handle, target, request, grant, receipt)
        for _ in range(2):
            task = await call("automation.create_task", lambda v: v.ok and len(c.automation.tasks) == 1,
                              {"name": "task"}, request_id="same")
        with raises(ValueError):
            await c.automation.create_task({"name": "different"}, request_id="same")
        key = task.data["automation"]["task_id"]
        await call("automation.update_task", lambda v: v.data["automation"]["name"] == "new", key, {"name": "new"})
        for action, status in (("pause", "paused"), ("resume", "active"), ("cancel", "cancelled")):
            await call("automation." + action, lambda v: v.ok and c.automation.tasks[0]["status"] == status, key)
        await call("automation.list_current_owner", lambda v: not v)
        await call("config.set", lambda v: v is None and c.config.values["user", "u", "name"] == "Y", "name", "Y",
                   scope_type="user", scope_id="u")
        await call("config.get", lambda v: v == "Y", "name", scope_type="user", scope_id="u")
        await call("config.get", lambda v: v is None, "name")
        await call("secrets.configured", lambda v: v is True, "fixture")
        await call("secrets.get", lambda v: v == "local", "fixture")
        with raises(KeyError):
            c.secrets.get("missing")
        await call("storage.set", lambda v: v is None, "demo", "k", 1)
        await call("storage.get", lambda v: v == 1, "demo", "k")
        await call("storage.compare_and_set", lambda v: v is False, "demo", "k", 4, 5)
        await call("storage.compare_and_set", lambda v: v is True, "demo", "k", 1, 2)
        await call("storage.list", lambda v: v == {"k": 2}, "demo")
        await call("storage.delete", lambda v: v is True, "demo", "k")
        event = events.EventEnvelope(name="reply.sent")
        await call("events.publish", lambda v: v is None and c.events.events == [event], event)
        task = await call("scheduler.create_task", lambda v: c.scheduler.runners[v][0] == "test",
                          "test", c.scheduler.sleep_until_stopped)
        await call("scheduler.cancel", lambda v: v is True and task not in c.scheduler.runners, task)
        waiter = asyncio.create_task(call("scheduler.sleep_until_stopped", lambda v: v is None))
        await asyncio.sleep(0)
        if waiter.done():
            raise AssertionError("scheduler did not block")
        c.scheduler.stop()
        await asyncio.wait_for(waiter, 2)
        self.verified(waiter.done(), "stop released pending waiter", c.scheduler.stop)

    def roundtrip(self, *models):
        from pydantic import ValidationError
        for value in models:
            cls = type(value)
            with raises(ValidationError):
                cls.model_validate(dict(value.model_dump(), unknown_extra=True))
            self.verified(cls.model_validate_json(value.model_dump_json()) == value,
                          "round-trip through JSON and reject extra fields", cls)

    async def models(self):
        from yuki_plugin_sdk import models as m, results, observation as o, events
        from yuki_plugin_sdk.testing import FakePluginContext
        from pydantic import ValidationError, TypeAdapter
        self.roundtrip(m.StrictModel(), m.CanonicalIdentityProjection(person_id="person"),
                       m.CurrentMessage(sender_user_id="u", scope_type="private", received_at=datetime.now(UTC),
                                        attachments=({"meta": ["label", 3, False, None, 1.25]},)),
                       m.PluginResourceLimits(background_tasks=64),
                       events.EventEnvelope(name="reply.sent", payload={"values": ["a", 1]}),
                       events.HookExecution(plugin_id="demo", hook_id="hook", success=True, duration_seconds=.25),
                       results.PluginResult(ok=False, error_code="test.failed"), results.CommandResult(text="hello"),
                       results.ToolResult(mutation_committed=False))
        for kwargs in ({"ok": False}, {"ok": True, "error_code": "invalid"}):
            with raises(ValidationError):
                results.PluginResult(**kwargs)
        with raises(ValidationError):
            m.PluginResourceLimits(background_tasks=65)
        projection = o.PluginObservationRequest(cursor="k", limit=5)
        with raises(ValidationError):
            o.PluginObservationRequest(limit=21)
        self.roundtrip(projection)
        ctx = FakePluginContext("demo")
        await ctx.config.set("cap", 3)
        await ctx.storage.set("demo", "k", ["item"])
        view = o.PluginObservationContext(ctx.config.get, ctx.storage.get)

        class Observer:
            async def observe(self, context, request):
                return {"limit": min(request.limit, await context.get_config("cap")),
                        "items": await context.get_state("demo", request.cursor)}

        observer = Observer()
        inspect.signature(o.ObservablePlugin.observe).bind(observer, view, projection)
        result = await observer.observe(view, projection)
        self.verified(isinstance(observer, o.ObservablePlugin) and not isinstance(object(), o.ObservablePlugin)
                      and TypeAdapter(o.JsonObject).validate_python(result) == {"limit": 3, "items": ["item"]},
                      "observer consumed both callbacks and bounded its output",
                      o.ObservablePlugin, o.ObservablePlugin.observe, o.PluginObservationContext)

    async def registration(self):
        from yuki.plugin_host.extension_registry import ExtensionRegistry
        from yuki.plugin_host.manifest import load_manifest
        from yuki.plugin_host.loader import PluginLoader
        from yuki_plugin_sdk import registrar as r, plugin, events, errors, models
        from yuki_plugin_sdk.permissions import PluginPermission
        from yuki_plugin_sdk.testing import FakePluginContext, run_plugin_contract_tests
        path = Path(FIXTURE) / "com.example.echo"
        report = await run_plugin_contract_tests(path, yuki_version="4.2.1")
        self.verified(report.passed and report.checks == ("manifest", "permissions", "entrypoint", "register",
                                                        "start", "stop"), "complete Echo lifecycle in SDK",
                      run_plugin_contract_tests, type(report))
        manifest = load_manifest(path, yuki_version="4.2.1")
        loader = PluginLoader()
        loaded = loader.load(path, manifest)
        try:
            instance = loaded.instance
            ctx = FakePluginContext(manifest.id)
            registry = ExtensionRegistry()
            registrar = registry.registrar(manifest.id, manifest.permissions)
            denied = ExtensionRegistry().registrar(manifest.id, ())
            with raises(errors.PluginPermissionError):
                await instance.register(denied)
            await instance.register(registrar)
            registrations = {entry.kind.value: entry.registration for entry in registry.list(plugin_id=manifest.id)}
            self.verified(isinstance(instance, plugin.Plugin) and len(registrations) == 5,
                          "Echo binds five extensions after denied registrar rejected",
                          plugin.Plugin, plugin.Plugin.register, r.PluginRegistrar)
            await instance.start(ctx)
            self.verified(await ctx.config.get("prefix") == "Echo", "Echo initialization populated defaults",
                          plugin.Plugin.start)
            for kind in ("command", "tool", "event_hook", "prompt_fragment", "config_schema"):
                item = registrations[kind]
                name = "register_" + kind
                method = getattr(r.PluginRegistrar, name)
                inspect.signature(method).bind(registrar, item)
                with raises(errors.PluginPermissionError):
                    getattr(denied, name)(item)
                self.verified(len(registry.list()) == 5, "Echo " + kind + " registered and denied without grant", method)
            tool = registrations["tool"]
            command = registrations["command"]
            hook = registrations["event_hook"]
            prompt = registrations["prompt_fragment"]
            self.roundtrip(tool.metadata, command.metadata, hook.metadata, prompt)
            if prompt.plugin_id != manifest.id or prompt.trusted_level != models.TrustedLevel.PLUGIN_UNTRUSTED:
                raise AssertionError("prompt ownership or trust")
            await ctx.config.set("prefix", "Personal", scope_type="user", scope_id="u")
            ctx.messages.current = models.CurrentMessage(person_id="u", sender_user_id="u", scope_type="private",
                                                        received_at=datetime.now(UTC))
            request = tool.input_model(text="hello")
            result = await tool.handler(request)
            self.verified(isinstance(result, tool.output_model) and result.text == "Personal: hello"
                          and result.invocation_count == 1, "tool reads scoped configuration and counts", type(tool))
            reply = await command.handler(command.argument_model(text="chat"))
            self.verified(reply.text == "chat" and reply.data["characters"] == 4,
                          "command returns exact character count", type(command))
            await hook.handler(events.EventEnvelope(name="reply.sent"))
            self.verified(await ctx.storage.get("stats", "reply_sent") == 1,
                          "event callback updates private storage", type(hook))
            await instance.stop()
            with raises(RuntimeError):
                await tool.handler(request)
            self.verified(registry.remove_plugin(manifest.id) == 5, "tool rejected after stop and registry emptied",
                          plugin.Plugin.stop)
        finally:
            loader.unload(loaded)
        started = asyncio.Event()

        async def background():
            started.set()

        meta = r.BackgroundServiceMetadata(name="worker")
        self.roundtrip(meta)
        worker = r.BackgroundServiceRegistration(meta, background)
        with raises(errors.PluginPermissionError):
            denied.register_background_service(worker)
        registrar = registry.registrar("demo", (PluginPermission.BACKGROUND_WORKER,))
        registrar.register_background_service(worker)
        with raises(errors.RegistrationError):
            registrar.register_background_service(worker)
        await registry.get("demo:worker").registration.runner()
        self.verified(started.is_set(), "only granted worker runs, duplicate denied",
                      r.PluginRegistrar.register_background_service, type(worker))


if __name__ == "__main__":
    if (not __debug__ or sys.argv[1:2] != ["--probe"] or not os.environ.get("YUKI_WIN_IMAGE")
            or Path.cwd() != Path("/tmp/yuki/work")):
        raise SystemExit("invoke run(root, out, lease) inside win Docker")
    (Path(sys.argv[2]) / "results.json").write_text(json.dumps(asyncio.run(Probe().run())))
