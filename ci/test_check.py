"""ci/check.py run on the Mac after the slot's other platform took it: the switch emptied this platform's
cargo downloads, and a card that builds still finds its crates when it first builds offline. And the cases
that import check.py find every name they read from it."""
import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check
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


def checkout(root):
    """A checkout as a snapshot names it: its card registry and the record of its files."""
    files = {'ci/checks.json': json.dumps({'cards': CARDS, 'python': '%d.%d' % sys.version_info[:2],
                                           'seed': 1, 'clock': 0}).encode(),
             'Cargo.toml': b'[package]\nname = "yuki-core"\n', 'Cargo.lock': b'version = 4\n'}
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    record = {'commit': 'c' * 40, 'dirty': False, 'files': {name: digest(data) for name, data in files.items()}}
    record['tree_sha256'] = digest(json.dumps(record['files'], sort_keys=True).encode())
    (root / '.yuki-source.json').write_text(json.dumps(record), encoding='utf-8')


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
