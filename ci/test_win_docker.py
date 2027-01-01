import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
import zipfile
from unittest.mock import patch

import win_docker as win


def archive(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            if body is None:
                info.type, info.linkname = tarfile.SYMTYPE, "../elsewhere"
                bundle.addfile(info)
            else:
                info.size = len(body)
                bundle.addfile(info, io.BytesIO(body))
    return stream


class WinDocker(unittest.TestCase):
    def test_targeted_run_cannot_request_release_or_footprint(self):
        from win_focus import selected

        registry = {"core": {"rust": True}, "measure": {"rust": True, "footprint": True},
                    "bundle": {"rust": True, "release": True}, "sdk": {"released_host": True}}
        self.assertEqual(selected(["core"], registry), ["core"])
        for cards in ([], ["other"], ["core", "core"], ["bundle"], ["measure"], ["sdk"]):
            with self.assertRaises(ValueError):
                selected(cards, registry)

    def test_busy_project_image_and_unknown_cache_prevent_a_run(self):
        with patch.object(win, "remote") as call:
            call.return_value.stdout = b"container-id\n"
            with self.assertRaises(ValueError):
                win.cache_reserve(["sha256:" + "f"*64])
            call.return_value.stdout = b""
            with self.assertRaises(ValueError):
                win.cache_reserve(["sha256:" + "f"*64])
            call.side_effect = [subprocess.CompletedProcess([], 0, stdout=data)
                                for data in (b"", b"Build Cache 34.92MB\n")]
            self.assertGreaterEqual(win.cache_reserve(["sha256:" + "f"*64]), 34920000)

    def test_single_nonblocking_slot_across_repositories(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.jsonl"
            with win.Journal(path):
                with self.assertRaises(BlockingIOError):
                    with win.Journal(path):
                        self.fail("a second checkout obtained the slot")
            with win.Journal(path):
                pass

    def test_evidence_cannot_grow_one_byte_beyond_capacity(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                win.receive(archive({"extra": b"x"}), root, win.TOTAL_BYTES)
            self.assertEqual(list(root.iterdir()), [])

    def test_our_images_only_and_each_layer_once(self):
        a, b = ("sha256:" + c * 64 for c in ("a", "b"))
        calls = []
        def docker(*args, **kwargs):
            calls.append(args)
            if args[1] == "ls":
                self.assertIn("reference=yuki-core/ci-win:*", args)
                self.assertIn("label=io.yuki.ci.recipe", args)
                data = f"{a}\n{b}\n{b}\n"
            elif args[1] == "inspect":
                data = f'{a} 32 ["layer1","layer2"]\n{b} 41 ["layer1","layer2","layer3"]\n'
            else:
                self.fail(args)
            return subprocess.CompletedProcess(args, 0, stdout=data.encode())
        with patch.object(win,"remote",side_effect=docker), patch.object(win, "cache_reserve", return_value=0):
            self.assertEqual(win.image_bytes(b),41)
            with self.assertRaises(ValueError):
                win.image_bytes("sha256:" + "c"*64)

    def test_guest_measures_elapsed_time_across_wall_clock_corrections(self):
        from types import SimpleNamespace
        from unittest.mock import mock_open
        from win_budget import SLOT_BYTES, guest, storage_record

        vfs = SimpleNamespace(f_blocks=SLOT_BYTES, f_frsize=1, f_bfree=SLOT_BYTES - 7)
        output = mock_open()
        with (patch("sys.argv", ["guest", str(SLOT_BYTES), "true"]),
              patch.object(Path, "read_text", return_value="tmpfs /tmp/yuki tmpfs rw 0 0"),
              patch.object(Path, "mkdir"), patch.object(Path, "open", output),
              patch("os.statvfs", return_value=vfs, create=True),
              patch("time.time_ns", side_effect=[10**10, 8 * 10**9, 20 * 10**9]),
              patch("time.monotonic_ns", side_effect=[0, 10, 20, 30]),
              patch("subprocess.Popen") as start, patch("subprocess.run")):
            start.return_value.wait.return_value = 0
            with self.assertRaises(SystemExit) as stopped:
                guest()
        self.assertEqual(stopped.exception.code, 0)
        trace = json.loads("".join(call.args[0] for call in output().write.call_args_list))
        record = storage_record(0, 0, 0, trace)
        self.assertEqual(record["ended_ns"] - record["started_ns"], 20)
        self.assertEqual(record["peak_bytes"], 7)

    def test_monitor_rejects_spikes_discontinuities_and_unbounded_writes(self):
        from win_budget import storage_record, SLOT_BYTES, TOTAL_BYTES
        self.assertEqual(TOTAL_BYTES, 60_000_000_000)
        room = TOTAL_BYTES - SLOT_BYTES
        trace = dict(limit_bytes=SLOT_BYTES, samples=[[1, 1], [2, SLOT_BYTES], [3, 2]])
        good = storage_record(room, 0, 0, trace)
        self.assertEqual(good["peak_bytes"], TOTAL_BYTES)
        for bad in (dict(trace, limit_bytes=SLOT_BYTES+1),
                    dict(trace, samples=[[1,1],[2,SLOT_BYTES+1],[3,2]]),
                    dict(trace, samples=[[1,1],[2,2]]),
                    dict(trace, samples=[[1,1],[2,-1],[3,2]]),
                    dict(trace, samples=[[1,1],[1,1],[3,2]]),
                    dict(trace, samples=[[1,1],[60000000000,1],[60000000001,2]]), None):
            with self.assertRaises(ValueError):
                storage_record(room,0,0,bad)
        for args in [(room+1,0,0), (0,TOTAL_BYTES+1,0), (0,0,SLOT_BYTES+1), (None,0,0), (True,0,0)]:
            with self.assertRaises(ValueError):
                storage_record(*args,trace)

    def test_shared_roots_count_independent_copies_once_per_inode(self):
        from win_budget import Journal
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for repo in ("core", "extensions", "desktop", "unrelated"):
                (root / repo).mkdir()
                (root / repo / "package").write_bytes(b"abc")
            os.link(root / "core/package", root / "desktop/link")
            with Journal(root / "history.jsonl") as task:
                task.outputs.update(root / r for r in ("core", "extensions", "desktop"))
                item = (root / "core/package").stat()
                dirs = [r.stat() for r in task.outputs]
                self.assertEqual(task.retained(), 3 * max(item.st_size, item.st_blocks * 512)
                                 + sum(max(d.st_size, d.st_blocks * 512) for d in dirs))

    def test_restart_preserves_peak_and_unknown_history_stops_writes(self):
        from win_budget import Journal, TOTAL_BYTES
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/"history.jsonl"
            with Journal(path) as first:
                first.finish("first", 950, "failed")
            with Journal(path) as second:
                self.assertEqual(second.peak,950)
                second.finish("retry", 30, "ok")
            with Journal(path) as final:
                self.assertEqual(final.peak,950)
                final.finish("over", TOTAL_BYTES+1, "failed")
            with self.assertRaises(ValueError):
                with Journal(path):
                    self.fail("overage was forgotten")
            path.write_text("{")
            with self.assertRaises(ValueError):
                with Journal(path):
                    self.fail("corrupt history was ignored")

    def test_interrupted_attempt_keeps_its_upper_bound_without_a_trace(self):
        from win_budget import Journal, SLOT_BYTES
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "history.jsonl"
            with Journal(log) as first:
                first.finish("first", 30, "start", reserved_bytes=SLOT_BYTES)
            with Journal(log) as retry:
                self.assertEqual(retry.peak, 30 + SLOT_BYTES)
                retry.finish("retry", 50, "ok")
            with Journal(log) as last:
                self.assertEqual(last.peak, 30 + SLOT_BYTES)

    def test_no_unbounded_cold_pull_or_build(self):
        image = "sha256:" + "1" * 64
        hit = subprocess.CompletedProcess([], 0, stdout=image.encode())
        miss = subprocess.CompletedProcess([], 0, stdout=b"")
        lock = (win.ROOT / "ci/compat-lock.json").read_bytes()
        fingerprint = win.digest(b"recipe\0" + lock)
        with patch.object(win, "remote", side_effect=[miss,hit]) as run:
            with self.assertRaisesRegex(ValueError,"image"):
                win.build_image(b"recipe")
            self.assertEqual(win.build_image(b"recipe")["image_id"], image)
            lookup, repeat = run.call_args_list
            self.assertEqual(lookup, repeat)
            self.assertIn("label=io.yuki.ci.recipe=" + fingerprint, lookup.args)
        with patch.object(win, "remote", return_value=subprocess.CompletedProcess([], 0, stdout=b"ci:latest")):
            with self.assertRaises(ValueError):
                win.build_image(b"recipe")

    def test_snapshot_omits_untracked_files_and_checks_received_bytes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / win.RECIPE).parent.mkdir(parents=True)
            for name in (win.RECIPE, "ci/win_docker.py", "untracked.txt"):
                (root / name).write_text(name)
            git = ["git", "-C", tmp]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", win.RECIPE, "ci/win_docker.py"], check=True)
            subprocess.run([*git, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                            "commit", "-q", "-m", "fixture"], check=True)
            stream = io.BytesIO()
            with patch("sys.stderr"):
                source = win.snapshot(root, stream)
            self.assertTrue(source["dirty"])
            # CORE-060 repacks checkout files in a ZIP as the historical runner would.
            checkout = root / "guest"
            with tarfile.open(fileobj=stream, mode="r:gz") as archive:
                archive.extractall(checkout, filter="data")
            with zipfile.ZipFile(io.BytesIO(), "w") as bundle:
                bundle.write(checkout / win.RECIPE, win.RECIPE)
            stream.seek(0)
            received = root / "received"
            received.mkdir()
            win.receive(stream, received)
            self.assertEqual(set(source["files"]), {win.RECIPE, "ci/win_docker.py"})
            self.assertFalse((received / "untracked.txt").exists())
            self.assertEqual(win.source_identity(received), source)
            (received / win.RECIPE).write_text("changed")
            with self.assertRaisesRegex(ValueError, "source hash mismatch"):
                win.source_identity(received)

    def test_carried_wheel_requires_the_locked_digest_and_host(self):
        import plugin_api10 as api

        body = b"locked wheel"
        file = {"filename": "one-1-py3-none-any.whl", "url": "https://files.pythonhosted.org/one",
                "hashes": {"sha256": win.digest(body)}}

        def fetch(line, **served):
            index = json.dumps({"files": [dict(file, **served)]}).encode()
            with patch.object(api, "urlopen", side_effect=[io.BytesIO(index), io.BytesIO(body)]):
                return api.wheel(line)

        line = "one==1 --hash=sha256:" + win.digest(body)
        self.assertEqual(fetch(line), (file["filename"], body))
        other = "one==1 --hash=sha256:" + win.digest(b"other")
        for refused, served in ((other, {}), (other, {"hashes": {"sha256": win.digest(b"other")}}),
                                (line, {"url": "https://example.invalid/one"}), (line, {"filename": "../one.whl"})):
            with self.subTest(served=served), self.assertRaises(ValueError):
                fetch(refused, **served)

    def test_carried_release_requires_the_original_digest_and_size(self):
        import released_host as rh
        import time

        body = b"locked plugin"
        expected = win.digest(body)
        address = rh.url(rh.sc.CORE, rh.sc.tag(rh.sc.LATEST), rh.MAIN)
        with TemporaryDirectory() as tmp, patch.dict(os.environ, YUKI_V4_HOST="win"):
            cached, dest = Path(tmp) / "input", Path(tmp) / "output"
            with patch("compat_matrix.asset_path", return_value=cached) as mapped, patch.object(rh, "urlopen") as net:
                for data in (body[:-1], body + b"!", body[::-1]):
                    cached.write_bytes(data)
                    with self.assertRaises(rh.sc.Refused):
                        rh.download(address, dest, len(body), expected, time.monotonic()+5)
                    self.assertFalse(dest.exists())
                cached.write_bytes(body)
                rh.download(address, dest, len(body), expected, time.monotonic()+5)
                self.assertEqual(dest.read_bytes(), body)
                mapped.assert_called_with({"name": rh.MAIN, "sha256": expected})
                net.assert_not_called()

    def test_only_the_fixed_ssh_host_and_desktop_engine_run_the_image(self):
        with patch.object(win.subprocess, "run") as run:
            win.remote("run", "image", "sh", "-c", win.RUN)
        argv = run.call_args.args[0]
        self.assertEqual((argv[0], argv[-2]), ("ssh", "win"))
        self.assertIn("BatchMode=yes", argv)
        self.assertEqual(shlex.split(argv[-1]), [win.DOCKER, "--context", "desktop-linux",
                                                 "run", "image", "sh", "-c", win.RUN])

    def test_rejects_non_container_or_non_amd64_guest(self):
        for system, machine, docker in [("Linux", "x86_64", False), ("Linux", "aarch64", True),
                                        ("Darwin", "x86_64", True)]:
            with patch.object(win.platform, "system", return_value=system), \
                    patch.object(win.platform, "machine", return_value=machine), \
                    patch.object(Path, "is_file", return_value=docker), self.assertRaises(ValueError):
                win.container_runner()

    def test_archive_cannot_escape_or_supply_a_receipt(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            for name, body in [("../x", b"x"), ("/tmp/x", b"x"), ("link", None), ("./win-docker.json", b"{}")]:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    win.receive(archive({name: body}), out)
            self.assertEqual(list(out.iterdir()), [])

    def test_failed_ssh_or_different_container_cannot_issue_a_receipt(self):
        recipe = b"recipe"
        image = win.runner("sha256:" + "1" * 64, win.digest(recipe))
        suite = b'{"verified":true}'
        for code, observed in [(1, image), (0, dict(image, host="hjw")), (0, image)]:
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / "attempt"
                stage = json.dumps(dict(runner=observed, peak_observed=42, suite_sha256=win.digest(suite))).encode()

                def execute(*args, input, stdout):
                    self.assertIsInstance(input, bytes)
                    self.assertEqual(stdout, subprocess.PIPE)
                    self.assertIn(image["image_id"], args)
                    self.assertIn("linux/amd64", args)
                    self.assertNotIn("--mount", args)
                    self.assertIn("--ipc=none", args)
                    self.assertIn("--read-only", args)
                    self.assertIn(win.MOUNT, args)
                    self.assertIn("--pull=never",args)
                    self.assertIn("--rm", args)
                    self.assertIn("--init", args)
                    trace = dict(limit_bytes=win.SLOT_BYTES, samples=[[1,1],[2,43],[3,1]])
                    reply = archive({"suite.json": suite, "k16-stage.json": stage,
                                     "rust-usage.json": json.dumps(trace).encode()}).getvalue()
                    return subprocess.CompletedProcess(args, code, stdout=reply)

                with patch.object(win.sys, "argv", ["win_docker.py", "--out", str(out)]), \
                        patch.object(win, "build_image", return_value=image), \
                        patch.object(win, "image_bytes", return_value=121), \
                        patch.object(win, "project_outputs", return_value=[]), \
                        patch.object(win, "HISTORY", Path(tmp)/"history.jsonl"), \
                        patch.object(win, "snapshot", return_value={"files": {win.RECIPE: win.digest(recipe)}}), \
                        patch.object(win, "remote", side_effect=execute), patch("builtins.print"):
                    if observed != image:
                        with self.assertRaises(ValueError):
                            win.main()
                    else:
                        self.assertEqual(win.main(), code)
                self.assertEqual((out / "win-docker.json").exists(), code == 0 and observed == image)
                self.assertEqual((out / "suite.json").read_bytes(), suite)
