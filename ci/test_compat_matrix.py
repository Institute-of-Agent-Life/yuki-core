"""Partial or changed public assets never become an accepted compatibility input, and they are kept in the
host's controlled environment, never in the checkout."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from compat_matrix import asset_path, check_runtime, prepare, prepare_asset


@contextlib.contextmanager
def controlled(base):
    """A host of its own whose env root is base / "env", as K16 names it to every process of a run."""
    roots = {"format": 1, "hosts": {"fixture": {
        "platforms": {"any": {"controlled_root": str(base / "root"), "env_root": str(base / "env")}},
        "repos": {}, "protected": [], "toolchains": [], "archive": str(base / "archive"), "lock": str(base / "lock")}}}
    (base / "roots.json").write_text(json.dumps(roots), encoding="utf-8")
    with patch.dict(os.environ, {"YUKI_V4_ROOTS_PATH": str(base / "roots.json"), "YUKI_V4_HOST": "fixture"}):
        yield base / "env"


def public(name, data):
    return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "url": "https://github.com/Institute-of-Agent-Life/yuki-core/releases/download/v1/" + name}


class ConsumerInputs(unittest.TestCase):
    def test_docker_desktop_checks_the_arm_loader_when_binfmt_is_hidden(self):
        import compat_matrix as compat
        lock = {"platforms": {"linux-arm64": {}}}
        with tempfile.TemporaryDirectory() as tmp:
            loader = Path(tmp) / "loader"
            loader.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + b"\xb7\x00")
            with patch.dict(compat.os.environ, {"YUKI_V4_HOST": "win"}), \
                    patch.dict(compat.GUEST_LOADERS, {"arm64": str(loader)}), \
                    patch.object(compat, "native_target", return_value=("linux", "x86_64")), \
                    patch.object(Path, "is_file", return_value=True), patch.object(Path, "exists", return_value=False), \
                    patch.object(compat, "guest_runtime") as probe:
                target, emulation = compat.consumer_target(lock)
                self.assertEqual(target, ("linux", "arm64"))
                import released_host
                self.assertEqual(released_host.runner("linux"), emulation)
                probe.assert_not_called()
                runtime = {"linux_runtime": {"minimum_glibc": "2.39"}}
                with patch.object(compat.shutil, "which", return_value="curl"):
                    compat.check_runtime(runtime, emulation)
                probe.assert_called_once_with(runtime, target, [])
                probe.side_effect = ValueError("unavailable")
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    compat.check_runtime(runtime, emulation)
                loader.write_bytes(b"wrong machine")
                with self.assertRaisesRegex(ValueError, "AArch64"):
                    compat.consumer_target(lock)

    def test_original_linux_runtime_is_checked_before_replay(self):
        lock = {"linux_runtime": {"minimum_glibc": "2.39"}}
        with patch("compat_matrix.native_target", return_value=("linux", "arm64")):
            with patch(
                "compat_matrix.platform.libc_ver", return_value=("glibc", "2.36")
            ):
                with self.assertRaisesRegex(ValueError, "require glibc 2.39"):
                    check_runtime(lock)
            with patch(
                "compat_matrix.platform.libc_ver", return_value=("glibc", "2.41")
            ):
                with patch("compat_matrix.shutil.which", return_value=None):
                    with self.assertRaisesRegex(ValueError, "require curl"):
                        check_runtime(lock)
                with patch("compat_matrix.shutil.which", return_value="/usr/bin/curl"):
                    self.assertEqual(check_runtime(lock)["glibc"], "2.41")

    def test_verified_cache_and_partial_download(self):
        data = b"fixed original package"
        asset = {
            "name": "package.zip",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "url": "https://github.com/Institute-of-Agent-Life/yuki-core/releases/download/v1/package.zip",
        }
        with tempfile.TemporaryDirectory() as temporary, controlled(Path(temporary)):
            path = asset_path(asset)
            with patch("compat_matrix.urlopen", return_value=io.BytesIO(data[:-1])):
                with self.assertRaises(ValueError):
                    prepare_asset(asset)
            self.assertFalse(path.exists())
            self.assertEqual(list(path.parent.iterdir()), [])
            with patch("compat_matrix.urlopen", return_value=io.BytesIO(data)):
                self.assertEqual(prepare_asset(asset), path)
            with patch(
                "compat_matrix.urlopen",
                side_effect=AssertionError("cache redownloaded"),
            ):
                self.assertEqual(prepare_asset(asset), path)
                path.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    prepare_asset(asset)

    def test_mutable_branch_and_untrusted_downloads_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = {"name": "package.zip", "size": 1, "sha256": "0" * 64}
            for url in [
                "http://github.com/Institute-of-Agent-Life/yuki-core/releases/download/v1/package.zip",
                "https://raw.githubusercontent.com/Institute-of-Agent-Life/yuki-extensions/main/package.zip",
                "https://example.test/package.zip",
            ]:
                with self.subTest(url=url), controlled(Path(temporary)), self.assertRaises(ValueError):
                    prepare_asset({**asset, "url": url})

    def test_the_inputs_are_kept_in_the_controlled_environment_never_in_the_checkout(self):
        # A container runs the matrix from a read-only snapshot, which holds no ignored cache; K16 measures the
        # env root. What prepare() downloads, before the case runs, is where original_assets() looks for it.
        files = {name: name.encode() * 3 for name in ("signer.pub", "base.zip", "stable.zip", "candidate.zip")}
        lock = {"format": 1, "minimum_protocol_version": "1.0", "signer": public("signer.pub", files["signer.pub"]),
                "platforms": {"linux-arm64": {role: public(role + ".zip", files[role + ".zip"])
                                              for role in ("base", "stable", "candidate")}}}
        with tempfile.TemporaryDirectory() as temporary, controlled(Path(temporary)) as env_root:
            checkout = Path(temporary) / "checkout"
            (checkout / "ci").mkdir(parents=True)
            (checkout / "ci/compat-lock.json").write_text(json.dumps(lock), encoding="utf-8")
            with patch("compat_matrix.consumer_target", return_value=(("linux", "arm64"), None)), \
                    patch("compat_matrix.check_runtime", return_value={}), \
                    patch("compat_matrix.urlopen", side_effect=lambda url, timeout: io.BytesIO(files[url.rsplit("/", 1)[1]])):
                found = prepare(checkout)
            self.assertEqual(sorted(found), sorted(files))
            for asset in [lock["signer"], *lock["platforms"]["linux-arm64"].values()]:
                path = Path(found[asset["name"]])
                self.assertTrue(path.is_relative_to(env_root / "cache"), path)
                self.assertEqual(path.read_bytes(), files[asset["name"]])
                self.assertEqual(path, asset_path(asset))
            self.assertEqual(sorted(p.name for p in checkout.iterdir()), ["ci"])


if __name__ == "__main__":
    unittest.main()
