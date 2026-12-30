"""W17 public Plugin API 10 contracts in two independent Python installations.

run(root, out, lease) is called in the monitored win Docker slot. Only the
intersection of successful candidate observations becomes item evidence.
"""
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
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
import unittest

ROOT = Path("/tmp/yuki/work")
PUBLIC = Path("docs/taskbook/main/audit/public-coverage.json")
EXT = Path("ext/compat/plugin-api10")
BASE = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
CORE_LOCK = "0c2feabb52593d710fa4fd022cd600ee4bf4328dd8bb5f54b19ca517ae9fae39"
EXT_LOCK = "239f5b2dd1017f8ce6cb395938b86c5771f83b97d6f685f4a50902b602f544b3"
CONSUMER = "e0a3ffd5804f071f6800052ab3898a8e402fb22e3ee9712be559eee06763c730"
COUNTS = {"sdk_export": 27, "sdk_global": 16, "features": 8, "permissions": 44, "events": 8}
SDK = "yuki_plugin_sdk"
raises = unittest.TestCase().assertRaises


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(ok, label):
    if not ok:
        raise AssertionError(label)


def verify(root):
    core = runpy.run_path(str(root / "ci/plugin_api10.py"))
    require(core["SOURCES"] == CORE_LOCK and core["verify_sources"](root)["upstream"] == BASE, "SDK lock")
    ext = root / EXT
    source = ext / "source.lock.json"
    require(sha(source) == EXT_LOCK and sha(ext / "api10_consumer.py") == CONSUMER, "consumer pin")
    lock = json.loads(source.read_bytes())
    require(lock["revision"] == BASE and sha(ext / "requirements-linux-amd64.txt") == lock["requirements"],
            "extension baseline")
    for name, digest in lock["files"].items():
        path = ext / name
        require(path.resolve() == path and path.is_relative_to(ext) and sha(path) == digest, "changed " + name)
    return root / core["FIXTURE"] / "requirements-linux-amd64.txt"


def run(root, out, lease=None):
    root, out = Path(root).resolve(), Path(out).resolve()
    require(__debug__ and root == ROOT and out.is_relative_to(ROOT.parent) and os.environ.get("YUKI_WIN_IMAGE")
            and Path("/.dockerenv").exists() and sys.version_info[:2] == (3, 12)
            and platform.machine() == "x86_64", "requires win Docker with Python 3.12")
    public = json.loads((root / PUBLIC).read_bytes())
    require(public["commit"] == BASE and all(len(set(public[k])) == v for k, v in COUNTS.items()), "SDK census")
    keys = sorted(f"{group}/{item}" for group in COUNTS for item in public[group])
    out.mkdir(parents=True, exist_ok=True)
    report = out / "sdk-extra-results.json"
    require(not report.exists(), "stale extra SDK results")
    summary = dict(upstream=BASE, runner_sha256=sha(Path(__file__)), public_sha256=sha(root / PUBLIC),
                   core_lock=CORE_LOCK, ext_lock=EXT_LOCK, consumer_sha256=CONSUMER,
                   scope="Python API 10 SDK, local approval, Echo consumer and callback contracts",
                   production_grants=False, host_delivery="not evaluated", evidence={}, missing=keys, errors={})

    def held():
        require(lease is None or lease.still_held(), "lost SDK slot")

    try:
        held()
        requirements = verify(root)
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="sdk-extra-") as folder:
            temp = Path(folder)
            deps = temp / "wheels"
            for index in ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"):
                held()
                install = subprocess.run(
                    [sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir",
                     "install", "--target", deps, "--no-deps", "--no-compile", "--only-binary=:all:",
                     "--require-hashes", "-r", requirements, "--index-url", index],
                    cwd=temp, capture_output=True, timeout=180)
                if not install.returncode:
                    break
            require(not install.returncode, "locked SDK dependencies unavailable")
            results = {}
            for label, location in (("core", "sdk/plugin-api-10"), ("extension", EXT / "src")):
                held()
                destination = temp / (label + ".json")
                env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root / location), str(deps))))
                child = subprocess.run([sys.executable, "-B", "-S", Path(__file__).resolve(), "--check",
                                        root / location, destination], cwd=root, env=env, capture_output=True, timeout=90)
                held()
                if child.returncode:
                    (out / ("sdk-extra-" + label + "-failure.txt")).write_bytes(child.stderr)
                    summary["errors"][label] = "worker failed"
                    results[label] = {}
                    continue
                observed = json.loads(destination.read_bytes())
                if observed["errors"]:
                    summary["errors"][label] = observed["errors"]
                results[label] = observed["evidence"]
            for key in keys:
                if key in results["core"] and key in results["extension"]:
                    summary["evidence"][key] = {side: items[key] for side, items in results.items()}
            summary["missing"] = sorted(set(keys) - summary["evidence"].keys())
    except Exception as exc:
        summary["errors"]["setup"] = str(exc)[:240]
        raise
    finally:
        report.write_text(json.dumps(summary, sort_keys=True, indent=2) + "\n")
    return summary


class Checks:
    def __init__(self):
        self.catalog = json.loads(PUBLIC.read_bytes())
        self.evidence = {}
        self.errors = {}

    @contextmanager
    def group(self, name):
        try:
            yield
        except Exception:
            self.errors[name] = traceback.format_exc(limit=4)

    def record(self, group, name, detail, **facts):
        require(name in self.catalog[group], "unlisted " + name)
        self.evidence[group + "/" + name] = dict(check=detail, line=sys._getframe(1).f_lineno, **facts)

    def exported(self, name, detail):
        self.record("sdk_export", SDK + "." + name, detail)

    def value(self, name, detail):
        self.record("sdk_global", SDK + "." + name, detail)

    async def run(self, location):
        import yuki_plugin_sdk as sdk
        require(Path(sdk.__file__).resolve() == location / SDK / "__init__.py", "wrong SDK loaded")
        require("yuki_plugin_sdk.context" not in sys.modules and "yuki_plugin_sdk.plugin" not in sys.modules,
                "eager imports")
        import yuki_plugin_sdk.testing as testing
        for package in (sdk, testing):
            expected = {name.rsplit(".", 1)[1] for name in self.catalog["sdk_export"]
                        if name.rsplit(".", 1)[0] == package.__name__}
            require(set(package.__all__) == expected and len(package.__all__) == len(expected), "export mismatch")
            for name in expected:
                obj = getattr(package, name)
                origin = ("yuki_plugin_sdk.api" if name in ("PLUGIN_API_VERSION", "DEFAULT_FEATURES")
                          else obj.__module__)
                require(origin.startswith(SDK + ".") and getattr(importlib.import_module(origin), name) is obj,
                        "incorrect export " + name)
        require(not any(name == "yuki" or name.startswith("yuki.") for name in sys.modules), "Host import side effect")
        for method in (self.exports, self.globals, self.features, self.permissions, self.events, self.echo):
            with self.group(method.__name__):
                await method()
        return dict(evidence=self.evidence, errors=self.errors)

    async def exports(self):
        from yuki_plugin_sdk import testing as t, AgentSessionFacade
        from yuki_plugin_sdk.sessions import CreateAgentSessionRequest
        ctx = t.FakePluginContext("example")
        require(ctx.plugin_id == "example" and ctx.current is None, "context")
        self.exported("testing.FakePluginContext", "constructed context with no current message")
        # Public constructors and the objects returned on a fresh context must agree.
        for attr in ("messages", "people", "groups", "memory", "agent", "agent_sessions", "web", "http", "vision",
                     "media", "automation", "config", "secrets", "storage", "scheduler", "onebot", "events"):
            service = getattr(ctx, attr)
            name = type(service).__name__
            with self.group("testing." + name):
                other = getattr(t, name)()
                require(type(other) is type(service) and other is not service, "factory type or instance isolation")
                self.exported("testing." + name, "public constructor creates independent context service: " + attr)
        clock = t.FakeClock()
        require(clock.now() == clock.current and clock.now().tzinfo is not None, "clock")
        self.exported("testing.FakeClock", "timezone-aware current instant")
        spec = CreateAgentSessionRequest(name="SDK", instructions="unit")
        inspect.signature(AgentSessionFacade.create).bind(ctx.agent_sessions, spec)
        session = await ctx.agent_sessions.create(spec)
        closed = await ctx.agent_sessions.close(session.session_id)
        require(session.status == "active" and closed.status == "closed", "session transition")
        self.exported("AgentSessionFacade", "bound create then close via the SDK fake implementation")

    async def globals(self):
        from yuki_plugin_sdk import api, namespace as ns, permissions as p, models, observation, context, registrar
        from yuki_plugin_sdk.testing import FakeScheduler
        from yuki.plugin_host.manifest import PluginManifest
        from pydantic import TypeAdapter, ValidationError

        require(api.PLUGIN_API_VERSION == "10.0" and api.is_api_compatible("10.0")
                and not api.is_api_compatible("9.9"), "API major boundary")
        self.value("api.PLUGIN_API_VERSION", "10.0 accepted and 9.9 rejected")
        self.exported("PLUGIN_API_VERSION", "same version object as api.PLUGIN_API_VERSION")
        values = ["a", 7, 2.5, False, None]
        for name, alias, good, bad in (
            ("models.JsonScalar", models.JsonScalar, values, [[], {}, b"text"]),
            ("models.JsonValue", models.JsonValue, [[{"items": values}], {"items": [values]}], [{1: "x"}, object()]),
            ("observation.JsonObject", observation.JsonObject, [{"a": [{"b": values}]}], [{3: 1}, [], {"a": object()}]),
        ):
            with self.group(name):
                adapter = TypeAdapter(alias)
                for raw in good:
                    result = adapter.validate_python(raw, strict=True)
                    require(type(result) is type(raw) and result == raw, "JSON shape")
                for raw in bad:
                    with raises(ValidationError):
                        adapter.validate_python(raw, strict=True)
                self.value(name, f"strict type adapter accepted {len(good)} valid and rejected {len(bad)} invalid values")
        require(ns.NAMESPACE_ID_MAX_LENGTH == 64 and ns.is_valid_namespace_id("x"*64)
                and not ns.is_valid_namespace_id("x"*65), "length boundary")
        self.value("namespace.NAMESPACE_ID_MAX_LENGTH", "64 accepted and 65 rejected")
        require(ns.NAMESPACE_MAX_DEPTH == 5 and ns.is_valid_namespace_id("a.b.c.d.e")
                and not ns.is_valid_namespace_id("a.b.c.d.e.f"), "depth boundary")
        self.value("namespace.NAMESPACE_MAX_DEPTH", "five segments accepted and six rejected")
        for text, expected in (("a.b_2", True), ("a..b", False), ("a.X", False), ("9b", False)):
            require(bool(ns.NAMESPACE_ID_REGEX.fullmatch(text)) == expected == ns.is_valid_namespace_id(text),
                    "namespace grammar")
        self.value("namespace.NAMESPACE_ID_REGEX", "validated separators, digits and lowercase segment grammar")
        prefixes = set("kernel memory web qq reply automation admin core system yuki".split())
        require(ns.RESERVED_PLUGIN_NAMESPACE_PREFIXES == prefixes, "reserved namespaces")
        for prefix in prefixes:
            require(ns.is_reserved_plugin_namespace(prefix + ".x") and not ns.is_reserved_plugin_namespace(prefix + "x"),
                    "reserved prefix boundary")
            with raises(ValidationError):
                registrar.ToolMetadata(name="sample", description="fixture", namespace=prefix + ".x")
        self.value("namespace.RESERVED_PLUGIN_NAMESPACE_PREFIXES", "all ten prefixes rejected by tool metadata")
        require(p.RESERVED_PLUGIN_NAMESPACES == {"yuki", "system", "core"}, "plugin ID prefixes")
        for prefix in p.RESERVED_PLUGIN_NAMESPACES:
            for suffix in ("", ".child", "-child"):
                with raises(ValidationError):
                    PluginManifest(**self.manifest(prefix + suffix))
            PluginManifest(**self.manifest(prefix + "x"))
        self.value("permissions.RESERVED_PLUGIN_NAMESPACES", "manifest refuses reserved IDs and subtrees")
        risk = {"memory.delete", "network.http.unrestricted", "onebot.mutate", "agent.run",
                "agent.session", "notification.agent"}
        require({item.value for item in p.HIGH_RISK_PERMISSIONS} == risk
                and set(p.parse_permissions(list(risk))) == p.HIGH_RISK_PERMISSIONS, "high risk classification")
        self.value("permissions.HIGH_RISK_PERMISSIONS", "all six high risk permission names round-trip")
        require(context.ManagedRunner == registrar.BackgroundRunner == Callable[[], Awaitable[None]], "runner alias")
        scheduler = FakeScheduler()
        done = asyncio.Event()

        async def runner():
            done.set()

        key = scheduler.create_task("work", runner)
        await scheduler.runners[key][1]()
        require(done.is_set() and await scheduler.cancel(key), "runner scheduling")
        self.value("context.ManagedRunner", "scheduled coroutine executed then removed")
        done.clear()
        service = registrar.BackgroundServiceRegistration(registrar.BackgroundServiceMetadata(name="job"), runner)
        await service.runner()
        require(done.is_set(), "registered coroutine")
        self.value("registrar.BackgroundRunner", "background registration invoked coroutine")

    @staticmethod
    def manifest(ident="com.example.probe"):
        return dict(id=ident, name="test", description="test", entrypoint="example:Plugin", plugin_api="10.0",
                    yuki_requires=">=4.0.0,<5", version="1.0.0")

    async def features(self):
        from yuki_plugin_sdk import DEFAULT_FEATURES, api
        from yuki_plugin_sdk.features import FeatureRegistry
        from yuki_plugin_sdk.errors import FeatureUnavailableError
        from yuki_plugin_sdk.testing import FakePluginContext
        context = FakePluginContext("demo")
        require(DEFAULT_FEATURES == api.DEFAULT_FEATURES == frozenset(self.catalog["features"])
                and context.features.list() == tuple(sorted(DEFAULT_FEATURES)), "feature inventory")
        with raises(FeatureUnavailableError):
            context.features.require("admission.signal.v1")
        for name in self.catalog["features"]:
            with self.group("features/" + name):
                context.features.require(name)
                without = FeatureRegistry(DEFAULT_FEATURES - {name})
                require(context.features.has(name) and not without.has(name), "feature removal")
                with raises(FeatureUnavailableError):
                    without.require(name)
                self.record("features", name, "available in default context, refused when individually omitted")
        self.value("api.DEFAULT_FEATURES", "SDK default registry exact membership and retired feature refusal")
        self.exported("DEFAULT_FEATURES", "same feature set as public registry")

    async def permissions(self):
        from yuki_plugin_sdk.permissions import PluginPermission
        from yuki.plugin_host.manifest import PluginManifest
        from yuki.plugin_host.approval import InMemoryApprovalStore, PluginApprovalService
        from pydantic import ValidationError
        base = self.manifest()
        none = PluginManifest(**base)
        require({p.value for p in PluginPermission} == set(self.catalog["permissions"]), "permission inventory")
        with raises(ValidationError):
            PluginManifest(**base, permissions=["admission.signal.register"])
        for name in self.catalog["permissions"]:
            with self.group("permissions/" + name):
                permission = PluginPermission(name)
                manifest = PluginManifest(**base, permissions=[name, name])
                require(manifest.permissions == (permission,) and manifest.manifest_hash != none.manifest_hash,
                        "grant declaration must affect hash")
                store = InMemoryApprovalStore()
                service = PluginApprovalService(store)
                with raises(ValueError):
                    await service.approve(none, approved_by="tester", permissions=(permission,))
                with raises(ValueError):
                    await service.approve(manifest, approved_by="tester", permissions=(permission, permission))
                require(await store.get(manifest.id) is None, "refused grant persisted")
                approved = await service.approve(manifest, approved_by="tester", permissions=(permission,))
                require(await store.get(manifest.id) == approved and approved.approved_permissions == (permission,)
                        and approved.manifest_hash == manifest.manifest_hash, "grant binding")
                require(await service.revoke(manifest.id) and await store.get(manifest.id) is None
                        and not await service.revoke(manifest.id), "grant revocation")
                self.record("permissions", name, "undeclared and duplicate denied, individual grant stored then revoked",
                            manifest_sha256=manifest.manifest_hash)

    async def events(self):
        from yuki_plugin_sdk import events, registrar
        from yuki_plugin_sdk.permissions import PluginPermission
        from yuki_plugin_sdk.errors import PluginPermissionError
        from yuki.plugin_host.extension_registry import ExtensionRegistry
        require({event.value for event in events.EventName} == set(self.catalog["events"]), "event inventory")
        with raises(ValueError):
            events.EventName("turn.autonomous_declined")
        require(events.NotificationHandler == Callable[[events.EventEnvelope], Awaitable[None]], "handler signature")
        for name in self.catalog["events"]:
            with self.group("events/" + name):
                registry = ExtensionRegistry()
                received = []

                async def handler(event):
                    received.append((event.event_id, event.name.value, event.payload))

                metadata = registrar.EventHookMetadata(id="probe", event=name)
                hook = registrar.EventHookRegistration(metadata, handler)
                with raises(PluginPermissionError):
                    registry.registrar("demo", ()).register_event_hook(hook)
                require(not registry.list(), "denied hook persisted")
                registry.registrar("demo", (PluginPermission.EVENT_SUBSCRIBE,)).register_event_hook(hook)
                record, = registry.list(plugin_id="demo")
                event = events.EventEnvelope(name=name, payload={"test": True})
                decoded = events.EventEnvelope.model_validate_json(event.model_dump_json())
                require(record.registration.metadata.event is decoded.name, "event routing mismatch")
                await record.registration.handler(decoded)
                require(received == [(event.event_id, name, {"test": True})]
                        and registry.remove_plugin("demo") == 1 and not registry.list(), "callback or removal")
                self.record("events", name, "denied ungranted hook, round-tripped envelope, invoked and removed callback")
        require(all("events/" + name in self.evidence for name in self.catalog["events"]), "incomplete callbacks")
        self.value("events.NotificationHandler", "verified callable signature and all eight callback payloads")

    async def echo(self):
        from pydantic import BaseModel
        from yuki_plugin_sdk import Plugin, PluginContext, PluginRegistrar, registrar
        from yuki_plugin_sdk.results import ToolResult, CommandResult
        from yuki_plugin_sdk.testing import FakePluginContext, PluginContractReport, run_plugin_contract_tests
        from yuki.plugin_host.approval import InMemoryApprovalStore
        from yuki.plugin_host.manifest import load_manifest
        folder = (EXT / "examples/plugins/com.example.echo").resolve()
        consumer = runpy.run_path(str(EXT / "api10_consumer.py"))
        digest = consumer["revision"](folder)
        owner = consumer["Consumer"](InMemoryApprovalStore())
        manifest = load_manifest(folder, yuki_version="4.2.1")
        ctx = FakePluginContext(manifest.id)
        require(isinstance(PluginContext.plugin_id, property) and ctx.plugin_id == manifest.id, "context projection")
        report = await run_plugin_contract_tests(folder, yuki_version="4.2.1")
        require(isinstance(report, PluginContractReport) and report.passed and report.plugin_id == manifest.id
                and report.checks == ("manifest", "permissions", "entrypoint", "register", "start", "stop"),
                "contract report")
        self.exported("testing.PluginContractReport", "validated six lifecycle stages on packaged Echo")
        self.exported("testing.run_plugin_contract_tests", "executed extension Echo through SDK contract runner")
        with raises(PermissionError):
            async with owner.running(folder, ctx, digest):
                raise AssertionError("unapproved consumer entered")
        await owner.approvals.approve(manifest, approved_by="local-test")
        with raises(PermissionError):
            async with owner.running(folder, ctx, "0" * 64):
                raise AssertionError("wrong package digest accepted")
        async with owner.running(folder, ctx, digest) as registry:
            by_kind = {item.kind.value: item.registration for item in registry.list(plugin_id=manifest.id)}
            require(len(by_kind) == 5, "Echo registration")
            tool = by_kind["tool"]
            command = by_kind["command"]
            plugin = tool.handler.__self__
            require(isinstance(plugin, Plugin), "lifecycle protocol")
            require(PluginRegistrar in type(registry.registrar(manifest.id, manifest.permissions)).__mro__,
                    "bound registrar")
            self.exported("PluginRegistrar", "extension consumer bound approved registrar and five extensions")
            require(await ctx.config.get("prefix") == "Echo", "start side effect")
            self.exported("PluginContext", "Echo started with isolated configuration")
            require(registrar.ToolHandler == Callable[[BaseModel], Awaitable[ToolResult | BaseModel]], "tool signature")
            result = await tool.handler(tool.input_model(text="probe"))
            require(isinstance(result, tool.output_model) and result.text == "Echo: probe"
                    and result.invocation_count == 1, "tool output")
            self.value("registrar.ToolHandler", "resolved handler type and checked Echo model and counter")
            require(registrar.CommandHandler == Callable[[BaseModel], Awaitable[CommandResult]], "command signature")
            reply = await command.handler(command.argument_model(text="sample"))
            require(isinstance(reply, CommandResult) and reply.text == "sample" and reply.data["characters"] == 6,
                    "command output")
            self.value("registrar.CommandHandler", "invoked bound command and checked typed response")
        require(not owner.active and not registry.list(), "consumer cleanup")
        with raises(RuntimeError):
            await tool.handler(tool.input_model(text="after"))
        self.exported("Plugin", "Echo registered and started, stopped tool refused after context exit")


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
        raise RuntimeError("external I/O forbidden for SDK probe")


if __name__ == "__main__":
    require(__debug__ and sys.argv[1:2] == ["--check"] and Path.cwd() == ROOT
            and os.environ.get("YUKI_WIN_IMAGE"), "call run inside win Docker")
    sys.addaudithook(offline)
    Path(sys.argv[3]).write_text(json.dumps(asyncio.run(Checks().run(Path(sys.argv[2])))))
