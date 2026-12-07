"""The Mac's one K16 slot as its two platforms share it: macOS natively, and linux-aarch64 in Docker, where a
card inherits the slot from the holder that started its container."""
import os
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


def fill(root):
    """What a linux-aarch64 run leaves in its root: its target, its cargo downloads and a run directory."""
    names = POLICY['controlled_env']
    paths = [root / names['CARGO_TARGET_DIR'] / folder / 'unit.o' for folder in ('a', 'b', 'c')]
    paths += [root / names['CARGO_HOME'] / 'registry/cache/crate.crate', root / 'runs' / ('f' * 32) / 'left.txt']
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'left')
    return paths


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


class FirstRun(unittest.TestCase):
    def test_a_mac_where_arm64_never_ran_is_measured_once_the_slot_is_held(self):
        # A Mac, or a macOS CI job, with these roots and no linux-aarch64 run yet: neither the platform's root
        # nor its transfer directory exists, and the host's first observation measures them all.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), 'mac', platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            holder.acquire(timeout=0)
            try:
                total = budget.observe_host(cfg)
            finally:
                holder.release()
            self.assertIsInstance(total, int)
            for root in (base / 'arm64', base / 'mac/transfer'):
                self.assertEqual(sorted(os.listdir(budget.real_dir(root))), [], root)

    def test_a_root_reached_through_a_link_stays_a_failure(self):
        # Nothing is made behind a link: the root stays missing, and the observation fails on it.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / 'elsewhere').mkdir()
            os.symlink(base / 'elsewhere', base / 'linked', target_is_directory=True)
            layout = roots(base)
            layout['hosts']['mac']['platforms']['linux-aarch64']['controlled_root'] = str(base / 'linked/arm64')
            cfg = budget.host(layout, 'mac', platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            holder.acquire(timeout=0)
            try:
                with self.assertRaises(OSError):
                    budget.observe_host(cfg)
            finally:
                holder.release()
            self.assertEqual(os.listdir(base / 'elsewhere'), [])


class Switch(unittest.TestCase):
    """A holder taking the slot for one platform empties what the other can regenerate: only in a root its own
    slot bound, and deleting each entry only while it still holds the slot."""

    def test_a_switch_empties_only_a_root_its_own_slot_bound(self):
        # Two checkouts expand {workspace} to two locks, yet share the env roots under {home}: a root another
        # lock bound, or none, may hold that slot's build in progress.
        for label in ('this slot', 'no slot', 'another slot'):
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                cfg = budget.host(roots(base), 'mac', platform='macos')
                holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
                holder.acquire(timeout=0)
                try:
                    left = fill(base / 'arm64')
                    named = {'this slot': (Path(cfg['lock']) / 'slot-id').read_bytes(), 'another slot': b'0' * 32}
                    if label in named:  # as that slot's first linux-aarch64 holder bound it
                        (base / 'arm64/slot-id').write_bytes(named[label])
                    switched = holder.reclaim_inactive()['linux-aarch64']
                finally:
                    holder.release()
                if label == 'this slot':
                    self.assertEqual([p for p in left if p.exists()], [])
                    self.assertEqual(switched['skipped'], {})
                else:
                    self.assertEqual([p for p in left if not p.exists()], [])
                    self.assertTrue(switched['skipped'])
                    self.assertTrue(all(label in why for why in switched['skipped'].values()), switched)

    def test_a_switch_that_loses_the_slot_partway_down_a_directory_deletes_nothing_more(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), 'mac', platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            holder.acquire(timeout=0)
            target = base / 'arm64' / POLICY['controlled_env']['CARGO_TARGET_DIR']
            try:
                fill(base / 'arm64')
                (base / 'arm64/slot-id').write_bytes((Path(cfg['lock']) / 'slot-id').read_bytes())
                remove = budget.inventory_remove

                def taken(path):  # the first deletion, and then a newer generation takes the slot
                    remove(path)
                    budget.publish(Path(cfg['lock']) / f'lease.{holder.generation + 1}', b'{}', 'taker')
                with patch.object(budget, 'inventory_remove', taken):
                    holder.reclaim_inactive()
            finally:
                holder.release()
            self.assertEqual(len(list(target.rglob('unit.o'))), 2, sorted(target.rglob('*')))


if __name__ == '__main__':
    unittest.main()
