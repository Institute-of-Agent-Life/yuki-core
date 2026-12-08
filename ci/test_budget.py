"""The Mac's one K16 slot as its two platforms share it: macOS natively, and linux-aarch64 in Docker, where a
card inherits the slot from the holder that started its container."""
import ast
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'v4'))
import budget  # noqa: E402

POLICY = budget.load_policy()
CASES = Path(__file__).resolve().parents[1] / 'tests/cases'
LABEL = 'yuki-v41.slot'  # each container a holder starts carries its slot's identity under it
ARM64 = 'yuki-v41-suite-' + 'a' * 32  # an earlier linux-aarch64 holder's container
# The fixture's host has a name of its own: in the Mac's arm64 container YUKI_V4_HOST names the Mac, and the
# holder outside, through YUKI_V4_OBSERVER, answers for the Mac's roots, never for a fixture's.
HOST = 'mac-fixture'


def free(paths):
    """The open-file probe, finding nothing held."""
    return {'held': {}, 'complete': True, 'method': 'stub', 'scope': 'fixture'}


def roots(base):
    """A host shaped as the Mac, under the fixture's own name: its macOS platform and its linux-aarch64 platform in
    Docker sharing one slot, every path under base."""
    return {'format': 1, 'hosts': {HOST: {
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


class Daemon:
    """Docker as a slot holder asks it: its containers by name, each with its labels, and every call. Those named in
    stuck stay, whatever docker rm --force says. With answering, only that many calls answer, and every later one
    times out; each command named in slow times out without doing anything."""

    def __init__(self, containers, events, answers=True, stuck=(), answering=None, slow=()):
        self.containers, self.events, self.answers, self.stuck = dict(containers), events, answers, set(stuck)
        self.answering, self.slow = answering, set(slow)

    def __call__(self, *args, check=True, timeout=None):
        self.events.append(('docker', *args[:2]))
        if not self.answers:
            raise RuntimeError(f'docker {args[0]} failed: Cannot connect to the Docker daemon')
        if args[0] in self.slow or self.answering is not None and len(self.events) > self.answering:
            raise RuntimeError(f'docker {args[0]} did not answer within 120 seconds')
        if args[:2] == ('ps', '--all'):
            key, _, slot = args[args.index('--filter') + 1].removeprefix('label=').partition('=')
            return ''.join(name + '\n' for name, labels in self.containers.items() if labels.get(key) == slot)
        if args[:2] == ('rm', '--force'):
            for name in set(args[2:]) - self.stuck:
                self.containers.pop(name, None)
            return ''
        raise AssertionError(args)


def quiet():
    """Docker answering that no container of any slot is left."""
    return patch.object(budget, 'docker', Daemon({}, []), create=True)


def bound(base):
    """The Mac's slot, its identity already named by the lock and by both platforms' env roots."""
    slot = b'5' * 32
    for path in (base / 'mac/lock', base / 'yk41', base / 'arm64'):
        path.mkdir(parents=True, exist_ok=True)
        (path / 'slot-id').write_bytes(slot)
    return slot.decode()


def died(base, platform_root):
    """An earlier holder of the Mac's slot, of this machine and platform, whose process is gone and that never
    released the slot: generation 0, with what it left in its roots."""
    gone = subprocess.Popen([sys.executable, '-c', ''])
    gone.wait()
    token = 'd' * 32
    (base / 'mac/lock/lease.0').write_text(json.dumps({
        'format': 2, 'generation': 0, 'token': token, 'owner': 'core:suite', 'platform': budget.platform_name(),
        'machine': socket.gethostname(), 'pid': gone.pid, 'start': None, 'started': budget.now(), 'heartbeat': 0,
        'roots': {'controlled_root': str(platform_root), 'env_root': str(platform_root)}, 'job': None}),
        encoding='utf-8')
    left = [platform_root / 'runs' / token / 'left.txt', platform_root / POLICY['controlled_env']['TMPDIR'] / 'left.tmp']
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'left')
    return left


def files(directory):
    """Each file in directory, by name, with its bytes."""
    return {path.name: path.read_bytes() for path in sorted(Path(directory).iterdir()) if path.is_file()}


class InheritedInAContainer(unittest.TestCase):
    def test_a_card_in_a_container_reclaims_without_writing_the_lock(self):
        # The container has the lock mounted read-only. A card there that inherited the slot reclaims its
        # target over the warning line, and leaves the lock as it found it.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), HOST, platform='linux-aarch64')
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
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), HOST, platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            holder.acquire(timeout=0)
            try:
                total = budget.observe_host(cfg)
            finally:
                holder.release()
            self.assertIsInstance(total, int)
            # Empty but for the slot's identity, which the first holder binds every env root of the host to.
            for root, names in ((base / 'arm64', ['slot-id']), (base / 'mac/transfer', [])):
                self.assertEqual(sorted(os.listdir(budget.real_dir(root))), names, root)

    def test_a_root_reached_through_a_link_stays_a_failure(self):
        # Nothing is made or bound behind a link: the slot is not taken over it, and the root stays missing.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            (base / 'elsewhere').mkdir()
            os.symlink(base / 'elsewhere', base / 'linked', target_is_directory=True)
            layout = roots(base)
            layout['hosts'][HOST]['platforms']['linux-aarch64']['controlled_root'] = str(base / 'linked/arm64')
            cfg = budget.host(layout, HOST, platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            try:
                with self.assertRaises(OSError):
                    holder.acquire(timeout=0)
                    budget.observe_host(cfg)
            finally:
                holder.release()
            self.assertEqual(os.listdir(base / 'elsewhere'), [])
            self.assertFalse((base / 'yk41/slot-id').exists(), 'no root is bound')


class Switch(unittest.TestCase):
    """A holder taking the slot for one platform empties what the other can regenerate: only in a root its own
    slot bound, and deleting each entry only while it still holds the slot."""

    def test_a_switch_empties_only_a_root_its_own_slot_bound(self):
        # Two checkouts expand {workspace} to two locks, yet share the env roots under {home}: a root another
        # lock bound, or none, may hold that slot's build in progress.
        for label in ('this slot', 'no slot', 'another slot'):
            with self.subTest(label), TemporaryDirectory() as tmp, quiet():
                base = Path(tmp).resolve()
                cfg = budget.host(roots(base), HOST, platform='macos')
                holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
                holder.acquire(timeout=0)
                try:
                    left = fill(base / 'arm64')
                    named = {'this slot': (Path(cfg['lock']) / 'slot-id').read_bytes(), 'another slot': b'0' * 32}
                    if label in named:  # as that slot's first linux-aarch64 holder bound it
                        (base / 'arm64/slot-id').write_bytes(named[label])
                    else:  # unbound since this holder took the slot
                        (base / 'arm64/slot-id').unlink(missing_ok=True)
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
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), HOST, platform='macos')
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


class SwitchCaches(unittest.TestCase):
    def test_a_switch_also_empties_the_other_platform_s_package_caches_and_lists_each_folder_it_emptied(self):
        # Another platform's package caches stay out of this one's K16 headroom: uv's alone held 336 MB of the
        # Mac's macOS root while the arm64 suite went over H (ci-arm64 g-diag-2). Its next run downloads again.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), HOST, platform='linux-aarch64')
            holder = budget.Lease(cfg['lock'], 'core:suite', POLICY, cfg)
            holder.acquire(timeout=0)
            names = POLICY['controlled_env']
            folders = [names[name] for name in budget.PACKAGE_CACHES] + [budget.COMPAT_CACHE]
            caches = [base / 'yk41' / folder / 'package' / 'download.bin' for folder in folders]
            configuration = base / 'yk41' / names['CARGO_HOME'] / 'config.toml'
            try:
                for path in caches + [configuration]:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'downloaded')
                (base / 'yk41/slot-id').write_bytes((Path(cfg['lock']) / 'slot-id').read_bytes())
                switched = holder.reclaim_inactive()['macos']
            finally:
                holder.release()
            self.assertEqual([p for p in caches if p.exists()], [])
            self.assertTrue(configuration.exists(), 'a cargo home keeps its configuration')
            self.assertEqual(switched['skipped'], {})
            for folder in folders:  # written portably, as where the arm64 container runs this, under {home}
                self.assertEqual(switched['emptied'].get(budget.portable(str(base / 'yk41' / folder))), 1, switched)
            self.assertEqual(switched['removed'], sum(switched['emptied'].values()))


    def test_a_switch_record_writes_the_folders_under_the_workspace_its_host_was_expanded_with(self):
        # The arm64 driver runs from the transfer directory, where no checkout says which workspace it serves: the
        # host it was expanded with does. Every folder of a switch is in its record, which is evidence.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            cfg = budget.host(roots(base), HOST, workspace=base, platform='linux-aarch64')
            holder = budget.Lease(cfg['lock'], 'core:suite', POLICY, cfg)
            holder.acquire(timeout=0)
            try:
                (base / 'yk41').mkdir(exist_ok=True)
                (base / 'yk41/slot-id').write_bytes((Path(cfg['lock']) / 'slot-id').read_bytes())
                switched = holder.reclaim_inactive()['macos']
            finally:
                holder.release()
        self.assertTrue(switched['emptied'])
        self.assertEqual([k for k in switched['emptied'] if not k.startswith('{workspace}/')], [])


class SwitchRecord(unittest.TestCase):
    def test_a_switch_whose_emptying_in_wsl_times_out_on_hjw_records_no_token(self):
        # On hjw's Windows side, the WSL platform's roots are emptied by a run in the distribution whose command line
        # carries the lease's token, and a timeout's message repeats that line. The switch's record goes into the
        # stage's, evidence that may be published: it says why each root was skipped, without the token.
        with patch.object(budget, 'platform_name', return_value='windows'):
            cfg = budget.host(budget.load_roots(budget.HERE / 'roots.json'), 'hjw', workspace=Path('/fixture'),
                              platform='windows')
        holder = budget.Lease(cfg['lock'], 'core:suite', POLICY, cfg)

        def timeout(argv, **options):
            raise subprocess.TimeoutExpired(argv, options['timeout'])
        with patch.object(holder, 'record'), patch.object(holder, 'still_held', return_value=True), \
                patch.dict(os.environ, {'YUKI_V4_WORKSPACE': '/fixture'}), patch.object(budget.subprocess, 'run', timeout):
            switched = holder.reclaim_inactive()
        skipped = switched['linux']['skipped']
        self.assertTrue(skipped)
        self.assertTrue(all('timed out' in why for why in skipped.values()), skipped)
        self.assertNotIn(holder.token, json.dumps(switched))


def clone(base, name):
    """The Mac's roots as a clone at base/name expands them: {workspace} elsewhere, so its own lock and macOS
    controlled root, and the same env roots under {home}."""
    layout = roots(base)
    entry = layout['hosts'][HOST]
    entry['lock'] = str(base / name / 'lock')
    entry['platforms']['macos']['controlled_root'] = str(base / name / 'mac')
    return layout


class TwoClones(unittest.TestCase):
    """Two clones on one Mac expand {workspace} to two locks, yet share the env roots under {home}: the Mac has one
    slot whichever clone, and whichever platform, takes it."""

    def test_while_one_clone_holds_the_mac_another_never_holds_a_slot(self):
        # Clone A builds natively while linux-aarch64 never ran; clone B starts a linux-aarch64 run.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            a = budget.host(clone(base, 'a'), HOST, platform='macos')
            b = budget.host(clone(base, 'b'), HOST, platform='linux-aarch64')
            holder = budget.Lease(a['lock'], 'check:CORE-001', POLICY, a)
            holder.acquire(timeout=0)
            try:
                second = budget.Lease(b['lock'], 'core:suite', POLICY, b)
                with self.assertRaises(budget.ForeignSlot):
                    second.acquire(timeout=0)
                    second.release()
            finally:
                holder.release()
            self.assertFalse((base / 'b/lock').exists(), 'the refused lock is never made')
            slot = (base / 'a/lock/slot-id').read_bytes()
            self.assertEqual([(base / root / 'slot-id').read_bytes() for root in ('yk41', 'arm64')], [slot, slot],
                             'the first holder binds every env root of the host to its slot')

    def test_a_clone_that_binds_the_env_roots_after_another_read_them_leaves_that_one_no_slot(self):
        # Clones A and B first take the Mac at once. A has read every env root and found none bound; before A binds
        # them, B binds them all to its slot. A must not hold a slot beside B's: one host, one slot.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            a = budget.host(clone(base, 'a'), HOST, platform='macos')
            b = budget.host(clone(base, 'b'), HOST, platform='linux-aarch64')
            tops = sorted(str(base / root) for root in ('yk41', 'arm64'))
            read, raced = budget.slot_identity, []

            def reading(path):
                found = read(path)
                if not raced and str(Path(path).parent) == tops[-1]:  # A has read every env root once
                    raced.append(found)
                    other = budget.Lease(b['lock'], 'core:suite', POLICY, b)
                    other.acquire(timeout=0)
                    other.release()
                return found
            first = budget.Lease(a['lock'], 'check:CORE-001', POLICY, a)
            with patch.object(budget, 'slot_identity', reading), self.assertRaises(budget.ForeignSlot):
                first.acquire(timeout=0)
                first.release()
            self.assertEqual(raced, [None], 'B bound the env roots after A found them unbound')
            self.assertFalse(first.held)
            self.assertEqual(sorted((base / 'a/lock').glob('lease.*')), [], 'A never took a generation')
            slot = (base / 'b/lock/slot-id').read_bytes()
            self.assertEqual([(base / root / 'slot-id').read_bytes() for root in ('yk41', 'arm64')], [slot, slot])
            again = budget.Lease(b['lock'], 'core:suite', POLICY, b)
            again.acquire(timeout=0)
            again.release()

    def test_an_env_root_reached_through_a_link_refuses_the_lock_though_it_names_the_slot(self):
        # The env roots were bound to this slot; then one became a link to a folder that names it too. Its real path
        # is not the registered one, so the lock is refused, as for a root not yet bound.
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            cfg = budget.host(clone(base, 'a'), HOST, platform='macos')
            earlier = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            earlier.acquire(timeout=0)
            earlier.release()
            (base / 'arm64').rename(base / 'elsewhere')
            os.symlink(base / 'elsewhere', base / 'arm64', target_is_directory=True)
            linked = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            with self.assertRaises(OSError):
                linked.acquire(timeout=0)
                linked.release()
            self.assertFalse(linked.held)

    def test_an_env_root_of_another_platform_bound_to_another_slot_refuses_the_lock(self):
        with TemporaryDirectory() as tmp, quiet():
            base = Path(tmp).resolve()
            (base / 'arm64').mkdir()
            (base / 'arm64/slot-id').write_bytes(b'0' * 32)  # as clone B's first linux-aarch64 holder bound it
            cfg = budget.host(clone(base, 'a'), HOST, platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            with self.assertRaises(budget.ForeignSlot):
                holder.acquire(timeout=0)
                holder.release()
            self.assertFalse((base / 'a/lock').exists(), 'the refused lock is never made')
            self.assertFalse((base / 'yk41/slot-id').exists(), 'and binds nothing')


class Handover(unittest.TestCase):
    """A killed linux-aarch64 driver can leave its container running: docker run --rm removes it only once it
    exits. Whichever platform takes the slot next stops and removes it before anything there is deleted."""

    def test_the_next_holder_removes_an_earlier_holders_container_before_it_deletes_anything(self):
        events = []
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            slot = bound(base)
            died(base, base / 'arm64')
            left = fill(base / 'arm64')
            daemon = Daemon({ARM64: {LABEL: slot}, 'yuki-mobile-123-engine': {},  # another project's
                             'yuki-v41-core-001-' + 'b' * 32: {LABEL: '0' * 32}}, events)  # another slot's
            remove = budget.inventory_remove
            cfg = budget.host(roots(base), HOST, platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            with patch.object(budget, 'docker', daemon, create=True), \
                    patch.object(budget, 'inventory_remove', lambda path: (events.append(('delete', str(path))),
                                                                            remove(path))):
                holder.acquire(timeout=0)
                try:
                    holder.reclaim_inactive()
                finally:
                    holder.release()
        self.assertEqual(sorted(daemon.containers), ['yuki-mobile-123-engine', 'yuki-v41-core-001-' + 'b' * 32])
        removed = events.index(('docker', 'rm', '--force'))
        deletes = [at for at, event in enumerate(events) if event[0] == 'delete']
        self.assertTrue(deletes, events)
        self.assertLess(removed, deletes[0], events)
        self.assertEqual([p for p in left if p.exists()], [])

    def test_while_docker_still_lists_an_earlier_container_the_next_holder_builds_nothing_and_deletes_nothing(self):
        # docker rm --force did not remove it, and it may still write in the slot's roots. The next holder, of either
        # platform, builds nothing, deletes nothing and leaves the slot, naming it; a later holder tries again.
        events, built = [], []
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            slot = bound(base)
            left = died(base, base / 'arm64') + fill(base / 'arm64')
            daemon = Daemon({ARM64: {LABEL: slot}}, events, stuck={ARM64})
            cfg = budget.host(roots(base), HOST, platform='macos')
            with patch.object(budget, 'docker', daemon, create=True), patch.object(budget.time, 'sleep'):
                refused = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
                with self.assertRaises(budget.Busy) as caught:
                    refused.acquire(timeout=0)
                    built.append('macos')
                self.assertEqual(built, [])
                self.assertIn(ARM64, str(caught.exception))
                self.assertEqual([p for p in left if not p.exists()], [])
                self.assertFalse((base / 'mac/lock/lease.0.recovered').exists())
                self.assertFalse(refused.held)

                daemon.stuck.clear()  # it exits at last
                later = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
                later.acquire(timeout=0)
                later.release()
            self.assertEqual(later.containers, {'removed': [ARM64]})
            self.assertEqual(daemon.containers, {})

    def test_once_docker_listed_an_earlier_container_the_next_holder_builds_nothing_until_docker_says_it_is_gone(self):
        # Docker listed the container, and then docker rm --force, or the listing after it, did not answer: the
        # container may still write in the slot's roots. The next holder, of either platform, builds nothing and
        # deletes nothing until a later one sees Docker list it no more. Only a first listing that does not answer
        # lets macOS build natively, emptying no root of a platform in Docker.
        cases = {'docker rm --force does not answer': {'slow': {'rm'}},
                 'Docker answers nothing after its first listing': {'answering': 1},
                 'the listing after docker rm --force does not answer': {'answering': 2}}
        for label, given in cases.items():
            events, built = [], []
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                slot = bound(base)
                left = died(base, base / 'arm64') + fill(base / 'arm64')
                daemon = Daemon({ARM64: {LABEL: slot}}, events, **given)
                cfg = budget.host(roots(base), HOST, platform='macos')
                with patch.object(budget, 'docker', daemon, create=True), patch.object(budget.time, 'sleep'):
                    refused = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
                    with self.assertRaises(budget.Busy) as caught:
                        refused.acquire(timeout=0)
                        built.append('macos')
                        refused.release()
                    self.assertEqual(built, [])
                    self.assertIn(ARM64, str(caught.exception))
                    self.assertEqual([p for p in left if not p.exists()], [])
                    self.assertFalse((base / 'mac/lock/lease.0.recovered').exists())
                    self.assertFalse(refused.held)

                    daemon.answering, daemon.slow = None, set()  # Docker answers again
                    later = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
                    later.acquire(timeout=0)
                    later.release()
                self.assertEqual(daemon.containers, {})
                self.assertNotIn('error', later.containers)

    def test_when_docker_cannot_answer_the_linux_aarch64_root_is_not_emptied(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            bound(base)
            left = fill(base / 'arm64')
            cfg = budget.host(roots(base), HOST, platform='macos')
            holder = budget.Lease(cfg['lock'], 'check:CORE-001', POLICY, cfg)
            with patch.object(budget, 'docker', Daemon({}, [], answers=False), create=True):
                holder.acquire(timeout=0)
                try:
                    switched = holder.reclaim_inactive()['linux-aarch64']
                finally:
                    holder.release()
            self.assertEqual([p for p in left if not p.exists()], [])
            self.assertTrue(switched['skipped'])
            self.assertTrue(all('Docker' in why for why in switched['skipped'].values()), switched)

    def test_when_docker_cannot_answer_a_linux_aarch64_holder_leaves_its_predecessors_run_pending(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            bound(base)
            left = died(base, base / 'arm64')
            cfg = budget.host(roots(base), HOST, platform='linux-aarch64')
            holder = budget.Lease(cfg['lock'], 'core:suite', POLICY, cfg)
            with patch.object(budget, 'docker', Daemon({}, [], answers=False), create=True):
                holder.acquire(timeout=0)
                try:
                    recovery = holder.recovery
                finally:
                    holder.release()
            self.assertEqual([p for p in left if not p.exists()], [])
            self.assertFalse((base / 'mac/lock/lease.0.recovered').exists())
            self.assertIn('Docker', (recovery or [{}])[0].get('temporary_refused', ''), recovery)


def longest_data_folder():
    """CORE-060's LONGEST_DATA_FOLDER: the longest data folder a card gives an owner (CORE-048's profile wires)."""
    tree = ast.parse((CASES / 'CORE-060.py').read_text(encoding='utf-8'))
    return next(node.value.value for node in tree.body if isinstance(node, ast.Assign)
                and [getattr(target, 'id', None) for target in node.targets] == ['LONGEST_DATA_FOLDER'])


MAC_HOME = '/Users/mac-builder'  # as long as the Mac's own home, 18 bytes


def longest_socket(cfg):
    """CORE-060's longest owner socket on cfg's platform: a card that builds works in yc-XXXXXXXX in the platform's
    controlled TMPDIR, where an owner binds <data folder>/operator.sock."""
    return (Path(cfg['env_root']) / POLICY['controlled_env']['TMPDIR'] / 'yc-xxxxxxxx' / longest_data_folder()
            / 'operator.sock')


def sun_path(platform):
    """The bytes sun_path holds, with the NUL: 104 on macOS, 108 on Linux."""
    return 104 if platform == 'macos' else 108


class MemoryMounts(unittest.TestCase):
    """In the arm64 container the cargo target, the temporaries and the cargo home are each a tmpfs, whose bytes
    only the container sees: budget.py contain runs the card's command there, and meanwhile answers the holder, at
    each of its observations, with each mount's bytes."""

    @staticmethod
    def table(folder, kinds):
        """A mount table, as /proc/self/mounts lists it, with each path mounted as its kind."""
        table = Path(folder) / 'mounts'
        table.write_text(''.join(f'{kind} {path} {kind} rw,nosuid,nodev,relatime 0 0\n' for path, kind in kinds.items()),
                         encoding='utf-8')
        return table

    def test_a_mount_that_is_not_a_tmpfs_runs_nothing(self):
        # On the bind mount the holder already walks it: answering for it too would count it twice.
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, temporaries, observer, ran = base / 'target', base / 'tmp', base / 'observer', base / 'ran'
            for folder in (target, temporaries, observer):
                folder.mkdir()
            with patch('sys.stderr'):
                code = budget.contain(observer, [sys.executable, '-c', f'open({str(ran)!r}, "w")'],
                                      memory={'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries},
                                      mounts=self.table(tmp, {target: 'tmpfs', temporaries: 'fakeowner'}))
            self.assertNotEqual(code, 0)
            self.assertFalse(ran.exists())

    def test_the_command_runs_while_the_holder_is_told_each_mount_s_bytes(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, home, downloads = base / 'target', base / 'cargo-home', base / 'downloads'
            observer, go = base / 'observer', base / 'go'
            for folder in (target, home, observer, downloads / 'registry/cache/index', downloads / 'registry/index/index',
                           downloads / 'registry/src/index/a-1'):
                folder.mkdir(parents=True)
            (target / 'deps.bin').write_bytes(b'x' * 8192)
            (downloads / 'registry/cache/index/a-1.crate').write_bytes(b'c' * 4096)
            (downloads / 'registry/src/index/a-1/lib.rs').write_bytes(b'unpacked again from the .crate')
            (downloads / 'config.toml').write_bytes(b'')
            (downloads / '.global-cache').write_bytes(b'what the fetch container\'s cargo kept')
            child = [sys.executable, '-c', 'import os, time\n'
                     f'while not os.path.exists({str(go)!r}): time.sleep(0.02)\nraise SystemExit(3)']
            result = {}

            def run():
                result['code'] = budget.contain(observer, child, memory={'CARGO_TARGET_DIR': target, 'CARGO_HOME': home},
                                                downloads={'CARGO_HOME': downloads},
                                                mounts=self.table(tmp, {target: 'tmpfs', home: 'tmpfs'}))
            runner = threading.Thread(target=run)
            # Its folders are on the disk, which statvfs reports whole: a tmpfs reports its own blocks, here none.
            empty = type('statvfs', (), {'f_frsize': 4096, 'f_blocks': 1, 'f_bfree': 1})()
            with patch.object(budget.os, 'statvfs', lambda path: empty, create=True):
                runner.start()
                try:
                    told = budget.ask(observer, budget.MEMORY, timeout=30)
                finally:
                    go.write_text('')
                    runner.join()
            self.assertEqual(sorted(told['mounts']), ['CARGO_HOME', 'CARGO_TARGET_DIR'])
            self.assertGreaterEqual(told['mounts']['CARGO_TARGET_DIR'], 8192)
            self.assertEqual(told['bytes'], sum(told['mounts'].values()))
            self.assertEqual(result['code'], 3, 'the command\'s own exit code')
            # The cargo home reaches the download folders through links, so their bytes stay counted once, on
            # the bind mount; it copies the configuration, and unpacks the sources again from the .crate files.
            for folder in ('registry/cache', 'registry/index'):
                self.assertEqual(os.readlink(home / folder), str(downloads / folder))
            self.assertTrue((home / 'registry/cache/index/a-1.crate').is_file())
            self.assertTrue((home / 'config.toml').is_file() and not (home / 'config.toml').is_symlink())
            self.assertFalse((home / 'registry/src').exists())
            self.assertFalse((home / '.global-cache').exists())
            # On a tmpfs, the links' few bytes; here, outside one, the walk alone says so.
            self.assertLess(budget.walk([home])['logical'], 4096, 'the .crate files are not in memory')
            left = json.loads((observer / (socket.gethostname() + '.memory.json')).read_text(encoding='utf-8'))
            self.assertEqual(left['exit_code'], 3)
            self.assertEqual(sorted(left['mounts']), ['CARGO_HOME', 'CARGO_TARGET_DIR'])
            self.assertTrue(all({'answered_peak', 'sampled_peak'} <= set(m) for m in left['mounts'].values()))
            self.assertEqual(left['downloads']['CARGO_HOME'],
                             {'linked': ['registry/cache', 'registry/index'], 'copied': ['config.toml']})
            self.assertIn('cgroup', left)  # the container's memory peak, or why it could not be read
            # Once the container is gone its tmpfs is too: a question nobody can answer is told no one is left,
            # which no measurement, of nothing or of mounts at zero, is mistaken for (ci-headroom r3, B2).
            self.assertIsNone(budget.ask(observer, budget.MEMORY, timeout=30, gone=lambda: True))
            self.assertEqual(sorted(p.name for p in observer.iterdir()), [socket.gethostname() + '.memory.json'])

    def test_what_the_mounts_held_together_between_two_questions_reaches_the_holder(self):
        # The holder asks about every five seconds, and a card's temporaries rise and fall between two questions:
        # suite-165's container sampled its TMPDIR at 277 MB while no answer told more than 205 MB. Each answer holds
        # the most the mounts held together at one sample since the previous answer, when that is more than now.
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, temporaries, observer, go = base / 'target', base / 'tmp', base / 'observer', base / 'go'
            for folder in (target, temporaries, observer):
                folder.mkdir()
            used = {temporaries: 300 << 20, target: 8 << 20}  # the blocks each tmpfs uses, as statvfs says
            high = threading.Semaphore(0)

            def statvfs(path):
                if Path(path) == temporaries and used[temporaries]:
                    high.release()
                return type('statvfs', (), {'f_frsize': 4096, 'f_blocks': (1 << 40) // 4096,
                                            'f_bfree': ((1 << 40) - used[Path(path)]) // 4096})()
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            mounts = self.table(tmp, {target: 'tmpfs', temporaries: 'tmpfs'})
            with patch.object(budget.os, 'statvfs', statvfs, create=True):
                runner = threading.Thread(target=budget.contain, args=(observer, child),
                                          kwargs={'memory': {'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries},
                                                  'mounts': mounts})
                runner.start()
                try:
                    for _ in range(2):  # a whole sample has seen them high
                        self.assertTrue(high.acquire(timeout=30))
                    used[temporaries] = 0  # the card's temporaries are gone before the holder asks
                    first = budget.ask(observer, budget.MEMORY, timeout=30)
                    then = budget.ask(observer, budget.MEMORY, timeout=30)
                finally:
                    go.write_text('')
                    runner.join()
        self.assertEqual(first['mounts'], {'CARGO_TARGET_DIR': 8 << 20, 'TMPDIR': 300 << 20})
        self.assertEqual(first['bytes'], (8 << 20) + (300 << 20))
        self.assertEqual(then['mounts'], {'CARGO_TARGET_DIR': 8 << 20, 'TMPDIR': 0}, 'since the previous answer only')

    def test_what_a_sample_read_before_an_answer_is_in_that_answer_never_in_the_next(self):
        # Astra's reproduction (ci-headroom r3, B1): a sample read the target at 2,565 MiB, and before it kept what it
        # read an answer told the holder 1 MiB and opened the next interval, which the 2,565 MiB then fell into. The
        # holder judged it with that interval's walks, the disk at 500 MiB, and passed at 3,065 MiB; with the 512 MiB
        # walk of the interval it was read in, the host held 3,077 MiB, over H's 3,072. A sample reads the mounts and
        # keeps what it read under the lock an answer opens the next interval under.
        mib = 1 << 20
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, temporaries, observer, go = base / 'target', base / 'tmp', base / 'observer', base / 'go'
            for folder in (target, temporaries, observer):
                folder.mkdir()
            held, midway, answered = {target: 2565 * mib, temporaries: 0}, threading.Event(), threading.Event()

            def sampled(path):  # the used blocks, as a sample reads them, the target first
                if Path(path) == temporaries and not midway.is_set():
                    held[target] = mib  # the target falls once the first sample has read it
                    midway.set()
                    answered.wait(2)  # an answer comes now, unless the sample holds it back
                return held[Path(path)]
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            mounts = self.table(tmp, {target: 'tmpfs', temporaries: 'tmpfs'})
            with patch.object(budget, 'blocks_used', sampled), \
                    patch.object(budget, 'memory_backed', lambda path: held[Path(path)]):
                runner = threading.Thread(target=budget.contain, args=(observer, child),
                                          kwargs={'memory': {'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries},
                                                  'mounts': mounts})
                runner.start()
                try:
                    self.assertTrue(midway.wait(30))
                    first = budget.ask(observer, budget.MEMORY, timeout=30)
                finally:
                    answered.set()
                    go.write_text('')
                    runner.join()
            left = json.loads((observer / (socket.gethostname() + '.memory.json')).read_text(encoding='utf-8'))
        self.assertEqual(first['mounts'], {'CARGO_TARGET_DIR': 2565 * mib, 'TMPDIR': 0}, 'read before this answer')
        self.assertEqual(left['final']['mounts'], {'CARGO_TARGET_DIR': mib, 'TMPDIR': 0}, 'and never after it')

    def test_what_the_mounts_held_after_the_last_answer_is_in_the_record_the_container_leaves_as_it_ends(self):
        # A fetch container unpacks every crate at its end and exits before the holder asks again: suite-2's
        # sampled 384 MB in CARGO_SOURCES while no answer told more than 16 MB. The container waits for no question:
        # the record it leaves as it ends holds what an answer would have told, for the holder to judge.
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, temporaries, observer, go = base / 'target', base / 'tmp', base / 'observer', base / 'go'
            for folder in (target, temporaries, observer):
                folder.mkdir()
            used = {temporaries: 300 << 20, target: 8 << 20}
            high = threading.Semaphore(0)

            def statvfs(path):
                if Path(path) == temporaries and used[temporaries]:
                    high.release()
                return type('statvfs', (), {'f_frsize': 4096, 'f_blocks': (1 << 40) // 4096,
                                            'f_bfree': ((1 << 40) - used[Path(path)]) // 4096})()
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            mounts = self.table(tmp, {target: 'tmpfs', temporaries: 'tmpfs'})
            with patch.object(budget.os, 'statvfs', statvfs, create=True):
                runner = threading.Thread(target=budget.contain, args=(observer, child),
                                          kwargs={'memory': {'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries},
                                                  'mounts': mounts}, daemon=True)
                runner.start()
                try:
                    for _ in range(2):
                        self.assertTrue(high.acquire(timeout=30))
                    used[temporaries] = 0
                    go.write_text('')  # the command ends before the holder asks again
                    runner.join(timeout=10)
                    waited = runner.is_alive()
                finally:
                    go.write_text('')
                    runner.join(timeout=90)
            self.assertFalse(waited, 'the container ends with its command, waiting for no question')
            left = json.loads((observer / (socket.gethostname() + '.memory.json')).read_text(encoding='utf-8'))
            self.assertEqual(left['final'], {'bytes': (8 << 20) + (300 << 20),
                                             'mounts': {'CARGO_TARGET_DIR': 8 << 20, 'TMPDIR': 300 << 20}})
            self.assertEqual(left['exit_code'], 0)

    def test_a_mount_a_sample_could_not_read_leaves_the_final_incomplete_and_keeps_what_the_others_held(self):
        # Astra's reproduction (ci-headroom r2, B4): at one sample the target held 2,684,358,656 bytes, 4 KiB more than
        # H leaves beside a 512 MiB disk, while the temporaries could not be read; both were empty by the end. The
        # sample was dropped whole, and the record the container left said its mounts held nothing.
        held = (2560 << 20) + 4096
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, temporaries, observer, go = base / 'target', base / 'tmp', base / 'observer', base / 'go'
            for folder in (target, temporaries, observer):
                folder.mkdir()
            used, unreadable, sampled = {target: held, temporaries: 0}, [True], threading.Semaphore(0)

            def statvfs(path):
                if Path(path) == temporaries and unreadable[0]:
                    sampled.release()  # the target was read first, in the same sample
                    raise OSError(5, 'Input/output error', str(path))
                return type('statvfs', (), {'f_frsize': 4096, 'f_blocks': (1 << 40) // 4096,
                                            'f_bfree': ((1 << 40) - used[Path(path)]) // 4096})()
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            mounts = self.table(tmp, {target: 'tmpfs', temporaries: 'tmpfs'})
            with patch.object(budget.os, 'statvfs', statvfs, create=True):
                runner = threading.Thread(target=budget.contain, args=(observer, child),
                                          kwargs={'memory': {'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries},
                                                  'mounts': mounts}, daemon=True)
                runner.start()
                try:
                    for _ in range(2):  # a whole sample has read the target high and failed on the temporaries
                        self.assertTrue(sampled.acquire(timeout=30))
                    used[target], unreadable[0] = 0, False  # both empty, and both readable, before the command ends
                finally:
                    go.write_text('')
                    runner.join(timeout=90)
            left = json.loads((observer / (socket.gethostname() + '.memory.json')).read_text(encoding='utf-8'))
        self.assertEqual((left['final']['bytes'], left['final']['mounts'].get('CARGO_TARGET_DIR')), (held, held),
                         left['final'])
        self.assertIn('TMPDIR', left['final'].get('incomplete', ''), 'the unread mount leaves the final incomplete')

    def test_an_answer_whose_write_failed_reaches_the_holder_in_a_later_answer_or_the_final_record(self):
        # Astra's reproduction (ci-headroom r2, B5): an answer held what the target held at a sample, 2,684,358,656
        # bytes, and its write failed once; the target was empty by the end, and the final record said 0. What an
        # answer holds stays the container's to tell until that answer has been written.
        held = (2560 << 20) + 4096
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, observer, go = base / 'target', base / 'observer', base / 'go'
            for folder in (target, observer):
                folder.mkdir()
            used, sampled, refused, told = {target: held}, threading.Semaphore(0), threading.Event(), []

            def statvfs(path):
                if used[Path(path)]:
                    sampled.release()
                return type('statvfs', (), {'f_frsize': 4096, 'f_blocks': (1 << 40) // 4096,
                                            'f_bfree': ((1 << 40) - used[Path(path)]) // 4096})()
            written = budget.write_json

            def write_json(path, value):  # the first answer's write fails, as on a full disk
                if path.name.endswith(budget.MEMORY[1]) and not refused.is_set():
                    refused.set()
                    raise OSError(28, 'No space left on device', str(path))
                return written(path, value)
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            mounts = self.table(tmp, {target: 'tmpfs'})
            with patch.object(budget.os, 'statvfs', statvfs, create=True), \
                    patch.object(budget, 'write_json', write_json), patch('sys.stderr'):
                runner = threading.Thread(target=budget.contain, args=(observer, child),
                                          kwargs={'memory': {'CARGO_TARGET_DIR': target}, 'mounts': mounts},
                                          daemon=True)
                runner.start()
                asker = threading.Thread(target=lambda: told.append(budget.ask(
                    observer, budget.MEMORY, timeout=60, gone=lambda: not runner.is_alive())), daemon=True)
                try:
                    for _ in range(2):  # a sample has seen the target high
                        self.assertTrue(sampled.acquire(timeout=30))
                    asker.start()
                    self.assertTrue(refused.wait(30))
                    used[target] = 0  # empty before the next answer, and before the command ends
                finally:
                    go.write_text('')
                    runner.join(timeout=90)
                    if asker.ident:  # started
                        asker.join(timeout=90)
            left = json.loads((observer / (socket.gethostname() + '.memory.json')).read_text(encoding='utf-8'))
        self.assertEqual(len(told), 1, 'the holder had its answer, or learned the container was gone')
        self.assertEqual(max(told[0]['bytes'] if told[0] else 0, left['final']['bytes']), held, (told, left['final']))

    def test_a_container_leaves_its_final_record_on_every_way_out_it_controls(self):
        # The holder judges each container by the record it leaves, and a container that left none has its
        # measurement incomplete: refused before its command, its downloads out of reach, or its command unable to
        # start, it still says what its mounts hold.
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, home, observer = base / 'target', base / 'cargo-home', base / 'observer'
            for folder in (target, home, observer):
                folder.mkdir()
            (target / 'left.o').write_bytes(b'x' * 4096)
            left = observer / (socket.gethostname() + '.memory.json')
            empty = type('statvfs', (), {'f_frsize': 4096, 'f_blocks': 1, 'f_bfree': 1})()
            ways = {'refused': ({'memory': {'CARGO_TARGET_DIR': target}, 'mounts': {target: 'fakeowner'}},
                                [sys.executable, '-c', ''], 2),
                    'downloads out of reach': ({'memory': {'CARGO_TARGET_DIR': target, 'CARGO_HOME': home},
                                                'downloads': {'CARGO_HOME': base / 'no-downloads'},
                                                'mounts': {target: 'tmpfs', home: 'tmpfs'}},
                                               [sys.executable, '-c', ''], 2),
                    'command missing': ({'memory': {'CARGO_TARGET_DIR': target}, 'mounts': {target: 'tmpfs'}},
                                        [str(base / 'no-such-command')], FileNotFoundError)}
            for label, (given, command, outcome) in ways.items():
                with self.subTest(label), patch.object(budget.os, 'statvfs', lambda path: empty, create=True), patch('sys.stderr'):
                    left.unlink(missing_ok=True)
                    given = dict(given, mounts=self.table(tmp, given['mounts']))
                    if isinstance(outcome, int):
                        self.assertEqual(budget.contain(observer, command, **given), outcome)
                    else:
                        with self.assertRaises(outcome):
                            budget.contain(observer, command, **given)
                    final = json.loads(left.read_text(encoding='utf-8'))['final']
                    self.assertEqual(final['bytes'], sum(final['mounts'].values()), final)
                    if label != 'refused':  # a refused container ran nothing, so its mounts hold nothing it wrote
                        self.assertGreaterEqual(final['mounts']['CARGO_TARGET_DIR'], 4096, final)

    def test_an_answer_written_as_the_last_container_goes_is_still_read(self):
        # The holder asks whether anyone is left to answer each second without an answer: an answer that arrived
        # while it asked is what the container told, not the nothing a container that is gone holds.
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def gone():
                for asked in directory.glob('*' + budget.MEMORY[0]):
                    budget.write_json(asked.with_suffix(budget.MEMORY[1]), {'bytes': 37, 'mounts': {'T': 37}})
                return True
            told = budget.ask(directory, budget.MEMORY, timeout=30, gone=gone)
            self.assertEqual(told, {'bytes': 37, 'mounts': {'T': 37}})
            self.assertEqual(sorted(p.name for p in directory.iterdir()), [], 'the question and answer are gone')

    def test_a_container_without_memory_mounts_answers_that_it_holds_none(self):
        with TemporaryDirectory() as tmp:
            observer, go = Path(tmp), Path(tmp) / 'go'
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            runner = threading.Thread(target=budget.contain, args=(observer, child))
            runner.start()
            try:
                told = budget.ask(observer, budget.MEMORY, timeout=30)
            finally:
                go.write_text('')
                runner.join()
            self.assertEqual(told, {'bytes': 0, 'mounts': {}})

    def test_a_container_whose_mounts_hold_nothing_answers_each_mount_at_zero(self):
        # Astra (ci-headroom r3, B2): with no sample since the last answer the container kept {"bytes": 0, "mounts": {}},
        # and of equal values larger() kept the first, so an answer that measured its target at zero told that instead.
        # The holder read it as the answer of a container that is gone, and kept the interval open.
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            target, observer, go = base / 'target', base / 'observer', base / 'go'
            for folder in (target, observer):
                folder.mkdir()
            child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
            with patch.object(budget, 'blocks_used', lambda path: 0), patch.object(budget, 'memory_backed', lambda path: 0):
                runner = threading.Thread(target=budget.contain, args=(observer, child),
                                          kwargs={'memory': {'CARGO_TARGET_DIR': target},
                                                  'mounts': self.table(tmp, {target: 'tmpfs'})})
                runner.start()
                try:
                    told = budget.ask(observer, budget.MEMORY, timeout=30)
                finally:
                    go.write_text('')
                    runner.join()
            left = json.loads((observer / (socket.gethostname() + '.memory.json')).read_text(encoding='utf-8'))
        self.assertEqual(told, {'bytes': 0, 'mounts': {'CARGO_TARGET_DIR': 0}})
        self.assertEqual(left['final'], {'bytes': 0, 'mounts': {'CARGO_TARGET_DIR': 0}})

    def test_a_record_whose_mounts_do_not_add_up_to_its_tmpfs_bytes_is_not_evidence(self):
        observation = {'at': 'pre_stage', 'bytes': 300, 'tmpfs_bytes': 200, 'tmpfs': {'TMPDIR': 150, 'CARGO_HOME': 0},
                       'start': 0, 'end': 1}
        record = {'observations': [observation], 'pre_stage': 300, 'post_stage': 300, 'post_cleanup': 300,
                  'peak_observed': 300, 'over_h': False, 'status': 'pass', 'problems': [], 'work': {'start': 0, 'end': 1}}
        self.assertIn('tmpfs', ' '.join(budget.validate(record, POLICY)))


class HostCrates(unittest.TestCase):
    def test_an_offline_fetch_unpacks_the_host_s_crates_alone_and_an_online_one_downloads_every_platform_s(self):
        # cargo fetch unpacks every crate it fetches, and with no target every platform's: in the arm64 container the
        # cargo home's tmpfs held all 312 crates of yuki-core's lock unpacked, 383 MB, 199 MB of them Windows and
        # wasm crates nothing there builds (suite-165). An offline fetch, which finds the downloads, asks for the
        # host's alone; an online one still downloads every platform's, so an offline step that reads every package,
        # as cargo metadata does, finds its download.
        offline = ['cargo', 'fetch', '--locked', '--offline', '--target', 'host-tuple']
        for code, expected in [(0, [offline]), (101, [offline, ['cargo', 'fetch', '--locked']])]:
            issued = []

            def execute(command, check=False, **options):
                issued.append(list(command))
                return subprocess.CompletedProcess(command, code if '--offline' in command else 0, b'', b'')
            with self.subTest(offline_code=code), patch.object(budget, 'execute', execute):
                budget.fetch_crates(Path('.'), {'CARGO_NET_OFFLINE': 'true'})
                self.assertEqual(issued, expected)


class Precheck(unittest.TestCase):
    def test_a_stage_whose_planned_output_takes_the_host_over_h_is_refused_and_recorded(self):
        # budget.py precheck, DESK-005's packaging entry point; CORE-060 checks it end to end.
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'refused.json'
            with self.assertRaises(budget.Refused):
                budget.precheck({'name': HOST}, POLICY['hard_limit_bytes'], POLICY, out=out, measure=lambda: 1)
            record = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual((record['status'], record['pre_stage'], record['planned_bytes']),
                         ('fail', 1, POLICY['hard_limit_bytes']))


class Sockets(unittest.TestCase):
    def test_the_longest_owner_socket_a_card_makes_fits_sun_path_on_each_platform_of_the_mac(self):
        # The Mac's roots as roots.json registers them, under a home as long as the Mac's, whichever host runs the
        # test: hjw, under a long Linux home, too.
        registered = budget.load_roots(budget.HERE / 'roots.json')
        with patch.object(Path, 'home', return_value=Path(MAC_HOME)):
            for platform in ('macos', 'linux-aarch64'):
                path = longest_socket(budget.host(registered, 'mac', workspace=Path('/workspace'), platform=platform))
                with self.subTest(platform):
                    self.assertLess(len(os.fsencode(str(path))), sun_path(platform), path)

    def test_the_longest_owner_socket_a_card_makes_fits_sun_path_on_each_platform_of_the_host_running_it(self):
        # The roots of the host the test runs on, under its own home: the Mac's, also in its container, which has the
        # Mac's home; or hjw's, which name none. A card on Windows binds no such socket.
        registered = budget.load_roots(budget.HERE / 'roots.json')
        name = budget.current_host()
        for platform in registered['hosts'][name]['platforms']:
            if platform == 'windows':
                continue
            path = longest_socket(budget.host(registered, name, workspace=Path('/workspace'), platform=platform))
            with self.subTest(platform):
                self.assertLess(len(os.fsencode(str(path))), sun_path(platform), path)


if __name__ == '__main__':
    unittest.main()
