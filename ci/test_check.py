"""ci/check.py run on the Mac after the slot's other platform took it: the switch emptied this platform's
cargo downloads, and a card that builds still finds its crates when it first builds offline. The cases
that import check.py find every name they read from it. And what a card writes as evidence names neither
the home directory nor the lease's token."""
import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
import uuid

import check
import compat_matrix
from source import digest

sys.path.insert(0, str(Path(__file__).resolve().parent / 'v4'))
import budget  # noqa: E402  the module check.py imports

POLICY = budget.load_policy()
CASES = Path(__file__).resolve().parents[1] / 'tests/cases'
CRATE = 'registry/cache/index.crates.io-0000000000000000/axum-0.8.6.crate'  # what the cache gives offline


def builds_offline(command):
    """Whether command builds from the cargo cache alone: a cargo step but a fetch, run offline, or a
    card's case, which compiles offline."""
    return command[:2] != ['cargo', 'fetch'] and ('--offline' in command or command[1].endswith('worker.py'))


CARDS = {'CORE-901': {'builds': True, 'rust': True, 'capabilities': [], 'artifact': 'case-result.json',
                      'timeout_seconds': 60},
         'CORE-902': {'builds': True, 'capabilities': [], 'artifact': 'case-result.json', 'timeout_seconds': 60}}


def roots(base):
    """The Mac host, its two platforms sharing one slot, every path under base."""
    return {'format': 1, 'hosts': {'mac': {
        'platforms': {name: {'controlled_root': str(base / name / 'root'), 'env_root': str(base / name / 'env')}
                      for name in ('macos', 'linux-aarch64')},
        'repos': {}, 'protected': [], 'toolchains': [], 'archive': str(base / 'archive'),
        'lock': str(base / 'lock'), 'scan': []}}}


def checkout(root, cards=CARDS):
    """A checkout as a snapshot names it: its card registry and the record of its files."""
    files = {'ci/checks.json': json.dumps({'cards': cards, 'python': '%d.%d' % sys.version_info[:2],
                                           'seed': 1, 'clock': 0}).encode(),
             'Cargo.toml': b'[package]\nname = "yuki-core"\n', 'Cargo.lock': b'version = 4\n'}
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    record = {'commit': 'c' * 40, 'dirty': False, 'files': {name: digest(data) for name, data in files.items()}}
    record['tree_sha256'] = digest(json.dumps(record['files'], sort_keys=True).encode())
    (root / '.yuki-source.json').write_text(json.dumps(record), encoding='utf-8')


class WinParallelism(unittest.TestCase):
    def test_only_the_guarded_docker_target_gets_parallel_cargo(self):
        with patch.dict(os.environ, {"YUKI_V4_HOST": "win", "YUKI_V4_LEASE": "fixture",
                                     "YUKI_WIN_IMAGE": "sha256:" + "c"*64,
                                     "CARGO_TARGET_DIR": "/tmp/yuki/cargo-target",
                                     "CARGO_BUILD_JOBS": "999"}, clear=True), \
                patch.object(sys, "platform", "linux"), patch.object(Path, "is_file", return_value=True), \
                patch.object(os, "sched_getaffinity", create=True, return_value=set(range(64))) as affinity:
            self.assertEqual(check.clean_environment()["CARGO_BUILD_JOBS"], "32")
            affinity.return_value = set(range(4))
            self.assertEqual(check.clean_environment()["CARGO_BUILD_JOBS"], "4")
            for name in ("YUKI_V4_HOST", "YUKI_V4_LEASE", "YUKI_WIN_IMAGE", "CARGO_TARGET_DIR"):
                with patch.dict(os.environ, {name: ""}):
                    self.assertEqual(check.clean_environment()["CARGO_BUILD_JOBS"], "1")


class CratesAfterASwitch(unittest.TestCase):
    def test_a_card_that_builds_finds_its_crates_after_the_other_platform_emptied_them(self):
        for card in CARDS:
            with self.subTest(card=card), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                (base / 'repo').mkdir()
                checkout(base / 'repo')
                layout = roots(base)
                here = budget.platform_key(layout['hosts']['mac'])
                other = next(name for name in layout['hosts']['mac']['platforms'] if name != here)
                for name in (here, other):
                    (base / name / 'root').mkdir(parents=True)
                # This platform held the slot before, and its first lease bound its env root to the slot.
                earlier = budget.Lease(base / 'lock', 'check:CORE-001', POLICY, budget.host(layout, 'mac', platform=here))
                earlier.acquire(timeout=0)
                earlier.release()
                home = base / here / 'env' / POLICY['controlled_env']['CARGO_HOME']
                (home / CRATE).parent.mkdir(parents=True)
                (home / CRATE).write_bytes(b'crate')

                # The other platform takes the slot and, as designed, empties this one's downloads.
                taker = budget.Lease(base / 'lock', 'core:CORE-001', POLICY,
                                     budget.host(layout, 'mac', platform=other))
                taker.acquire(timeout=0)
                try:
                    taker.reclaim_inactive()
                finally:
                    taker.release()
                self.assertFalse((home / CRATE).exists(), 'the switch emptied the downloads')

                issued = []

                def execute(command, **options):
                    """cargo as the cache lets it answer: offline only with the crates there; online,
                    unless the environment keeps it offline, fetching them."""
                    command, env = [str(part) for part in command], options.get('env') or os.environ
                    cache = Path(env['CARGO_HOME']) / CRATE
                    online = command[:2] == ['cargo', 'fetch'] and '--offline' not in command \
                        and env.get('CARGO_NET_OFFLINE') != 'true'
                    if online:
                        cache.parent.mkdir(parents=True, exist_ok=True)
                        cache.write_bytes(b'crate')
                    found = cache.is_file()
                    issued.append((command, found))
                    code = 101 if not found and (builds_offline(command) or command[:2] == ['cargo', 'fetch']) else 0
                    stderr = b'error: no matching package named `axum` found\n' if code else b''
                    if code and options.get('check'):
                        raise subprocess.CalledProcessError(code, command, b'', stderr)
                    return subprocess.CompletedProcess(command, code, b'', stderr)

                def probe(command, environment):
                    return {'rustc --version': 'rustc 1.96.0 (0000000 2026-01-01)',
                            'rustc -vV': 'rustc 1.96.0\nhost: aarch64-unknown-linux-gnu',
                            'cargo --version': 'cargo 1.96.0 (0000000 2026-01-01)'}[' '.join(command)]

                # The fixture's host on whatever host runs the test (off a Mac the default is hjw); only the
                # slot this process may have inherited is left behind.
                clean = {k: v for k, v in os.environ.items() if k != 'YUKI_V4_LEASE'}
                with patch.dict(os.environ, dict(clean, YUKI_V4_HOST='mac'), clear=True), \
                        patch.object(check, 'ROOT', base / 'repo'), \
                        patch.object(budget, 'load_roots', lambda *a, **k: layout), \
                        patch.object(budget, 'observe_host', lambda cfg: 0), \
                        patch.object(budget, 'execute', execute), patch.object(check, 'probe', probe), \
                        patch('builtins.print'):
                    check.run_card(argparse.Namespace(card=card, out=base / 'out', fault=None))

                builds = [(command, found) for command, found in issued if builds_offline(command)]
                self.assertTrue(builds, issued)
                for command, found in builds:
                    self.assertTrue(found, f'{" ".join(command[:3])} ran offline without its crates: {issued}')


class OfflineMetadata(unittest.TestCase):
    def test_a_build_directory_built_from_another_source_is_cleaned_by_the_packages_of_the_build_s_own_target(self):
        # Astra (ci-headroom r1, B7): offline, the arm64 card's fetch unpacks the host's crates alone, and a cache
        # holding them all passes it without the other platforms' .crate files. cargo metadata for every platform
        # then fails offline; for the build's own target it needs none of them (ci-headroom report-b's probe: with
        # 3 Windows-only .crate files gone, exit 101 for every platform, exit 0 for aarch64-unknown-linux-gnu, which
        # unpacked 266 crates, none for Windows or wasm).
        triple, issued = 'aarch64-unknown-linux-gnu', []

        def execute(command, **options):
            issued.append(list(command))
            listed = {'packages': [{'name': 'yuki-core', 'source': None},
                                   {'name': 'serde', 'source': 'registry+https://github.com/rust-lang/crates.io-index'}]}
            return subprocess.CompletedProcess(command, 0, json.dumps(listed).encode() if 'metadata' in command else b'',
                                               b'')
        key = {name: name for name in check.schema()['generation_fields']}
        key.update(target={'triple': triple, 'explicit': False}, source_tree_sha256='a' * 64, source_dirty=False)
        with TemporaryDirectory() as tmp, patch.object(budget, 'execute', execute):
            target, logs = Path(tmp).resolve() / 'target', Path(tmp).resolve() / 'logs'
            target.mkdir()
            logs.mkdir()
            check.ready(target, key, 'ci', {}, logs)  # built from one source, then readied for another
            done = check.ready(target, dict(key, source_tree_sha256='b' * 64), 'ci', {}, logs)
        self.assertEqual(done['cleaned']['packages'], ['yuki-core'])
        metadata = [command for command in issued if command[:2] == ['cargo', 'metadata']]
        self.assertEqual(len(metadata), 1, issued)
        self.assertIn('--offline', metadata[0])
        self.assertIn('--filter-platform', metadata[0], 'listed for the build\'s own target')
        self.assertEqual(metadata[0][metadata[0].index('--filter-platform') + 1], triple)


class PublicEvidence(unittest.TestCase):
    """The evidence a card leaves is committed to a public repository. It names the home directory as {home},
    and the lease's token, which names a linux-aarch64 run's directory, not at all; what the run reads keeps the
    real paths. The home directory here is a fictional one, as Path.home() answers it on every platform (Windows
    reads USERPROFILE, not HOME), and each path is expected in this platform's format, as JSON writes it."""

    def test_a_card_in_the_arm64_container_writes_its_commands_and_inputs_without_home_or_token(self):
        # As in the Mac's linux-aarch64 container: the checkout and the output are in the run's directory, named by
        # the lease's token under the platform's root in the home directory, and the consumer matrix's public
        # inputs are in that root's cache.
        card = {'CORE-903': {'builds': False, 'consumer_matrix': True, 'capabilities': [],
                             'artifact': 'case-result.json', 'timeout_seconds': 60}}
        with TemporaryDirectory() as tmp:
            home, token = Path(tmp).resolve() / 'Users/sample', uuid.uuid4().hex
            run = home / '.yk41a/runs' / token
            checkout(run / 'src', card)
            cache = home / '.yk41a/cache/compat'
            inputs = {name: str(cache / ('0' * 64) / name) for name in ('signer.pub', 'macos.zip')}
            clean = {k: v for k, v in os.environ.items() if k not in ('YUKI_V4_HOST', 'YUKI_V4_OBSERVER')}

            def execute(command, **options):  # the worker leaves no case result: the manifest is written anyway
                return subprocess.CompletedProcess(command, 0, b'', b'')
            with patch.dict(os.environ, dict(clean, YUKI_V4_LEASE=token,
                                             YUKI_V4_WORKSPACE=str(Path(tmp).resolve() / 'workspace')), clear=True), \
                    patch.object(Path, 'home', return_value=home), \
                    patch.object(check, 'ROOT', run / 'src'), patch.object(budget, 'execute', execute), \
                    patch.object(compat_matrix, 'prepare', lambda root: inputs), patch('builtins.print'):
                check.run_card(argparse.Namespace(card='CORE-903', out=run / 'out/CORE-903/ci', fault=None))
            text = (run / 'out/CORE-903/ci/manifest.json').read_text(encoding='utf-8')
        manifest = json.loads(text)
        self.assertNotIn(json.dumps(str(home))[1:-1], text)  # the home directory as JSON writes it
        self.assertNotIn(token, text)
        root = Path('{home}/.yk41a')
        self.assertEqual(manifest['command'][-1], str(root / 'runs/<token>/out/CORE-903/ci'))
        self.assertEqual(manifest['worker_command'][1], str(root / 'runs/<token>/src/tests/harness/worker.py'))
        self.assertEqual(manifest['consumer_inputs'], {name: str(root / 'cache/compat' / ('0' * 64) / name)
                                                       for name in inputs})

    def test_a_stage_record_names_the_roots_a_switch_left_without_home(self):
        # A Mac without Docker: the switch to macOS leaves the linux-aarch64 root, and the record says which.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / 'Users/sample'
            layout = {'format': 1, 'hosts': {'mac': {
                'platforms': {'macos': {'controlled_root': str(base / 'workspace/mac'),
                                        'env_root': str(home / '.yk41')},
                              'linux-aarch64': {'controlled_root': str(home / '.yk41a'),
                                                'docker': {'platform': 'linux/arm64'}}},
                'repos': {}, 'protected': [], 'toolchains': [], 'archive': str(base / 'archive'),
                'lock': str(base / 'workspace/mac/lock'), 'scan': []}}}
            out = base / 'out'
            out.mkdir()

            def absent(*args, **kwargs):
                raise FileNotFoundError(2, 'No such file or directory', 'docker')
            with patch.dict(os.environ, {'YUKI_V4_WORKSPACE': str(base / 'workspace')}), \
                    patch.object(Path, 'home', return_value=home), \
                    patch.object(budget, 'docker', absent), patch.object(budget, 'observe_host', lambda cfg: 0):
                cfg = budget.host(layout, 'mac', platform='macos')
                lease = budget.Lease(cfg['lock'], 'check:CORE-901', POLICY, cfg)
                lease.acquire(timeout=0)
                try:
                    check.k16_stage((lease, cfg, POLICY), lambda: time.sleep(0.05), out, {'card': 'CORE-901'})
                finally:
                    lease.release()
            text = (out / 'k16-stage.json').read_text(encoding='utf-8')
        switched = json.loads(text)['switch']['linux-aarch64']['skipped']
        self.assertTrue(switched)
        self.assertNotIn(json.dumps(str(home))[1:-1], text)
        # A switch names each target it skipped as <the platform's root>/<its folder>.
        self.assertTrue(all(key.startswith(str(Path('{home}/.yk41a')) + '/') for key in switched), switched)


class CaseWorkspace(unittest.TestCase):
    def test_a_case_in_the_arm64_container_reads_the_workspace_its_container_names(self):
        # A case runs from the run's snapshot, no checkout of the workspace, under the home directory: without the
        # workspace its container names (YUKI_V4_WORKSPACE) it takes the run's directory for it, and writes a path
        # beside that directory as one under {home} (CORE-060, "evidence paths are written as ...").
        with patch.dict(os.environ, {'YUKI_V4_WORKSPACE': '/Volumes/sample/workspace'}):
            self.assertEqual(check.clean_environment().get('YUKI_V4_WORKSPACE'), '/Volumes/sample/workspace')


class WhatCasesRead(unittest.TestCase):
    def test_a_case_that_imports_check_reads_only_names_check_py_defines(self):
        # A name check.py imports inside one of its functions is not one of its attributes: a case reading
        # it fails with AttributeError when it runs, not before.
        for path in sorted(CASES.glob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            if not any(isinstance(node, ast.Import) and any(alias.name == 'check' and alias.asname is None
                                                            for alias in node.names) for node in ast.walk(tree)):
                continue
            read = {node.attr for node in ast.walk(tree)
                    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'check'}
            with self.subTest(case=path.name):
                self.assertTrue(read)
                self.assertEqual(sorted(name for name in read if not hasattr(check, name)), [])


if __name__ == '__main__':
    unittest.main()
