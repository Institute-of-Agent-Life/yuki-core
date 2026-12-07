"""The Mac's one K16 slot as its two platforms share it: macOS natively, and linux-aarch64 in Docker, where a
card inherits the slot from the holder that started its container."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'v4'))
import budget  # noqa: E402

POLICY = budget.load_policy()


def free(paths):
    """The open-file probe, finding nothing held."""
    return {'held': {}, 'complete': True, 'method': 'stub', 'scope': 'fixture'}


def roots(base):
    """The Mac host, its macOS platform and its linux-aarch64 platform in Docker sharing one slot, every path
    under base."""
    return {'format': 1, 'hosts': {'mac': {
        'platforms': {'macos': {'controlled_root': str(base / 'mac'), 'env_root': str(base / 'yk41')},
                      'linux-aarch64': {'controlled_root': str(base / 'arm64'), 'transfer': str(base / 'mac/transfer'),
                                        'docker': {'platform': 'linux/arm64', 'memory': '5g',
                                                   'raw': str(base / 'Docker.raw')}}},
        'repos': {}, 'protected': [], 'toolchains': [], 'archive': str(base / 'archive'),
        'lock': str(base / 'mac/lock'), 'scan': []}}}


def files(directory):
    """Each file in directory, by name, with its bytes."""
    return {path.name: path.read_bytes() for path in sorted(Path(directory).iterdir()) if path.is_file()}


class InheritedInAContainer(unittest.TestCase):
    def test_a_card_in_a_container_reclaims_without_writing_the_lock(self):
        # The container has the lock mounted read-only. A card there that inherited the slot reclaims its
        # target over the warning line, and leaves the lock as it found it.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), 'mac', platform='linux-aarch64')
            holder = budget.Lease(cfg['lock'], 'core:suite', POLICY, cfg)
            holder.acquire(timeout=0)
            try:
                left = Path(cfg['env_root']) / POLICY['controlled_env']['CARGO_TARGET_DIR'] / 'left.o'
                left.parent.mkdir(parents=True)
                left.write_bytes(b'left')
                container = 'yuki-v41-core-061-' + '0' * 32
                holder.vouch(container)
                before = files(cfg['lock'])
                with patch.object(budget.socket, 'gethostname', return_value=container):
                    reclaimed = budget.Inherited(cfg, POLICY, holder.token).reclaim(probe=free)
                self.assertEqual(files(cfg['lock']), before)
                self.assertFalse(left.exists())
                self.assertEqual(reclaimed['skipped'], {})
            finally:
                holder.release()


if __name__ == '__main__':
    unittest.main()
