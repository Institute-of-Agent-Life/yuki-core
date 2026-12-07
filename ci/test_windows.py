"""The Linux arm64 runner: ci/windows.py --linux-arm64 runs a card or the suite in Docker on the Mac, in
the Mac's one K16 slot, with the source read-only and every byte it writes under the platform's env root."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import windows
from windows import budget
from source import digest

POLICY = json.loads((Path(__file__).resolve().parent / 'v4/budget-policy.json').read_text(encoding='utf-8'))
TOKEN = 't' * 32
NAME = re.compile(r'yuki-v41-[a-z0-9-]+-[0-9a-f]{32}')


def roots(base):
    """A Mac host whose linux-aarch64 platform runs in Docker, every path under base."""
    return {'format': 1, 'hosts': {'mac': {
        'platforms': {'macos': {'controlled_root': str(base / 'mac'), 'env_root': str(base / 'yk41')},
                      'linux-aarch64': {'controlled_root': str(base / 'arm64'), 'transfer': str(base / 'transfer'),
                                        'docker': {'platform': 'linux/arm64', 'memory': '5g',
                                                   'raw': str(base / 'Docker.raw')}}},
        'repos': {}, 'protected': [], 'toolchains': [], 'archive': str(base / 'archive'),
        'lock': str(base / 'lock'), 'scan': []}}}


def snapshot(path, cards):
    """A source snapshot as the launcher packs it: its files and the record that names them."""
    files = {'ci/checks.json': json.dumps({'cards': cards}).encode()}
    record = {'commit': 'c' * 40, 'dirty': False, 'files': {name: digest(data) for name, data in files.items()}}
    record['tree_sha256'] = digest(json.dumps(record['files'], sort_keys=True).encode())
    with zipfile.ZipFile(path, 'w') as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
        bundle.writestr('.yuki-source.json', json.dumps(record))
    return path


def mounts(argv):
    """Each --mount of a docker run line as a dict of its fields."""
    found = []
    for at, arg in enumerate(argv):
        if arg == '--mount':
            fields = dict(part.partition('=')[::2] for part in argv[at + 1].split(','))
            found.append(fields)
    return found


def value(argv, option):
    return argv[argv.index(option) + 1]


class Arm64Runner(unittest.TestCase):
    def test_a_run_takes_the_mac_slot_first_and_runs_sealed_in_a_container(self):
        events, started = [], []

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / 'transfer').mkdir()
            (base / 'Docker.raw').write_bytes(b'')
            env_root = base / 'arm64'

            class Lease:
                def __init__(self, directory, owner, policy, host=None):
                    self.directory, self.host, self.token = Path(directory), host, TOKEN
                    self.recovery, self.lost, self.vouched = None, None, []

                def acquire(self, timeout=0):
                    events.append(('acquire', sorted(p.name for p in env_root.rglob('*')) if env_root.exists() else []))

                def vouch(self, name):
                    self.vouched.append(name)

                def still_held(self):
                    return True

                def reclaim_inactive(self):
                    return {}

                def reclaim(self, *args, **kwargs):
                    return {}

                def open_stage(self, name):
                    pass

                def close_stage(self, name):
                    pass

                def release(self):
                    events.append(('release',))

            def docker(*args, **kwargs):
                events.append(('docker', args[0]))
                return ''

            def execute(command, **options):
                events.append(('execute', list(command)))
                started.append((list(command), list(lease[0].vouched)))
                time.sleep(0.2)  # the stage's in-flight observation overlaps the work
                return subprocess.CompletedProcess(command, 0, b'', b'')

            lease = []

            def make(*args, **kwargs):
                lease.append(Lease(*args, **kwargs))
                return lease[-1]

            zipped = snapshot(base / 'transfer' / 'r.zip', {'CORE-001': {}})
            settings = {'run_id': 'r', 'zip_sha256': digest(zipped.read_bytes()), 'host': 'mac',
                        'platform': 'linux-aarch64', 'snapshot': str(zipped), 'mode': 'card', 'card': 'CORE-001',
                        'fault': None, 'host_candidate': False, 'release_candidate': False, 'dirty': False,
                        'runner': '', 'roots_path': str(base / 'transfer/r-roots.json'),
                        'policy_path': str(base / 'transfer/r-policy.json'), 'roots_sha256': 'r' * 64,
                        'policy_sha256': 'p' * 64, 'image': 'yuki-v41/linux-arm64:0123456789ab',
                        'workspace': str(base)}
            with patch.object(windows.budget, 'Lease', make), patch.object(windows.budget, 'execute', execute), \
                    patch.object(windows, 'docker', docker), patch('builtins.print'):
                windows.drive(settings, roots(base), POLICY, measure=lambda: 0)

        self.assertEqual(events[0], ('acquire', []), 'the slot is taken before any docker call or file')
        self.assertEqual(len(started), 1, events)
        argv, vouched = started[0]
        self.assertEqual(argv[:2], ['docker', 'run'])
        self.assertIn('--rm', argv)
        self.assertIn('--read-only', argv)  # nothing lands in the container's own layer
        self.assertFalse({'-v', '--volume', '--volumes-from'} & set(argv))
        image = argv.index('yuki-v41/linux-arm64:0123456789ab')
        self.assertEqual(argv[image + 1:image + 3], ['python3', 'ci/check.py'])
        name = value(argv, '--name')
        self.assertRegex(name, NAME)
        self.assertEqual(value(argv, '--hostname'), name)
        self.assertIn(name, vouched, 'the lease vouches for the container before it starts')
        found = mounts(argv)
        self.assertTrue(found)
        for mount in found:
            self.assertEqual((mount.get('type'), mount.get('source')), ('bind', mount.get('target')), mount)
        source = str(env_root / 'runs' / TOKEN / 'src')
        self.assertIn(source, [m['source'] for m in found if 'readonly' in m])
        writable = [m['source'] for m in found if 'readonly' not in m]
        self.assertTrue(writable)
        for path in writable:
            self.assertTrue(Path(path) == env_root or env_root in Path(path).parents, path)
        self.assertEqual(events[-1], ('release',))

    def test_a_container_inherits_the_slot_only_when_its_holder_vouched_for_it(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), 'mac', platform='linux-aarch64')
            holder = budget.Lease(cfg['lock'], 'core:CORE-001', POLICY, cfg)
            holder.acquire(timeout=0)
            container = 'yuki-v41-core-001-' + '0' * 32
            try:
                with patch.object(budget.socket, 'gethostname', return_value=container):
                    with self.assertRaises(budget.Busy):
                        budget.Inherited(cfg, POLICY, holder.token)
                    holder.vouch(container)
                    self.assertTrue(budget.Inherited(cfg, POLICY, holder.token).still_held())
                    with patch.object(budget.socket, 'gethostname', return_value='yuki-v41-core-001-' + '1' * 32):
                        with self.assertRaises(budget.Busy):
                            budget.Inherited(cfg, POLICY, holder.token)
            finally:
                holder.release()

    def test_a_container_measures_the_host_through_its_holder(self):
        answers = iter([1234, OSError('2 entries could not be read')])

        def measure():
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with TemporaryDirectory() as tmp:
            directory, stop = Path(tmp), threading.Event()
            server = threading.Thread(target=budget.answer_observations, args=(directory, measure, stop), daemon=True)
            server.start()
            try:
                with patch.dict(os.environ, {'YUKI_V4_OBSERVER': str(directory), 'YUKI_V4_HOST': 'mac'}):
                    self.assertEqual(budget.observe_host({'name': 'mac'}), 1234)
                    with self.assertRaisesRegex(OSError, 'could not be read'):
                        budget.observe_host({'name': 'mac'})
                    # Another host, such as a case's fixture host, is measured where it is.
                    self.assertEqual(budget.observe_host({'name': 'fixture', 'measured': [], 'repos': {}}), 0)
            finally:
                stop.set()
                server.join()
            self.assertEqual(sorted(p.name for p in directory.iterdir()), [], 'each question and answer is gone')


if __name__ == '__main__':
    unittest.main()
