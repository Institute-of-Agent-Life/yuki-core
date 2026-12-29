"""Python 3.12 companion tests for E65. Run with the isolated API 10 SDK installed."""
import importlib
import inspect
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

from yuki_plugin_sdk.api import is_api_compatible, PLUGIN_API_VERSION
from yuki_plugin_sdk.errors import ManifestValidationError, PluginPermissionError
from yuki_plugin_sdk.namespace import is_valid_namespace_id, is_reserved_plugin_namespace
from yuki_plugin_sdk.testing import run_plugin_contract_tests
from yuki.plugin_host.manifest import load_manifest
from yuki.plugin_host.extension_registry import ExtensionRegistry

HERE = Path(__file__).resolve().parent
ECHO = HERE / "com.example.echo"
BUNDLED = HERE / "subscription-monitor"


PUBLIC_VALUES = {
    "events": ["NotificationHandler"],
    "api": ["PLUGIN_API_VERSION", "DEFAULT_FEATURES"],
    "context": ["ManagedRunner"],
    "permissions": ["HIGH_RISK_PERMISSIONS", "RESERVED_PLUGIN_NAMESPACES"],
    "namespace": ["NAMESPACE_ID_MAX_LENGTH", "NAMESPACE_MAX_DEPTH", "NAMESPACE_ID_REGEX",
                  "RESERVED_PLUGIN_NAMESPACE_PREFIXES"],
    "registrar": ["ToolHandler", "CommandHandler", "BackgroundRunner"],
}


class Consumer(unittest.IsolatedAsyncioTestCase):
    def test_public_names_and_lazy_package(self):
        subprocess.run([sys.executable, "-B", "-S", "-c", """
import sys, yuki_plugin_sdk as s
assert len(s.__all__) == 6 and s.PLUGIN_API_VERSION == '10.0'
assert 'yuki_plugin_sdk.plugin' not in sys.modules
assert 'yuki_plugin_sdk.context' not in sys.modules
for k in s.__all__: getattr(s,k)
import yuki_plugin_sdk.testing as t
assert len(t.__all__) == 21
for k in t.__all__: getattr(t,k)
assert not any(k == 'yuki' or k.startswith('yuki.') for k in sys.modules)
"""], check=True)

    def test_thirteen_public_module_values(self):
        for module, names in PUBLIC_VALUES.items():
            public = importlib.import_module("yuki_plugin_sdk." + module)
            for name in names:
                self.assertIsNotNone(getattr(public, name))

    def test_plugin_api_is_not_a_base_or_client_version(self):
        self.assertTrue(is_api_compatible("8.0", "8.1"))
        for pair in [("8.1", "8.0"), ("07.0", "7.1"), ("7.0", "broken"), ("9", "9.0")]:
            self.assertFalse(is_api_compatible(*pair))
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ECHO.name
            shutil.copytree(ECHO, folder)
            manifest = folder / "plugin.toml"
            original = manifest.read_text()
            for requested in ["9.0", "8.0", "9.1", "7.0", "10.0", "1.4", "19", "09.0", "broken"]:
                with self.subTest(version=requested):
                    manifest.write_text(original.replace('plugin_api = "10.0"', f'plugin_api = "{requested}"'))
                    if requested == "10.0":
                        self.assertEqual(load_manifest(folder, yuki_version="4.0.0").plugin_api, PLUGIN_API_VERSION)
                    else:
                        with self.assertRaises(ManifestValidationError):
                            load_manifest(folder, yuki_version="4.0.0")

    async def test_invalid_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ECHO.name
            shutil.copytree(ECHO, folder)
            manifest = folder / "plugin.toml"
            original = manifest.read_text()
            marker = folder / "imported"
            (folder / "echo_plugin.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()")
            for version in ("1.0", "8.9", "9.0", "9.99"):
                manifest.write_text(original.replace('plugin_api = "10.0"', f'plugin_api = "{version}"'))
                from yuki.plugin_host.discovery import PluginDiscovery
                item, = PluginDiscovery(Path(tmp), yuki_version="4.2.1").discover()
                self.assertEqual(item.record.status, "invalid")
                self.assertIsNone(item.manifest)
                report = await run_plugin_contract_tests(folder)
                self.assertEqual((report.passed, report.checks, report.error_category),
                                 (False, (), "ManifestValidationError"))
                self.assertFalse(marker.exists())

    def test_retired_scoring_surface(self):
        from yuki_plugin_sdk import api, events, registrar, permissions
        self.assertNotIn("admission.signal.v1", api.DEFAULT_FEATURES)
        self.assertNotIn("turn.autonomous_declined", [item.value for item in events.EventName])
        self.assertNotIn("admission.signal.register", [item.value for item in permissions.PluginPermission])
        self.assertFalse(hasattr(ExtensionRegistry().registrar("com.example.echo", ()),
                                 "register_admission_signal"))
        for module in (api, events, registrar, permissions):
            self.assertFalse(any(name.startswith("AdmissionSignal") for name in vars(module)))

    async def test_approval_bound_to_discovery(self):
        from yuki.plugin_host.admission import Admission
        from yuki.plugin_host.approval import InMemoryApprovalStore
        from yuki.plugin_host.loader import PluginLoader
        from yuki_plugin_sdk.permissions import PluginPermission

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ECHO.name
            shutil.copytree(ECHO, folder)
            manifest = folder / "plugin.toml"
            original = manifest.read_text()
            store = InMemoryApprovalStore()
            gate = Admission(folder, store, "4.2.1")
            self.assertEqual(gate.discover(), "pending_approval")
            first = gate.manifest.manifest_hash
            permissions = gate.manifest.permissions
            await gate.approve(first, "admin", permissions)
            manifest.write_text(original.replace('plugin_api = "10.0"', 'plugin_api = "9.0"'))
            with self.assertRaises(PermissionError):
                await gate.enable(first)
            self.assertEqual(gate.status, "invalid")
            manifest.write_text(original)
            self.assertEqual(gate.discover(), "pending_approval")
            self.assertEqual((await store.get(folder.name)).manifest_hash, first)
            with self.assertRaises(PermissionError):
                await gate.enable(first)
            manifest.write_text(original.replace('version = "0.1.0"', 'version = "0.1.1"'))
            with self.assertRaises(PermissionError):
                await gate.approve(first, "admin", permissions)
            second = gate.manifest.manifest_hash
            self.assertNotEqual(first, second)
            with self.assertRaises(ValueError):
                await gate.approve(second, "admin", (PluginPermission.MEMORY_DELETE,))
            await gate.approve(second, "admin", ())
            with self.assertRaises(PluginPermissionError):
                await gate.enable(second)
            self.assertEqual(gate.discover(), "pending_approval")
            await gate.approve(second, "admin", permissions)
            loaded, registry = await gate.enable(second)
            try:
                self.assertEqual(gate.status, "registered")
                self.assertIsInstance(registry, ExtensionRegistry)
            finally:
                PluginLoader.unload(loaded)

    def test_namespace_and_grants_are_distinct(self):
        self.assertTrue(is_valid_namespace_id("a"*64))
        self.assertTrue(is_valid_namespace_id("com.example.yuki.hello.world"))
        for v in ("a"*65, "x.y.z.a.b.c", "a..b", "9tools"):
            self.assertFalse(is_valid_namespace_id(v))
        self.assertTrue(is_reserved_plugin_namespace("memory.read"))
        self.assertFalse(is_reserved_plugin_namespace("memorytest.read"))
        from yuki_plugin_sdk.models import StrictModel
        with self.assertRaises(PluginPermissionError):
            ExtensionRegistry().registrar("com.example.echo", ()).register_config_schema(StrictModel)

    async def test_unmodified_original_echo_suite(self):
        suite = runpy.run_path(str(ECHO / "tests/test_echo_plugin.py"))
        names = sorted(name for name in suite if name.startswith("test_"))
        self.assertEqual(len(names), 4)
        for name in names:
            with self.subTest(test=name):
                fn = suite[name]
                if inspect.iscoroutinefunction(fn):
                    await fn()
                else:
                    fn()

    async def test_bundled_lifecycle_twice_and_module_cleanup(self):
        before = {k for k in sys.modules if k.startswith("_yuki_plugin_")}
        for _ in range(2):
            result = await run_plugin_contract_tests(BUNDLED)
            self.assertTrue(result.passed, result)
            self.assertEqual(result.checks, ("manifest", "permissions", "entrypoint", "register", "start", "stop"))
            self.assertEqual({k for k in sys.modules if k.startswith("_yuki_plugin_")}, before)

    async def test_manifest_and_permission_failures_stop_at_their_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ECHO.name
            shutil.copytree(ECHO, folder)
            manifest = folder / "plugin.toml"
            original = manifest.read_text()
            for before, after, checks, reason in [
                ('plugin_api = "10.0"', 'plugin_api = "9.1"', (), "ManifestValidationError"),
                ('"tool.register",', "", ("manifest","permissions","entrypoint"), "PluginPermissionError"),
            ]:
                manifest.write_text(original.replace(before, after))
                report = await run_plugin_contract_tests(folder)
                self.assertEqual((report.passed, report.checks, report.error_category), (False, checks, reason))


if __name__ == "__main__":
    import yuki_plugin_sdk as sdk
    import yuki_plugin_sdk.testing as testing

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Consumer)
    tests = [item.id() for item in suite]
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print(json.dumps(dict(api_version=sdk.PLUGIN_API_VERSION, tests=tests,
                          exports=[len(sdk.__all__), len(testing.__all__)],
                          module_values=sum(map(len, PUBLIC_VALUES.values())),
                          failure_count=len(result.failures) + len(result.errors),
                          skipped_count=len(result.skipped))))
    sys.exit(0 if result.wasSuccessful() and result.testsRun == len(tests) else 1)
