"""The Linux arm64 runner: ci/windows.py --linux-arm64 runs a card or the suite in Docker on the Mac, in
the Mac's one K16 slot, with the source read-only and every byte it writes under the platform's env root."""
import ast
import contextlib
import io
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
SLOT = 's' * 32
NAME = re.compile(r'yuki-v41-[a-z0-9-]+-[0-9a-f]{32}')
SUCCESSOR = 'yuki-v41-suite-' + '5' * 32  # a container the slot's next holder started


def roots(base):
    """A Mac host whose linux-aarch64 platform runs in Docker, every path under base."""
    return {'format': 1, 'hosts': {'mac': {
        'platforms': {'macos': {'controlled_root': str(base / 'mac'), 'env_root': str(base / 'yk41')},
                      'linux-aarch64': {'controlled_root': str(base / 'arm64'), 'transfer': str(base / 'transfer'),
                                        'docker': {'platform': 'linux/arm64', 'memory': '6g',
                                                   'raw': str(base / 'Docker.raw'), 'tmpfs': MEMORY}}},
        'repos': {}, 'protected': [], 'toolchains': [], 'archive': str(base / 'archive'),
        'lock': str(base / 'lock'), 'scan': []}}}


# What a card's container keeps in memory, by controlled variable, and each tmpfs's size cap.
MEMORY = {'CARGO_TARGET_DIR': '3g', 'TMPDIR': '1280m', 'CARGO_HOME': '768m'}
GROWTH = 64 << 20  # the most an arm64 suite is planned to add to the host


def size(text):
    return int(text[:-1]) << {'m': 20, 'g': 30}[text[-1]]


def checkout(cards, extra=None):
    """A checkout's files, {path: bytes}, as a run of its cards needs them."""
    return {'ci/checks.json': json.dumps({'cards': cards}).encode(), **(extra or {})}


def snapshot(files):
    """The SHA-256 a launch on this Mac announces for a snapshot of files, {path: sha256}: of that map, by path."""
    return digest(json.dumps(files, sort_keys=True).encode())


def git(repo, *args):
    """git in repo, as a fixture's own author; its output."""
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                           '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True, text=True).stdout


RECIPE = 'ci/v4/docker/linux-arm64.Dockerfile'
TAG = windows.image_tag((windows.ROOT / RECIPE).read_bytes())
IMAGE = {'Id': 'sha256:' + '1' * 64, 'Os': 'linux', 'Architecture': 'arm64', 'Config': {'User': 'ci', 'Volumes': None}}
ACCEPTED = {'image': TAG, 'id': IMAGE['Id'], 'recipe_sha256': digest((windows.ROOT / RECIPE).read_bytes())}


# yuki-core's checkout as a launch here finds it: the runner's own files as they are
IDENTITY = {'files': {name: digest((windows.ROOT / name).read_bytes()) for name in windows.RUNNER_FILES},
            'dirty': False, 'commit': 'c' * 40, 'branch': 'b', 'tree_sha256': 't' * 64}


def launch(base, argv, image=IMAGE, accepted=ACCEPTED, driver=None, identities=None, identity=None):
    """windows.main() with argv on a Mac whose roots are all under base, as `ci/windows.py --linux-arm64`
    starts a run there: Docker describing the recipe's tag as image (None: no such image), image.py's
    acceptance record holding accepted (None: none), and the driver, should it start, played by
    driver(settings, transfer), which returns what it prints. The checkout's source identity is each of
    identities in turn, the last one from then on, or identity(repo). Returns the exit code, what main() printed
    and wrote to stderr, and the settings of each driver started."""
    layout = {'format': 1, 'hosts': {'mac': {
        'platforms': {'macos': {'controlled_root': str(base / 'mac'), 'env_root': str(base / 'yk41')},
                      'linux-aarch64': {'controlled_root': str(base / 'arm64'), 'transfer': str(base / 'mac/transfer'),
                                        'docker': {'recipe': RECIPE, 'platform': 'linux/arm64', 'memory': '5g',
                                                   'raw': str(base / 'Docker.raw'),
                                                   'accepted': str(base / 'mac/linux-arm64-image.json')}}},
        'repos': {}, 'protected': [], 'toolchains': [], 'archive': str(base / 'archive'),
        'lock': str(base / 'mac/lock'), 'scan': []}}}
    (base / 'mac').mkdir(exist_ok=True)
    (base / 'roots.json').write_text(json.dumps(layout), encoding='utf-8')
    if accepted is not None:
        (base / 'mac/linux-arm64-image.json').write_text(json.dumps(accepted), encoding='utf-8')
    started, real = [], subprocess.run

    def docker(*args, check=True, timeout=None):
        if args[:2] == ('image', 'inspect'):
            if image is None:
                raise RuntimeError(f'docker image failed: Error: No such image: {args[-1]}')
            return json.dumps([image])
        if args[:2] == ('image', 'ls'):
            return image['Id'] + '\n' if image else ''
        return ''

    def run(command, *rest, **options):
        if command[:1] != [sys.executable] or not str(command[-1]).endswith('-driver.py'):
            return real(command, *rest, **options)
        text = Path(command[-1]).read_text(encoding='utf-8').splitlines()[0]
        settings = json.loads(ast.literal_eval(text.removeprefix('SETTINGS = ')))
        started.append(settings)
        said = driver(settings, Path(command[-1]).parent) if driver else ''
        return subprocess.CompletedProcess(command, 1, said, '')

    printed, errors = io.StringIO(), io.StringIO()
    identities = list(identities or [IDENTITY])
    identity = identity or (lambda repo: identities.pop(0) if len(identities) > 1 else identities[0])

    with patch.dict(os.environ, {'YUKI_V4_ROOTS_PATH': str(base / 'roots.json'), 'YUKI_V4_WORKSPACE': str(base)}), \
            patch.object(sys, 'argv', ['windows.py', *argv]), patch.object(windows, 'docker', docker), \
            patch.object(windows, 'source_identity', identity), \
            patch.object(windows.subprocess, 'run', run), \
            contextlib.redirect_stdout(printed), contextlib.redirect_stderr(errors):
        try:
            code = windows.main()
        except SystemExit as exit:
            code = exit.code
    return code, printed.getvalue(), errors.getvalue(), started


def summarised(command, **options):
    """A docker run line answered as it ran: the suite's container leaves its summary in the run's output."""
    if 'ci/suite.py' in command:
        out = Path(value(command, '--out'))
        out.mkdir(parents=True, exist_ok=True)
        (out / 'suite.json').write_text('{"verified": true}', encoding='utf-8')
    return subprocess.CompletedProcess(command, 0, b'', b'')


def staged(base):
    """The files the launcher left in the Mac's transfer directory."""
    transfer = base / 'mac/transfer'
    return sorted(p.name for p in transfer.iterdir()) if transfer.is_dir() else []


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


NOTHING_HELD = json.dumps({'exit_code': 0, 'final': {'bytes': 0, 'mounts': {}}})  # a container's record as it ends


def drive(base, cards=None, containers=None, execute=None, stays=False, measure=lambda: 0, lost=False, policy=POLICY,
          mode='card', growth=GROWTH, final=NOTHING_HELD, card='CORE-001', files=None, settings_added=None,
          meanwhile=None):
    """windows.drive() for CORE-001 on the Mac's linux-aarch64 platform under base, with a stand-in slot whose
    acquire() records containers, what Lease.acquire() found of earlier holders' containers, Docker listing none
    of the slot's containers, or, with stays, listing each container the run started whatever docker rm --force
    says, and each command (a docker run line) answered by execute. With lost, a newer generation takes the slot
    once the first command ran, and starts SUCCESSOR, which Docker lists under the slot's label, as it lists the
    run's own container until docker rm --force names it. Returns the events in order (each docker call with its
    arguments), each command with the names the lease had vouched for when it started, and drive()'s exit code or
    what it raised. measure observes the host's disk, under policy. mode 'suite' runs the suite instead, with
    growth as the suite's planned growth (None: none planned). Each container that execute leaves no record of its
    own leaves final as its record (None: none). The run's source is the git checkout under base/checkout, one
    commit holding files besides ci/checks.json, as the launch fixed its identity in the run's settings, to which
    settings_added adds; meanwhile(checkout), when given, then changes the checkout. card names the card."""
    events, started, leases, listed = [], [], [], []
    env_root = base / 'arm64'
    (base / 'transfer').mkdir(exist_ok=True)
    (base / 'Docker.raw').write_bytes(b'')

    class Lease:
        def __init__(self, directory, owner, policy, host=None):
            self.directory, self.host, self.token, self.slot = Path(directory), host, TOKEN, SLOT
            self.recovery, self.lost, self.vouched, self.containers = None, None, [], None

        def acquire(self, timeout=0):
            events.append(('acquire', sorted(p.name for p in env_root.rglob('*')) if env_root.exists() else []))
            self.containers = {'removed': []} if containers is None else containers

        def vouch(self, name):
            self.vouched.append(name)

        def still_held(self):
            return self.lost is None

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

    def make(*args, **kwargs):
        leases.append(Lease(*args, **kwargs))
        return leases[-1]

    def docker(*args, **kwargs):
        events.append(('docker', *args))
        if args[:2] == ('ps', '--all'):
            return ''.join(name + '\n' for name in listed)
        if args[:2] == ('rm', '--force') and not stays:
            listed[:] = [name for name in listed if name not in args[2:]]
        return ''

    def run(command, **options):  # as budget.execute() answers
        events.append(('execute', list(command)))
        started.append((list(command), list(leases[0].vouched)))
        threading.Event().wait(0.2)  # the stage's in-flight observation overlaps the work
        if stays or lost:
            listed.append(value(command, '--name'))
        if lost and not leases[0].lost:
            leases[0].lost = 'generation 1 took the slot'
            listed.append(SUCCESSOR)
        done = execute(command, **options) if execute else subprocess.CompletedProcess(command, 0, b'', b'')
        left = Path(value(command, 'contain')) / (value(command, '--name') + '.memory.json')
        if final is not None and not left.exists():
            left.write_text(final, encoding='utf-8')
        return done

    repo = base / 'checkout'
    for name, data in checkout(cards or {'CORE-001': {}}, files).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    for line in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-q', '-m', 'the run\'s source']):
        git(repo, *line)
    source = windows.source_identity(repo)
    if meanwhile:  # once the launch fixed its identity
        meanwhile(repo)
    settings = {'run_id': 'r', 'zip_sha256': snapshot(source['files']), 'host': 'mac', 'platform': 'linux-aarch64',
                'snapshot': str(base / 'transfer/r.zip'), 'source': source, 'repo': str(repo),
                'mode': mode, 'card': 'suite' if mode == 'suite' else card,
                'fault': None, 'host_candidate': False, 'release_candidate': False, 'dirty': False,
                'runner': '', 'roots_path': str(base / 'transfer/r-roots.json'),
                'policy_path': str(base / 'transfer/r-policy.json'), 'roots_sha256': 'r' * 64,
                'policy_sha256': 'p' * 64, 'image': 'yuki-v41/linux-arm64:0123456789ab',
                'workspace': str(base), **(settings_added or {})}
    with patch.object(windows.budget, 'Lease', make), patch.object(windows.budget, 'execute', run), \
            patch.object(windows, 'docker', docker), patch.object(windows.budget, 'docker', docker), \
            patch.object(windows.budget.time, 'sleep'), patch('builtins.print'):
        try:
            layout = roots(base)
            if growth is not None:
                layout['hosts']['mac']['platforms']['linux-aarch64']['docker']['suite_growth'] = {
                    'bytes': growth, 'from': 'a test'}
            outcome = windows.drive(settings, layout, policy, measure=measure)
        except Exception as error:
            outcome = error
    return events, started, outcome


class Arm64Runner(unittest.TestCase):
    def test_a_run_takes_the_mac_slot_first_and_runs_sealed_in_a_container(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            env_root = base / 'arm64'
            events, started, _ = drive(base)

        self.assertEqual(events[0], ('acquire', []), 'the slot is taken before any docker call or file')
        self.assertEqual(len(started), 1, events)
        argv, vouched = started[0]
        self.assertEqual(argv[:2], ['docker', 'run'])
        self.assertIn('--rm', argv)
        self.assertIn('--read-only', argv)  # nothing lands in the container's own layer
        self.assertFalse({'-v', '--volume', '--volumes-from'} & set(argv))
        image = argv.index('yuki-v41/linux-arm64:0123456789ab')
        card = argv.index('ci/check.py')
        self.assertGreater(card, image)
        self.assertEqual(argv[card - 1:card + 2], ['python3', 'ci/check.py', 'CORE-001'])
        name = value(argv, '--name')
        self.assertRegex(name, NAME)
        self.assertEqual(value(argv, '--hostname'), name)
        self.assertIn(name, vouched, 'the lease vouches for the container before it starts')
        self.assertEqual(value(argv, '--label'), 'yuki-v41.slot=' + SLOT, 'the next holder finds it by its slot')
        found = mounts(argv)
        self.assertTrue(found)
        for mount in found:  # each path the same on both sides, but the downloads a cargo home is copied from
            if mount.get('target') == budget.CARGO_SEED:
                self.assertIn('readonly', mount)
                continue
            self.assertEqual((mount.get('type'), mount.get('source')), ('bind', mount.get('target')), mount)
        source = str(env_root / 'runs' / TOKEN / 'src')
        self.assertIn(source, [m['source'] for m in found if 'readonly' in m])
        writable = [m['source'] for m in found if 'readonly' not in m]
        self.assertTrue(writable)
        for path in writable:
            self.assertTrue(Path(path) == env_root or env_root in Path(path).parents, path)
        self.assertEqual(events[-1], ('release',))

    def test_a_card_s_container_keeps_its_target_temporaries_and_cargo_home_in_exec_tmpfs(self):
        # Docker Desktop's bind mount (fakeowner, over virtiofs) keeps whole seconds of an mtime set in the
        # container, lets a second process take a lock the first holds, and refuses chmod on a bound socket
        # (ci-arm64/f/bindmount-probe-all-paths.json): cargo's stamps and locks, an owner's socket and the cases'
        # own locks need a filesystem that keeps them. Each tmpfs is exec, since tests and build scripts run from
        # them. CARGO_HOME reaches the downloads the fetch containers left on the bind mount through links, read-only:
        # cargo writes nothing there offline (ci-arm64/f/cargo-readonly-downloads-evidence.txt).
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, cards={'CORE-001': {'rust': True}})
        self.assertEqual(outcome, 0)
        controlled = {name: str(base / 'arm64' / POLICY['controlled_env'][name]) for name in MEMORY}
        fetch, card = started[0][0], started[-1][0]
        tmpfs, docker = {}, card[:card.index('contain')]
        for at, option in enumerate(docker):
            if option == '--tmpfs':
                path, _, options = docker[at + 1].partition(':')
                tmpfs[path] = options.split(',')
        self.assertEqual(sorted(tmpfs), sorted(controlled.values()))
        for name, path in controlled.items():
            self.assertLessEqual({'rw', 'exec', 'nosuid', 'size=' + MEMORY[name]}, set(tmpfs[path]), name)
            self.assertNotIn('noexec', tmpfs[path])
        self.assertNotIn(controlled['CARGO_TARGET_DIR'], [m['target'] for m in mounts(card)])
        seed = [m for m in mounts(card) if m['target'] == budget.CARGO_SEED]
        self.assertEqual([(m['source'], 'readonly' in m) for m in seed], [(controlled['CARGO_HOME'], True)],
                         'the bind-mounted downloads reach the container read-only, beside its CARGO_HOME')
        command = card[card.index('contain'):card.index('--')]
        self.assertEqual(sorted(command[i + 1] for i, a in enumerate(command) if a == '--tmpfs'),
                         sorted(f'{name}={path}' for name, path in controlled.items()))
        self.assertEqual([command[i + 1] for i, a in enumerate(command) if a == '--downloads'],
                         [f'CARGO_HOME={budget.CARGO_SEED}'])
        # A fetch container writes the downloads to the bind mount, one cargo at a time. What cargo fetch unpacks
        # from them goes to a tmpfs, so the bind mount never holds a second copy of the sources each card's
        # cargo home unpacks again; contain counts it while the fetch runs.
        sources = controlled['CARGO_HOME'] + '/registry/src'
        fetched = [fetch[i + 1].partition(':') for i, a in enumerate(fetch[:fetch.index('contain')]) if a == '--tmpfs']
        self.assertEqual([path for path, _, _ in fetched], [sources])
        self.assertIn('size=' + MEMORY['CARGO_HOME'], fetched[0][2].split(','))
        fetching = fetch[fetch.index('contain'):fetch.index('--')]
        self.assertEqual([fetching[i + 1] for i, a in enumerate(fetching) if a == '--tmpfs'], ['CARGO_SOURCES=' + sources])
        self.assertNotIn('--downloads', fetching)
        self.assertEqual(value(fetch, '--memory'), '6g')

    def test_once_docker_says_a_failed_run_s_container_is_gone_the_stage_measures_it_as_holding_nothing(self):
        # A docker run that raised may leave its container running, its tmpfs held, so the stage keeps asking it;
        # once the cleanup has seen Docker remove it, and the run directory with its questions is gone, nothing is.
        def execute(command, **options):
            raise OSError('the docker client went away')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, _, outcome = drive(base, execute=execute, measure=lambda: 1000)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(outcome, 1)
        self.assertEqual([p for p in record['problems'] if p.startswith('missing')], [])
        self.assertEqual(record['post_cleanup'], 1000)

    def test_the_mac_keeps_its_arm64_cards_in_memory_under_6g_with_measured_caps(self):
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        self.assertEqual(docker['memory'], '6g', 'the ceiling: the Docker VM has 7.65 GiB')
        self.assertEqual(sorted(docker['tmpfs']), ['CARGO_HOME', 'CARGO_TARGET_DIR', 'TMPDIR'])
        self.assertEqual(docker['tmpfs']['CARGO_TARGET_DIR'], '3g')
        for name in ('TMPDIR', 'CARGO_HOME'):  # each the most measured, times 1.25, rounded up to 256 MiB
            self.assertLessEqual(size(docker['tmpfs'][name]), 2 << 30, name)
            self.assertEqual(size(docker['tmpfs'][name]) % (256 << 20), 0, name)

    def test_the_mac_plans_its_arm64_suite_s_growth_a_quarter_over_the_larger_of_two_measured_growths(self):
        # The rule EXT-073's card growth was planned by: the larger growth of two suites, each its peak less its
        # opening after the switch, a quarter over, rounded up to 64 MiB, from the runs the plan names.
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        growth = docker['suite_growth']
        self.assertRegex(growth['from'], r'\b[0-9a-f]{7}\b', 'it names the commit whose runs it came from')
        measured = [tuple(map(int, found)) for found in re.findall(r'(\d+) - (\d+) = (\d+)', growth['from'])]
        self.assertEqual(len(measured), 2, growth['from'])
        self.assertTrue(all(peak - opening == grew for peak, opening, grew in measured), measured)
        quarter_over = -(-max(grew for _, _, grew in measured) * 5 // 4)
        self.assertEqual(growth['bytes'], -(-quarter_over // (64 << 20)) * (64 << 20))
        self.assertLess(growth['bytes'], POLICY['hard_limit_bytes'])

    def test_the_arm64_suite_builds_one_card_at_a_time(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, mode='suite', execute=summarised)
        self.assertEqual(outcome, 0)
        line = started[-1][0]
        command = line[line.index('--', line.index('contain')) + 1:]
        self.assertEqual(command[1:3], ['ci/suite.py', '--out'])
        self.assertIn('--one-builder', command)

    def test_the_arm64_suite_is_refused_before_its_first_container_when_opening_and_planned_growth_cross_h(self):
        # Every card of the suite shares the Mac's one H: once the switch has run, the host now plus the growth a
        # suite was measured to add must fit, or nothing starts. A suite with no planned growth never starts.
        h = POLICY['hard_limit_bytes']
        growth = 2240 << 20
        for opening, planned, status in [(h - growth, growth, 'pass'), (h - growth + 1, growth, 'fail'),
                                         (0, None, 'fail')]:
            with self.subTest(opening=opening, planned=planned), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, mode='suite', growth=planned, measure=lambda: opening,
                                            execute=summarised)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
            if status == 'pass':
                self.assertEqual(outcome, 0)
                self.assertTrue(started)
            else:
                self.assertEqual(started, [], 'no container started')
                self.assertEqual(record['status'], 'fail')
                self.assertNotEqual(outcome, 0)
            if planned is None:
                self.assertTrue(any('planned growth' in p for p in record['problems']), record['problems'])
                continue
            checked = record['precheck']
            self.assertEqual((checked['status'], checked['planned_bytes'], checked['pre_stage']),
                             (status, growth, opening))
            if status == 'fail':
                self.assertTrue(any('over H with the planned output' in p for p in record['problems']),
                                record['problems'])

    def test_a_sealed_card_run_is_refused_before_its_first_container_when_opening_and_planned_growth_cross_h(self):
        # A card in Docker starts cold as the suite does, its target, cargo home and temporaries in tmpfs: the
        # suite's planned growth bounds it, and the same check keeps it from starting.
        h = POLICY['hard_limit_bytes']
        growth = 2240 << 20
        for opening, status in [(h - growth, 'pass'), (h - growth + 1, 'fail')]:
            with self.subTest(opening=opening), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, growth=growth, measure=lambda: opening)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
            checked = record.get('precheck', {})
            self.assertEqual((checked.get('status'), checked.get('planned_bytes'), checked.get('pre_stage')),
                             (status, growth, opening))
            if status == 'pass':
                self.assertEqual(outcome, 0)
                self.assertTrue(started)
            else:
                self.assertEqual(started, [], 'no container started')
                self.assertNotEqual(outcome, 0)
                self.assertTrue(any('over H with the planned output' in p for p in record['problems']),
                                record['problems'])

    def test_the_stage_counts_each_tmpfs_and_fails_once_together_they_take_the_host_over_h(self):
        # The tmpfs bytes sit in the container's memory, which no walk on the Mac reaches: the container answers
        # for each mount at each of the holder's observations, and the stage judges their sum with the disk.
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        half = POLICY['hard_limit_bytes'] // 2
        for target, temporaries, status in [(5 << 20, 3 << 20, 'pass'), (half, half, 'fail')]:
            def execute(command, held={'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries}, **options):
                if '--tmpfs' in command:  # the card's container
                    observer = Path(next(a.split('=', 1)[1] for a in command if a.startswith('YUKI_V4_OBSERVER=')))
                    asked, stop = threading.Event(), threading.Event()

                    def measure():
                        asked.set()
                        return {'bytes': sum(held.values()), 'mounts': dict(held, CARGO_HOME=0)}
                    server = threading.Thread(target=budget.answer_observations,
                                              args=(observer, measure, stop, budget.MEMORY), daemon=True)
                    server.start()
                    asked.wait(10)
                    threading.Event().wait(0.2)  # the holder samples again while the mounts still hold them
                    stop.set()
                    server.join()
                return subprocess.CompletedProcess(command, 0, b'', b'')

            with self.subTest(status=status), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, _, outcome = drive(base, execute=execute, measure=lambda: 1000, policy=quick)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
            held = {'CARGO_TARGET_DIR': target, 'TMPDIR': temporaries, 'CARGO_HOME': 0}
            counted = [o for o in record['observations'] if o['tmpfs_bytes']]
            self.assertTrue(counted, record['observations'])
            self.assertTrue(all(o['tmpfs'] == held and o['tmpfs_bytes'] == target + temporaries
                                and o['bytes'] == 1000 + target + temporaries for o in counted), counted)
            self.assertTrue(all(set(o['tmpfs']) == set(held) and not any(o['tmpfs'].values())
                                for o in record['observations'] if o not in counted))
            self.assertEqual((record['status'], record['over_h'], outcome),
                             (status, status == 'fail', int(status == 'fail')))
            self.assertEqual(record['validation'], [])

    def test_what_the_holder_tells_a_card_of_the_host_is_one_of_the_run_s_observations(self):
        # A card in the container measures the host through its holder, whose answer counts the container's tmpfs:
        # EXT-073's own stages were told 2.19 GB while the run's record, sampled every five seconds, held 1.89 GB.
        # Here the tmpfs takes the host over H only while the card asks; the stage samples at the start and then
        # every five seconds, after the container has gone. H judges what the card was told as it judges a sample.
        h = POLICY['hard_limit_bytes']
        told = {}

        def execute(command, **options):
            if '--tmpfs' in command:  # the card's container
                observer = Path(next(a.split('=', 1)[1] for a in command if a.startswith('YUKI_V4_OBSERVER=')))
                asking, stop = threading.Event(), threading.Event()

                def measure():
                    held = h if asking.is_set() else 0
                    return {'bytes': held, 'mounts': {'CARGO_TARGET_DIR': held, 'TMPDIR': 0, 'CARGO_HOME': 0}}
                server = threading.Thread(target=budget.answer_observations,
                                          args=(observer, measure, stop, budget.MEMORY), daemon=True)
                server.start()
                asking.set()
                try:
                    told.update(budget.ask(observer, budget.HOST, timeout=30))
                finally:
                    asking.clear()
                    stop.set()
                    server.join()
            return subprocess.CompletedProcess(command, 0, b'', b'')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, _, outcome = drive(base, execute=execute, measure=lambda: 1000)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(told['bytes'], 1000 + h)
        answered = [o for o in record['observations'] if o.get('answered')]
        self.assertEqual([(o['at'], o['bytes'], o['tmpfs_bytes']) for o in answered], [('during', 1000 + h, h)])
        self.assertEqual((record['peak_observed'], record['over_h'], record['status'], outcome),
                         (1000 + h, True, 'fail', 1))
        self.assertEqual(record['validation'], [])

    def test_a_container_that_took_the_host_over_h_after_its_last_answer_fails_the_stage(self):
        # Astra's reproduction (ci-headroom r1, B1): the disk held 512 MiB and the container's tmpfs, as it sampled
        # it, 4 KiB more than H leaves, while no question came; the stage passed with a peak of 512 MiB. The record
        # the container leaves as it ends reaches the H judgment.
        h, disk = POLICY['hard_limit_bytes'], 512 << 20
        held = h - disk + 4096
        slow = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=3600))  # no question comes
        # The tmpfs as its statvfs reports it, whatever the host's own os offers (native Windows' has no statvfs).
        statvfs = type('statvfs', (), {'f_frsize': 4096, 'f_blocks': (1 << 40) // 4096,
                                       'f_bfree': ((1 << 40) - held) // 4096})()

        def execute(command, **options):  # the container, as budget.py contain runs in it
            with TemporaryDirectory() as tmp:
                target = Path(tmp).resolve() / 'target'
                target.mkdir()
                (target.parent / 'mounts').write_text(f'tmpfs {target} tmpfs rw 0 0\n', encoding='utf-8')
                with patch.object(budget.os, 'statvfs', lambda path: statvfs, create=True), \
                        patch.object(budget.socket, 'gethostname', return_value=value(command, '--name')):
                    code = budget.contain(Path(value(command, 'contain')),
                                          [sys.executable, '-c', 'import time; time.sleep(0.3)'],
                                          memory={'CARGO_TARGET_DIR': target}, mounts=target.parent / 'mounts')
            return subprocess.CompletedProcess(command, code, b'', b'')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, execute=execute, measure=lambda: disk, policy=slow, final=None)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(len(started), 1)
        self.assertEqual((record['status'], record['over_h'], record['peak_observed'], outcome),
                         ('fail', True, h + 4096, 1))
        self.assertEqual(record['validation'], [])

    def test_a_container_that_leaves_no_final_record_leaves_the_measurement_incomplete(self):
        # What a container held after its last answer only its record tells: without one, or with one that cannot be
        # read, K16 does not pass. Astra's reproduction (ci-headroom r3, B4): a record whose final carries an error
        # beside mounts at zero was judged and passed, and the readable record of a container whose docker run raised
        # was judged too, with nothing to say what it held to its end was not measured. Neither is evidence.
        measured = {'exit_code': 0, 'final': {'bytes': 0, 'mounts': {'CARGO_TARGET_DIR': 0}}}

        def raised(command, **options):  # the container left its record, and then docker's CLI failed
            (Path(value(command, 'contain')) / (value(command, '--name') + '.memory.json')).write_text(
                json.dumps(measured), encoding='utf-8')
            raise RuntimeError('the docker CLI failed')
        for label, final, execute in [
                ('none', None, None), ('unreadable', '{"final": {"bytes": 7', None),
                ('no measurement', json.dumps({'exit_code': 0, 'final': {'error': 'unreadable entry'}}), None),
                ('an error beside its mounts', json.dumps({'exit_code': 0, 'final': dict(
                    measured['final'], error='unreadable entry')}), None),
                ('its docker run raised', None, raised)]:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, final=final, execute=execute)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual(len(started), 1)
                self.assertEqual((outcome, record['status']), (1, 'fail'))
                name = value(started[0][0], '--name')
                self.assertTrue(any('incomplete' in p and name in p for p in record['problems']), record['problems'])
                self.assertEqual([o for o in record['observations'] if o.get('final')], [], 'no final is judged')
                self.assertEqual(record['validation'], [])

    def test_what_a_container_measured_with_a_mount_unread_is_judged_and_leaves_the_measurement_incomplete(self):
        # B4 (ci-headroom r2): a mount the container could not read leaves its answer, or its final record, incomplete,
        # with what the other mounts held. H judges what it holds, and K16 does not pass: the unread mount's bytes
        # are unknown. Here the disk and the target together stay under H.
        mib = 1 << 20
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        partial = {'bytes': 1000 * mib, 'mounts': {'CARGO_TARGET_DIR': 1000 * mib},
                   'incomplete': 'TMPDIR: [Errno 5] Input/output error'}
        for way in ('answer', 'final'):
            def execute(command, way=way, **options):
                if way == 'final':
                    (Path(value(command, 'contain')) / (value(command, '--name') + '.memory.json')).write_text(
                        json.dumps({'exit_code': 0, 'final': partial}), encoding='utf-8')
                    return subprocess.CompletedProcess(command, 0, b'', b'')
                answered, stop = threading.Event(), threading.Event()
                server = threading.Thread(target=budget.answer_observations,
                                          args=(Path(value(command, 'contain')), lambda: answered.set() or partial, stop,
                                                budget.MEMORY), daemon=True)
                server.start()
                answered.wait(30)
                stop.set()
                server.join()
                return subprocess.CompletedProcess(command, 0, b'', b'')

            with self.subTest(way), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, execute=execute, measure=lambda: 500 * mib, policy=quick)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((record['status'], record['over_h'], record['peak_observed'], outcome),
                                 ('fail', False, 1500 * mib, 1))
                name = value(started[0][0], '--name')
                self.assertTrue(any('incomplete' in p and name in p and 'TMPDIR' in p for p in record['problems']),
                                record['problems'])
                self.assertEqual(record['validation'], [])

    def test_a_tmpfs_answer_is_judged_with_the_larger_of_the_walks_at_either_end_of_the_time_it_covers(self):
        # Astra (ci-headroom r1, B2): the mounts held 2,520 MiB at a sample while the disk held 560 MiB, which fell to
        # 540 MiB by the walk before the holder's next question. Together they held 3,080 MiB, over H's 3,072 MiB;
        # the answer judged with the walk before its own question alone made 3,060 MiB.
        mib = 1 << 20
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        answers = []

        def execute(command, **options):
            stop, told = threading.Event(), threading.Event()

            def measure():  # held nothing at the first question; 2,520 MiB at a sample before the second
                answers.append(0 if not answers else 2520 * mib)
                told.set() if len(answers) > 1 else None
                return {'bytes': answers[-1], 'mounts': {'CARGO_TARGET_DIR': answers[-1]}}
            server = threading.Thread(target=budget.answer_observations,
                                      args=(Path(value(command, 'contain')), measure, stop, budget.MEMORY), daemon=True)
            server.start()
            told.wait(30)
            stop.set()
            server.join()
            return subprocess.CompletedProcess(command, 0, b'', b'')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, _, outcome = drive(base, execute=execute, measure=lambda: (540 if answers else 560) * mib, policy=quick)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(answers[:2], [0, 2520 * mib])
        judged = [o for o in record['observations'] if o['tmpfs_bytes'] == 2520 * mib]
        self.assertEqual([o['bytes'] for o in judged][:1], [3080 * mib], record['observations'])
        self.assertEqual((record['status'], record['over_h'], record['peak_observed'], outcome),
                         ('fail', True, 3080 * mib, 1))
        self.assertEqual(record['validation'], [])

    def test_an_answer_that_the_mounts_hold_nothing_opens_the_next_interval(self):
        # Astra's reproduction (ci-headroom r3, B2): the disk held 512 MiB as the container started and 500 MiB once
        # it answered that its target held nothing; then the target held 2,565 MiB until it ended. That answer reached
        # the holder as a gone container's, so the holder kept the interval open, judged the 2,565 MiB with the 512 MiB
        # walk, and failed at 3,077 MiB. Each answer of nothing opens the next interval: 3,065 MiB, under H's 3,072.
        mib = 1 << 20
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        disk, held, answers, sampled = [512 * mib], [0], threading.Semaphore(0), threading.Event()

        def answered(path):  # what an answer reads of the target
            told = held[0]
            answers.release()
            return told

        def blocks(path):  # what a sample reads
            if held[0]:
                sampled.set()
            return held[0]

        def execute(command, **options):  # the container, as budget.py contain runs in it
            disk[0] = 500 * mib
            with TemporaryDirectory() as tmp:
                target, go, ran = Path(tmp).resolve() / 'target', Path(tmp).resolve() / 'go', {}
                target.mkdir()
                (target.parent / 'mounts').write_text(f'tmpfs {target} tmpfs rw 0 0\n', encoding='utf-8')
                child = [sys.executable, '-c', f'import os, time\nwhile not os.path.exists({str(go)!r}): time.sleep(0.02)']
                with patch.object(budget, 'memory_backed', answered), patch.object(budget, 'blocks_used', blocks), \
                        patch.object(budget.socket, 'gethostname', return_value=value(command, '--name')):
                    runner = threading.Thread(target=lambda: ran.update(code=budget.contain(
                        Path(value(command, 'contain')), child, memory={'CARGO_TARGET_DIR': target},
                        mounts=target.parent / 'mounts')))
                    runner.start()
                    try:  # a third answer read: the holder judged two answers of nothing, the second at 500 MiB
                        self.assertTrue(all(answers.acquire(timeout=30) for _ in range(3)))
                        held[0] = 2565 * mib
                        self.assertTrue(sampled.wait(30))
                    finally:
                        go.write_text('')
                        runner.join()
            return subprocess.CompletedProcess(command, ran['code'], b'', b'')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, execute=execute, measure=lambda: disk[0], policy=quick, final=None)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(len(started), 1)
        self.assertEqual((record['status'], record['over_h'], record['peak_observed'], outcome),
                         ('pass', False, 3065 * mib, 0), record['problems'])
        self.assertEqual(record['validation'], [])

    def test_a_final_record_is_judged_with_the_larger_of_the_walks_before_and_right_after_its_container_ended(self):
        # The record a container leaves as it ends covers what its mounts held since its last answer, here 2,520 MiB
        # with no question asked. The disk is walked right after the container ends: the larger of that walk and the
        # one before it ended, either way, 560 MiB, takes the host over H. Later walks find the disk empty.
        mib = 1 << 20
        slow = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=3600))
        record_left = json.dumps({'exit_code': 0,
                                  'final': {'bytes': 2520 * mib, 'mounts': {'CARGO_TARGET_DIR': 2520 * mib}}})
        for before, closing in [(560, 540), (540, 560)]:
            ended, walks = threading.Event(), []

            def execute(command, **options):
                ended.set()
                return subprocess.CompletedProcess(command, 0, b'', b'')

            def measure(before=before, closing=closing):
                if not ended.is_set():
                    return before * mib
                walks.append(closing if not walks else 0)
                return walks[-1] * mib

            with self.subTest(before=before, closing=closing), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, _, outcome = drive(base, execute=execute, measure=measure, policy=slow, final=record_left)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((record['status'], record['over_h'], record['peak_observed'], outcome),
                                 ('fail', True, 3080 * mib, 1))
                self.assertEqual(record['validation'], [])

    def test_each_container_is_judged_by_its_own_walks_and_its_final_record_is_an_observation_of_its_own(self):
        # Astra's reproduction (ci-headroom r2, B2 and B3): the offline fetch finds the cache cold, so an online fetch
        # follows, each in a container of its own. The offline one answered last with the disk at 2,950 MiB, and its
        # mounts then held 160 MiB until it ended; the online one answered at 2,800 MiB. Judged with the online one's
        # walks, the offline final made 2,960 MiB and the stage passed; by its own walks it is 3,110 MiB, over H's
        # 3,072. That final is an observation of its own: post_stage is the disk as it is then, and the card that asks
        # for the host is told the disk and its own container's mounts, never what an ended container held.
        mib = 1 << 20
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        disk, walked, told, fetches = [500 * mib], [None], {}, []

        def walk():  # the holder walks the disk, then asks the container: the latest walk is the question's
            walked[0] = disk[0]
            return disk[0]

        def execute(command, **options):
            observer = Path(value(command, 'contain'))
            if 'fetch' not in command:  # the card
                told.update(budget.ask(observer, budget.HOST, timeout=30))
                return subprocess.CompletedProcess(command, 0, b'', b'')
            offline = '--offline' in command
            fetches.append(value(command, '--name'))
            disk[0] = (2950 if offline else 2800) * mib
            answered, stop = threading.Event(), threading.Event()

            def measure():  # the cache's sources hold nothing yet whenever the holder asks
                if walked[0] == disk[0]:  # a question asked once the disk held what it holds while this one runs
                    answered.set()
                return {'bytes': 0, 'mounts': {'CARGO_SOURCES': 0}}
            server = threading.Thread(target=budget.answer_observations,
                                      args=(observer, measure, stop, budget.MEMORY), daemon=True)
            server.start()
            answered.wait(30)
            stop.set()
            server.join()  # its answer is written
            held = 160 * mib if offline else 0
            (observer / (fetches[-1] + '.memory.json')).write_text(json.dumps(
                {'exit_code': 0, 'final': {'bytes': held, 'mounts': {'CARGO_SOURCES': held}}}), encoding='utf-8')
            return subprocess.CompletedProcess(command, 101 if offline else 0, b'', b'')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, cards={'CORE-001': {'rust': True}}, execute=execute, measure=walk,
                                        policy=quick)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(len(started), 3, 'the offline fetch, the online one, the card')
        held = [(o.get('final'), o['bytes']) for o in record['observations'] if o['tmpfs_bytes'] == 160 * mib]
        self.assertEqual(held, [(fetches[0], 3110 * mib)], record['observations'])
        self.assertEqual((record['status'], record['over_h'], record['peak_observed'], outcome),
                         ('fail', True, 3110 * mib, 1))
        self.assertEqual((record['post_stage'], told.get('bytes')), (2800 * mib, 2800 * mib))
        self.assertEqual(record['validation'], [])

    def test_a_run_whose_controlled_environment_cannot_be_made_leaves_no_snapshot_on_the_host(self):
        # Astra (ci-headroom r1, B3): the snapshot came once the driver held the slot; then controlled_env() failed,
        # and the driver's last step only released the slot, so the snapshot stayed where K16 counts it.
        with TemporaryDirectory() as tmp, patch.object(windows.budget, 'controlled_env',
                                                       side_effect=OSError('the env root is a link')):
            base = Path(tmp).resolve()
            _, started, outcome = drive(base)
            left = sorted(str(p.relative_to(base)) for p in [*(base / 'transfer').iterdir(),
                                                              *(base / 'arm64').rglob('*')]
                          if p.suffix == '.zip' or 'runs' in p.parts)
        self.assertIsInstance(outcome, OSError)
        self.assertEqual(started, [])
        self.assertEqual(left, [], 'nothing of the snapshot stays on the host')

    def test_a_run_takes_its_checkout_as_the_launch_fixed_it_once_it_holds_the_slot_or_refuses_it(self):
        # B4 (ci-headroom r1): the launch fixes the checkout's source identity in the run's settings. Once the run holds
        # the slot the driver reads each file of it once and writes those bytes into its own run directory only when
        # they have the identity's SHA-256; a checkout that changed meanwhile is refused, and nothing it read stays.
        # Astra's reproduction (ci-headroom r2, B6): a file added meanwhile, another commit of the same files, another
        # branch at the same commit, or the same files made dirty passed, since each listed file held its bytes. The
        # driver compares the whole identity: the files git lists, HEAD, its branch and whether the checkout is dirty,
        # and refuses on a difference before it reads a file (ci-headroom r3, B6), so the refusal names that difference.
        cases = [('as launched', None, None),
                 ('changed', lambda repo: (repo / 'ci/checks.json').write_bytes(b'{"cards": {}}'), 'dirty'),
                 ('gone', lambda repo: (repo / 'ci/checks.json').unlink(), 'dirty'),
                 ('a file added', lambda repo: (repo / 'notes.txt').write_bytes(b'added as the run waited\n'),
                  'notes.txt'),
                 ('another commit of the same files',
                  lambda repo: git(repo, 'commit', '-q', '--allow-empty', '-m', 'the same files'), 'commit'),
                 ('another branch at the same commit', lambda repo: git(repo, 'checkout', '-q', '-b', 'other'),
                  'branch'),
                 ('the same files made dirty',
                  lambda repo: git(repo, 'update-index', '--chmod=+x', 'ci/checks.json'), 'dirty')]
        for label, meanwhile, named in cases:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                seen = {}

                def execute(command, **options):
                    where = Path(value(command, '--workdir'))
                    seen.update({str(p.relative_to(where)): p.read_bytes() for p in where.rglob('*') if p.is_file()})
                    return subprocess.CompletedProcess(command, 0, b'', b'')
                events, started, outcome = drive(base, execute=execute, meanwhile=meanwhile)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual(events[0], ('acquire', []), 'nothing is read or written before the slot is held')
                self.assertEqual(sorted(p.name for p in (base / 'transfer').iterdir()), ['r-k16.json', 'r-out.zip'])
                self.assertFalse((base / 'arm64/runs').exists() and any((base / 'arm64/runs').iterdir()),
                                 'the run directory, the checkout it took included, goes with the run')
                if meanwhile is None:
                    self.assertEqual(outcome, 0, record['problems'])
                    self.assertEqual(json.loads(seen.pop('.yuki-source.json', b'null')),
                                     windows.source_identity(base / 'checkout'))
                    self.assertEqual(seen, checkout({'CORE-001': {}}))
                else:
                    self.assertEqual((outcome, started), (1, []))
                    self.assertTrue(any('checkout changed' in p and named in p for p in record['problems']),
                                    record['problems'])

    def test_a_file_made_a_link_or_a_fifo_while_the_run_waited_is_refused_unread(self):
        # Astra's reproduction (ci-headroom r3, B6): the launch takes regular files alone, but the driver read each file
        # with read_bytes(). In a checkout dirty as it launched, a file made a link to the same bytes passed. A file made
        # a FIFO no one writes to held the driver, and the slot, in its read, even where the checkout had turned dirty,
        # which the driver refused only once it had read every file. The driver refuses a changed HEAD, branch,
        # dirtiness or file list before it opens a file, and opens each file without following a link or waiting for a
        # writer, reading it only when it is a regular file.
        opening = os.open

        def link(repo):
            (repo.parent / 'same.json').write_bytes((repo / 'ci/checks.json').read_bytes())
            (repo / 'ci/checks.json').unlink()
            (repo / 'ci/checks.json').symlink_to(repo.parent / 'same.json')

        def fifo(repo):
            (repo / 'ci/checks.json').unlink()
            os.mkfifo(repo / 'ci/checks.json')

        def unblock(path, stop, waited):  # a read that waits on the FIFO for a writer is let go after a while, and named
            while not stop.wait(3):
                try:
                    os.close(opening(path, os.O_WRONLY | os.O_NONBLOCK))
                    waited.append(path)
                except OSError:  # no reader holds it open
                    pass
        cases = [('other bytes, dirty as it launched', True,
                  lambda repo: (repo / 'ci/checks.json').write_bytes(b'{"cards": {}}'), 'ci/checks.json'),
                 ('a link to the same bytes, dirty as it launched', True, link, 'ci/checks.json'),
                 ('a FIFO, dirty as it launched', True, fifo, 'ci/checks.json'),
                 ('a FIFO, which made it dirty', False, fifo, 'dirty')]
        for label, dirty, meanwhile, named in cases:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                repo = base / 'checkout'
                for name, data in checkout({'CORE-001': {}}).items():
                    (repo / name).parent.mkdir(parents=True, exist_ok=True)
                    (repo / name).write_bytes(data)
                for line in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-q', '-m', 'the run\'s source']):
                    git(repo, *line)
                if dirty:
                    (repo / 'notes.txt').write_bytes(b'not committed\n')
                source = windows.source_identity(repo)
                meanwhile(repo)
                opened, stop, waited = [], threading.Event(), []

                def recording(path, *args, **kwargs):
                    opened.append(os.fsdecode(path))
                    return opening(path, *args, **kwargs)
                watchdog = threading.Thread(target=unblock, args=(repo / 'ci/checks.json', stop, waited), daemon=True)
                if meanwhile is fifo:
                    watchdog.start()
                try:
                    with patch.object(windows.os, 'open', recording), \
                            self.assertRaisesRegex(ValueError, 'checkout changed.*' + re.escape(named)):
                        windows.take_checkout({'repo': str(repo), 'source': source, 'runner': '',
                                               'zip_sha256': snapshot(source['files'])}, base / 'taken')
                finally:
                    stop.set()
                    if watchdog.ident:
                        watchdog.join()
                self.assertEqual(waited, [], 'no read waited for a writer')
                if not dirty:
                    self.assertEqual([p for p in opened if p.startswith(str(repo))], [], 'no file of it was opened')

    def test_a_checkout_git_cannot_describe_is_refused_and_never_read_as_clean(self):
        # Astra's reproduction (ci-headroom r3, B5): git status exited 128, and head() read the checkout as clean. As
        # the run waited, only the index's executable bit of a file changed, while HEAD, the files and their bytes
        # stayed, and the driver took the checkout. Each git command head() runs must answer, or the identity is
        # refused, built at the launch or taken by the driver. A detached HEAD is git's answer that there is no branch.
        def meanwhile(repo):
            git(repo, 'update-index', '--chmod=+x', 'ci/checks.json')
            git(repo, 'config', 'status.renames', 'bad')  # git status exits 128; ls-files still answers
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, meanwhile=meanwhile)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
            self.assertEqual((outcome, started), (1, []))
            self.assertTrue(any('git status' in p for p in record['problems']), record['problems'])
            with self.assertRaisesRegex(ValueError, 'git status'):
                windows.source_identity(base / 'checkout')
            git(base / 'checkout', 'config', '--unset', 'status.renames')
            git(base / 'checkout', 'checkout', '-q', '--detach')
            self.assertEqual(windows.head(base / 'checkout')['branch'], None)
            unborn = base / 'unborn'
            git(base, 'init', '-q', str(unborn))
            (unborn / 'notes.txt').write_bytes(b'no commit yet\n')
            with self.assertRaisesRegex(ValueError, 'git rev-parse'):
                windows.source_identity(unborn)

    def test_another_repository_s_run_carries_the_runner_as_sent_and_the_yuki_core_files_its_lock_pins(self):
        # EXT-073 runs here too: its checkout gets this runner's files, from the runner zip the launch sent and its
        # settings fix, and the yuki-core files its lock pins, read from yuki-core's git objects and checked against
        # the lock. The card is told the snapshot's SHA-256 the launch announced, which is of the files it took.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            core = base / 'core'
            (core / 'ci/v4').mkdir(parents=True)
            (core / 'ci/v4/budget.py').write_bytes(b'# the pinned tool\n')
            for line in (['init', '-q'], ['add', '-A'], ['commit', '-qm', 'tools']):
                git(core, *line)
            lock = {'commit': git(core, 'rev-parse', 'HEAD').strip(),
                    'files': {'ci/v4/budget.py': digest(b'# the pinned tool\n')}}
            files = {'ci/v4/core-tools.lock.json': json.dumps(lock).encode()}
            taken = {name: digest(data) for name, data in checkout({'CORE-001': {}}, files).items()}
            taken.update({windows.RUNNER + name: digest((windows.ROOT / name).read_bytes())
                          for name in windows.RUNNER_FILES})
            taken[windows.TOOLS + '/ci/v4/budget.py'] = digest(b'# the pinned tool\n')
            runner = base / 'transfer/r-runner.zip'
            runner.parent.mkdir(parents=True)
            with zipfile.ZipFile(runner, 'w') as bundle:
                for name in windows.RUNNER_FILES:
                    bundle.writestr(windows.RUNNER + name, (windows.ROOT / name).read_bytes())
            seen, told = {}, {}

            def execute(command, **options):
                where = Path(value(command, '--workdir'))
                seen.update({str(p.relative_to(where)): p.read_bytes() for p in where.rglob('*') if p.is_file()})
                told.update(a.split('=', 1) for at, a in enumerate(command) if at and command[at - 1] == '--env')
                return subprocess.CompletedProcess(command, 0, b'', b'')
            _, started, outcome = drive(
                base, execute=execute, card='EXT-001', files=files,
                settings_added={'runner': windows.RUNNER, 'runner_zip': str(runner), 'zip_sha256': snapshot(taken),
                                'runner_sha256': digest(runner.read_bytes()), 'core': str(core)})
        self.assertEqual(len(started), 1)
        for name in windows.RUNNER_FILES:
            self.assertEqual(seen.get(windows.RUNNER + name), (windows.ROOT / name).read_bytes(), name)
        self.assertEqual(seen.get(windows.TOOLS + '/ci/v4/budget.py'), b'# the pinned tool\n')
        self.assertEqual(told.get('YUKI_SOURCE_SNAPSHOT_SHA256'), snapshot(taken))

    def test_a_run_whose_files_are_not_the_snapshot_its_launch_announced_is_refused_before_its_card(self):
        # B7 (ci-headroom r2): before the card starts, the driver checks that the files it took into its run
        # directory are the snapshot whose SHA-256 the launch announced, which the card is told. Another refuses it.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, settings_added={'zip_sha256': '0' * 64})
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual((outcome, started), (1, []))
        self.assertTrue(any('announced' in p for p in record['problems']), record['problems'])

    def test_a_run_starts_nothing_while_docker_cannot_say_no_container_of_the_slot_is_left(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            events, started, outcome = drive(base, containers={'error': 'docker ps failed: Cannot connect'})
            self.assertFalse((base / 'arm64/runs').exists())
        self.assertIsInstance(outcome, RuntimeError)
        self.assertIn('Docker', str(outcome))
        self.assertEqual(started, [])
        self.assertEqual(events[-1], ('release',))

    def test_a_run_whose_container_docker_still_lists_packs_deletes_and_empties_nothing(self):
        # Its container outlived its docker run, and docker rm --force did not remove it: it may still write in
        # the run's directory and the platform's temporaries. The record says so; nothing there is packed,
        # deleted or emptied.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            writing = base / 'arm64' / POLICY['controlled_env']['TMPDIR'] / 'writing.tmp'
            writing.parent.mkdir(parents=True)
            writing.write_bytes(b'w')
            _, started, outcome = drive(base, stays=True)
            self.assertEqual(outcome, 1)
            self.assertEqual(len(started), 1)
            self.assertFalse((base / 'transfer/r-out.zip').exists(), 'nothing is packed')
            self.assertTrue((base / 'arm64/runs' / TOKEN / 'src').is_dir(), 'the run directory stays')
            self.assertTrue(writing.exists(), 'the temporaries stay')
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(record['status'], 'fail')
        name = value(started[0][0], '--name')
        self.assertTrue(any(name in problem for problem in record['problems']), record['problems'])

    def test_a_run_that_lost_the_slot_removes_only_its_own_container_and_keeps_its_files(self):
        # A newer generation took the slot while the run's container ran, and started one of its own under the slot's
        # label. The run removes only the container it started, packs and deletes nothing, and its record says where
        # its files stay: the slot's other containers, and its directories, are the new holder's.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            events, started, outcome = drive(base, lost=True)
            packed = (base / 'transfer/r-out.zip').exists()
            kept = (base / 'arm64/runs' / TOKEN / 'src').is_dir()
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        own = value(started[0][0], '--name')
        removed = [event[3:] for event in events if event[:3] == ('docker', 'rm', '--force')]
        self.assertEqual(removed, [(own,)], 'the run removes its own container, never the new holder\'s')
        self.assertEqual((outcome, packed, kept), (1, False, True), 'nothing is packed, and the run directory stays')
        self.assertEqual(record['status'], 'fail')
        where = os.path.join('arm64', 'runs', '<token>')
        self.assertTrue(any(where in problem for problem in record['problems']), record['problems'])

    def test_a_card_fetches_each_lock_it_builds_from_in_a_container_working_in_that_lock_s_folder(self):
        # CORE-074's case builds the SDK crates from sdk/rust/Cargo.lock offline, and cargo fetches the lock beside
        # the manifest of the folder it works in: each lock prefetches() names is fetched from its own folder.
        for spec, folders in [({'rust': True}, ['']), ({'prefetch': 'sdk/rust/Cargo.lock'}, ['sdk/rust']),
                              ({'rust': True, 'prefetch': 'sdk/rust/Cargo.lock'}, ['', 'sdk/rust']), ({}, [])]:
            with self.subTest(spec=spec), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, cards={'CORE-001': spec})
                checkout = base / 'arm64' / 'runs' / TOKEN / 'src'
                fetched = [value(argv, '--workdir') for argv, _ in started if 'fetch' in argv]
                self.assertEqual(outcome, 0)
                self.assertEqual(fetched, [str(checkout / folder) if folder else str(checkout) for folder in folders])
                self.assertEqual(value(started[-1][0], '--workdir'), str(checkout), 'the card runs from the checkout')

    def test_a_failed_docker_command_leaves_the_record_no_value_of_its_environment(self):
        # The online crate fetch fails in its container. The K16 record, evidence that may be published,
        # says so without the lease's token or the home directory its docker run line carried.
        def execute(command, **options):
            return subprocess.CompletedProcess(command, 101 if 'fetch' in command else 0, b'', b'')

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            _, started, outcome = drive(base, cards={'CORE-001': {'rust': True}}, execute=execute)
            text = (base / 'transfer/r-k16.json').read_text(encoding='utf-8')
        self.assertEqual(outcome, 1)
        self.assertEqual([argv[argv.index('cargo'):][:3] for argv, _ in started],
                         [['cargo', 'fetch', '--locked']] * 2, 'the offline fetch, then the online one')
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(str(Path.home()) + '/', text)
        failed = [p for p in json.loads(text)['problems'] if p.startswith('stage failed')]
        self.assertTrue(failed and 'cargo fetch --locked' in failed[0] and '101' in failed[0], failed)

    def test_a_record_s_problems_name_neither_the_home_directory_nor_the_lease_s_token(self):
        # The Mac's host could not be measured at first, and why names a path in the run's directory under the home
        # directory, a fictional one here, as Path.home() answers it on every platform (Windows reads USERPROFILE,
        # not HOME). Each path is expected in this platform's format, as JSON writes it.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / 'Users/sample'
            answers = [OSError(f"2 entries could not be read, first {home / '.yk41a/runs' / TOKEN / 'src/held.txt'}")]

            def measure():
                if answers:
                    raise answers.pop()
                return 0
            with patch.object(Path, 'home', return_value=home):
                _, _, outcome = drive(base, measure=measure)
            text = (base / 'transfer/r-k16.json').read_text(encoding='utf-8')
        self.assertEqual(outcome, 1)
        self.assertNotIn(json.dumps(str(home))[1:-1], text)
        self.assertNotIn(TOKEN, text)
        self.assertIn(json.dumps(str(Path('{home}/.yk41a/runs/<token>/src/held.txt')))[1:-1], text)

    def test_a_container_inherits_the_slot_only_when_its_holder_vouched_for_it(self):
        with TemporaryDirectory() as tmp, patch.object(budget, 'docker', lambda *args, **kwargs: '', create=True):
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


class Arm64Launcher(unittest.TestCase):
    def test_a_desktop_card_is_refused_on_linux_arm64_whose_image_has_no_node(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            desk = base / 'Yuki-Desktop'
            (desk / 'build-tools').mkdir(parents=True)
            (desk / 'build-tools/check-v41.mjs').write_text('', encoding='utf-8')
            code, _, said, started = launch(base, ['DESK-001', '--linux-arm64', '--repo', str(desk),
                                                   '--out', str(base / 'out')])
            self.assertEqual(code, 2)
            self.assertIn('Node', said)
            self.assertEqual(started, [])
            self.assertEqual(staged(base), [])

    def test_a_run_uses_only_the_image_image_py_made_from_this_recipe_and_accepted(self):
        cases = {'accepted': {},
                 'built for another platform': {'image': dict(IMAGE, Architecture='amd64')},
                 'declaring a volume': {'image': dict(IMAGE, Config={'User': 'ci', 'Volumes': {'/cache': {}}})},
                 'another image under the tag': {'accepted': dict(ACCEPTED, id='sha256:' + '2' * 64)},
                 'never accepted': {'accepted': None},
                 'no image': {'image': None}}
        for label, given in cases.items():
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                code, _, said, started = launch(base, ['CORE-001', '--linux-arm64', '--out', str(base / 'out')],
                                                **given)
                if label == 'accepted':
                    self.assertEqual([s['image'] for s in started], [IMAGE['Id']], 'it runs the image by its ID')
                else:
                    self.assertEqual((code, started), (2, []), said)
                    self.assertIn(TAG, said)
                    self.assertIn('image.py', said)
                    self.assertEqual(staged(base), [])

    def test_unverified_evidence_on_linux_arm64_stays_where_its_driver_wrote_it(self):
        def driver(settings, transfer):  # it wrote its evidence, and was killed before its last line
            for name in ('out.zip', 'k16.json'):
                (transfer / f"{settings['run_id']}-{name}").write_bytes(b'evidence')
            return ''

        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            code, printed, _, started = launch(base, ['CORE-001', '--linux-arm64', '--out', str(base / 'out')],
                                               driver=driver)
            run_id = started[0]['run_id']
            evidence = [str(base / 'mac/transfer' / f'{run_id}-{name}') for name in ('out.zip', 'k16.json')]
            self.assertEqual(code, 1)
            self.assertEqual(staged(base), sorted(Path(path).name for path in evidence), 'the only copy stays')
            reported = json.loads(printed.strip().splitlines()[-1])
            self.assertEqual(sorted(reported.get('local_evidence', [])), sorted(evidence), reported)


    def test_a_queued_run_puts_only_its_runner_on_the_host_and_fixes_its_source_in_its_settings(self):
        # Every byte in this Mac's transfer directory counts in K16, whoever holds the slot: a run queued behind
        # another leaves there only what its driver starts from. The launch fixes the checkout's source identity in
        # the run's settings, and the runner's own files, which the driver runs, are that identity's.
        def driver(settings, transfer):
            seen['before'] = sorted(p.name for p in transfer.iterdir())
            runner = transfer / f"{settings['run_id']}-runner.zip"
            with zipfile.ZipFile(runner) as bundle:
                seen['runner'] = {name: bundle.read(name) for name in bundle.namelist()}
            seen['runner_sha256'] = digest(runner.read_bytes())
            return ''

        changed = dict(IDENTITY, files=dict(IDENTITY['files'], **{'ci/windows.py': '0' * 64}))
        for label, identity in [('as it is', IDENTITY), ('its runner changed as it started', changed)]:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                seen = {}
                code, _, said, started = launch(base, ['CORE-001', '--linux-arm64', '--out', str(base / 'out')],
                                                driver=driver, identities=[identity])
                self.assertEqual(staged(base), [], 'every file of the run goes once it ends')
                if identity is changed:
                    self.assertEqual((code, started, seen), (2, [], {}), said)
                    continue
                run_id = started[0]['run_id']
                self.assertEqual(seen['before'], sorted(run_id + name for name in
                                                        ('-driver.py', '-policy.json', '-roots.json', '-runner.zip')))
                self.assertEqual(seen['runner'], {name: (windows.ROOT / name).read_bytes()
                                                  for name in windows.RUNNER_FILES}, 'the driver starts from these')
                self.assertEqual(started[0]['runner_sha256'], seen['runner_sha256'])
                self.assertEqual((started[0]['source'], started[0]['repo']), (IDENTITY, str(windows.ROOT)))

    def test_a_launcher_packs_no_snapshot_before_its_driver_ends_or_after(self):
        # Astra's reproduction (ci-headroom r1, B3): the driver said it held the slot, then gave up and released it
        # while the launcher read the checkout again; the launcher then packed the snapshot into a transfer directory
        # K16 counts against the slot's next holder. On this Mac the driver reads the checkout itself, once it holds
        # the slot, into its own run directory: the launcher packs nothing.
        checking, ended, packed, calls = threading.Event(), threading.Event(), [], []
        real = zipfile.ZipFile

        def identity(repo):
            calls.append(repo)
            if len(calls) > 1:  # the checkout read again once the driver said it held the slot
                checking.set()
                ended.wait(10)
            return IDENTITY

        def driver(settings, transfer):  # says it holds the slot, as round a's driver did, then gives up
            (transfer / f"{settings['run_id']}-held").write_bytes(b'')
            checking.wait(1)
            ended.set()
            return ''

        def spy(file, mode='r', *args, **kwargs):
            if mode == 'w' and not str(file).endswith('-runner.zip'):
                packed.append((Path(file).name, ended.is_set()))
            return real(file, mode, *args, **kwargs)

        with TemporaryDirectory() as tmp, patch.object(windows.zipfile, 'ZipFile', spy):
            base = Path(tmp).resolve()
            launch(base, ['CORE-001', '--linux-arm64', '--out', str(base / 'out')], driver=driver, identity=identity)
        self.assertEqual(packed, [], 'no snapshot packed by the launcher, before its driver ended or after')

    def test_another_repository_s_announced_snapshot_is_what_its_driver_takes_by_the_lock_its_identity_fixed(self):
        # Astra's reproduction (ci-headroom r2, B7): the launcher read the lock, lock A, for the yuki-core files it
        # carries, and only then fixed the source identity, by which the lock was lock B. It announced the snapshot of
        # lock B with lock A's files, while the driver, taking lock B as the identity fixed it, took lock B's.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            core, ext, into = base / 'core', base / 'ext', base / 'taken'
            (core / 'ci/v4').mkdir(parents=True)
            git(core, 'init', '-q', '-b', 'main')
            locks = []
            for tool in (b'# the tool lock A pins\n', b'# the tool lock B pins\n'):
                (core / 'ci/v4/budget.py').write_bytes(tool)
                git(core, 'add', '-A')
                git(core, 'commit', '-q', '-m', 'tool')
                locks.append(json.dumps({'commit': git(core, 'rev-parse', 'HEAD').strip(),
                                         'files': {'ci/v4/budget.py': digest(tool)}}).encode())
            (ext / 'ci/v4').mkdir(parents=True)
            (ext / 'ci/check.py').write_bytes(b'')
            (ext / 'ci/v4/core-tools.lock.json').write_bytes(locks[0])
            for line in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-q', '-m', 'card']):
                git(ext, *line)
            fixed = windows.source_identity

            def identity(repo):  # the lock is lock B by the time the launch fixes the identity
                (repo / 'ci/v4/core-tools.lock.json').write_bytes(locks[1])
                return fixed(repo)

            def driver(settings, transfer):  # takes the checkout as a driver here does once it holds the slot
                try:
                    windows.take_checkout(settings, into)
                except ValueError as error:
                    return str(error)
                return ''
            with patch.object(windows, 'CORE', core):
                _, _, said, started = launch(base, ['EXT-001', '--linux-arm64', '--repo', str(ext),
                                                    '--out', str(base / 'out')], driver=driver, identity=identity)
            taken = {str(p.relative_to(into)).replace(os.sep, '/'): digest(p.read_bytes())
                     for p in into.rglob('*') if p.is_file()} if into.is_dir() else {}
        self.assertEqual(len(started), 1, said)
        record = taken.pop('.yuki-source.json', None)
        self.assertEqual(taken.get(windows.TOOLS + '/ci/v4/budget.py'), digest(b'# the tool lock B pins\n'))
        self.assertEqual(snapshot(taken), started[0]['zip_sha256'], 'the launch announces what the driver took')
        self.assertIsNotNone(record)

    def test_a_driver_on_this_mac_starts_from_the_runner_s_files_alone(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            runner = base / 'r-runner.zip'
            with zipfile.ZipFile(runner, 'w') as bundle:
                bundle.writestr('.yuki-runner/ci/windows.py',
                                'def drive(S, roots, policy):\n    print("drove", S["zip_sha256"], roots, policy)\n'
                                '    return 3\n')
            sent = {'roots': base / 'r-roots.json', 'policy': base / 'r-policy.json'}
            for name, path in sent.items():
                path.write_text(json.dumps(name), encoding='utf-8')
            for label, sha, said in [('as sent', digest(runner.read_bytes()), (3, 'drove None roots policy')),
                                     ('another runner', '0' * 64, (1, ''))]:
                with self.subTest(label):
                    values = {'snapshot': str(base / 'r.zip'), 'zip_sha256': None, 'runner': '.yuki-runner/',
                              'runner_zip': str(runner), 'runner_sha256': sha,
                              **{f'{name}_path': str(path) for name, path in sent.items()},
                              **{f'{name}_sha256': digest(path.read_bytes()) for name, path in sent.items()}}
                    (base / 'r-driver.py').write_text('SETTINGS = ' + repr(json.dumps(values)) + '\n' + windows.DRIVER,
                                                      encoding='utf-8')
                    ran = subprocess.run([sys.executable, '-I', str(base / 'r-driver.py')], capture_output=True,
                                         text=True, cwd=base)
                    self.assertEqual((ran.returncode, ran.stdout.strip()), said, ran.stderr)
                    if label != 'as sent':
                        self.assertIn('is not what the launcher sent', ran.stderr)


if __name__ == '__main__':
    unittest.main()
