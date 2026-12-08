"""The Linux arm64 runner: ci/windows.py --linux-arm64 runs a card or the suite in Docker on the Mac, in
the Mac's one K16 slot, with the source read-only and every byte it writes under the platform's env root."""
import ast
import contextlib
import email.message
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
import urllib.request
import urllib.response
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


IMAGE_PATH = '/usr/local/cargo/bin:/usr/local/bin:/usr/bin:/bin'  # the image's own PATH, from its configuration


def size(text):
    return int(text[:-1]) << {'m': 20, 'g': 30}[text[-1]]


def allocated(size, unit):
    """What a file of size bytes takes on a volume that allocates whole units of unit bytes."""
    return -(-size // unit) * unit


def tool_archives(node=b'node', uv=b'uv'):
    """uv's and Node's release archives in small: upstream's names, layout and npm's link, node's and uv's bytes
    given. Returns the docker.tools entry that pins them, each by its HTTPS address, length, SHA-256 and the bytes
    of its regular files; each archive's files by their path in it; and the pages served() answers from, where
    uv's address redirects to another HTTPS host, as GitHub's release downloads do."""
    files = {'uv': {'uv-aarch64-unknown-linux-gnu/uv': uv, 'uv-aarch64-unknown-linux-gnu/uvx': b'uvx'},
             'node': {'node-v22.17.1-linux-arm64/bin/node': node,
                      'node-v22.17.1-linux-arm64/lib/node_modules/npm/bin/npm-cli.js': b"require('../lib/cli.js')"}}
    links = {'node-v22.17.1-linux-arm64/bin/npm': '../lib/node_modules/npm/bin/npm-cli.js'}
    tools, pages = {}, {}
    for name, suffix, mode, folder in [('uv', 'tar.gz', 'w:gz', 'uv-aarch64-unknown-linux-gnu'),
                                       ('node', 'tar.xz', 'w:xz', 'node-v22.17.1-linux-arm64/bin')]:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode=mode) as bundle:
            for path, data in files[name].items():
                info = tarfile.TarInfo(path)
                info.size, info.mode = len(data), 0o755
                bundle.addfile(info, io.BytesIO(data))
            for path, target in links.items() if name == 'node' else ():
                info = tarfile.TarInfo(path)
                info.type, info.linkname = tarfile.SYMTYPE, target
                bundle.addfile(info)
        data, address = archive.getvalue(), f'https://releases.test/{name}.{suffix}'
        tools[name] = {'archive': address, 'sha256': digest(data), 'bytes': len(data),
                       'unpacked': sum(len(d) for d in files[name].values()), 'bin': folder}
        pages[address] = data
    pages['https://assets.test/uv'], pages[tools['uv']['archive']] = pages[tools['uv']['archive']], (
        'redirect', 'https://assets.test/uv')
    return tools, files, pages


class Body(io.BytesIO):
    """A response's body: before(body), when given, runs ahead of each read, a read returns at most most bytes,
    and sent counts the bytes read."""

    def __init__(self, data, before=None, most=None):
        super().__init__(data)
        self.before, self.most, self.sent = before, most, 0

    def read(self, size=-1):
        block = super().read(self.ahead(size))
        self.sent += len(block)
        return block

    def read1(self, size=-1):
        block = super().read1(self.ahead(size))
        self.sent += len(block)
        return block

    def ahead(self, size):
        if self.before:
            self.before(self)
        if self.most is None:
            return size
        return self.most if size is None or size < 0 else min(size, self.most)

    def at_end(self):
        return self.tell() == len(self.getbuffer())


@contextlib.contextmanager
def served(pages):
    """urllib's HTTP and HTTPS transports answering from pages instead of the network: by address, bytes or a Body
    as a 200 response, ('redirect', address) as a 302 to it, with the Body given third as its own body, if any. A
    page that is a function is called when its address is asked for, which may block as a connection or its headers
    may, and answers with the page it returns. Yields the addresses asked for, in order."""
    asked = []

    def answer(handler, request):
        asked.append(request.full_url)
        page = pages[request.full_url]
        page = page() if callable(page) else page
        headers = email.message.Message()
        if isinstance(page, tuple):
            headers['Location'] = page[1]
            body, code, message = (page[2] if len(page) > 2 else Body(b'')), 302, 'Found'
        else:
            body, code, message = page if isinstance(page, Body) else Body(page), 200, 'OK'
        response = urllib.response.addinfourl(body, headers, request.full_url, code)
        response.msg = message
        return response

    with patch.object(urllib.request.HTTPSHandler, 'https_open', answer), \
            patch.object(urllib.request.HTTPHandler, 'http_open', answer):
        yield asked


def governing(found, at):
    """The mount a container sees at the path at: of the bind mounts found, the one with the deepest target that is
    at or holds it, since Docker mounts a deeper target over a shallower one."""
    holding = [m for m in found if Path(at).is_relative_to(m['target'])]
    return max(holding, key=lambda m: len(Path(m['target']).parts), default=None)


def found_on_path(command, name):
    """Where a container started by command finds name on its PATH, as the Mac holds it: the first PATH folder,
    under a mount of the line, whose file of that name exists, through the mount's source. None if none does."""
    path = next(a.partition('=')[2] for at, a in enumerate(command) if command[at - 1] == '--env' and
                a.startswith('PATH='))
    for folder in path.split(':'):
        for mount in mounts(command):
            if folder.startswith(mount['target'] + '/') and (Path(mount['source'] + folder[len(mount['target']):])
                                                            / name).exists():
                return Path(mount['source'] + folder[len(mount['target']):]) / name
    return None


def snapshot(path, cards, expands=None):
    """A source snapshot as the launcher packs it: its files and the record that names them. With expands, one
    more file, which the ZIP's directory says makes its files that many bytes once unpacked, though it holds none:
    a run refused on what the ZIP declares reads none of it."""
    files = {'ci/checks.json': json.dumps({'cards': cards}).encode()}
    record = {'commit': 'c' * 40, 'dirty': False, 'files': {name: digest(data) for name, data in files.items()}}
    record['tree_sha256'] = digest(json.dumps(record['files'], sort_keys=True).encode())
    with zipfile.ZipFile(path, 'w') as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
        bundle.writestr('.yuki-source.json', json.dumps(record))
        if expands is not None:
            bundle.writestr('large.bin', b'')
            bundle.getinfo('large.bin').file_size = expands - sum(m.file_size for m in bundle.infolist())
    return path


RECIPE = 'ci/v4/docker/linux-arm64.Dockerfile'
TAG = windows.image_tag((windows.ROOT / RECIPE).read_bytes())
IMAGE = {'Id': 'sha256:' + '1' * 64, 'Os': 'linux', 'Architecture': 'arm64',
         'Config': {'User': 'ci', 'Volumes': None, 'Env': ['PATH=' + IMAGE_PATH, 'LANG=C.UTF-8']}}
ACCEPTED = {'image': TAG, 'id': IMAGE['Id'], 'recipe_sha256': digest((windows.ROOT / RECIPE).read_bytes())}


def launch(base, argv, image=IMAGE, accepted=ACCEPTED, driver=None):
    """windows.main() with argv on a Mac whose roots are all under base, as `ci/windows.py --linux-arm64`
    starts a run there: Docker describing the recipe's tag as image (None: no such image), image.py's
    acceptance record holding accepted (None: none), and the driver, should it start, played by
    driver(settings, transfer), which returns what it prints. Returns the exit code, what main() printed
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
    identity = {'files': [], 'dirty': False, 'commit': 'c' * 40, 'tree_sha256': 't' * 64}
    with patch.dict(os.environ, {'YUKI_V4_ROOTS_PATH': str(base / 'roots.json'), 'YUKI_V4_WORKSPACE': str(base)}), \
            patch.object(sys, 'argv', ['windows.py', *argv]), patch.object(windows, 'docker', docker), \
            patch.object(windows, 'source_identity', lambda repo: identity), \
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


def drive(base, cards=None, containers=None, execute=None, stays=False, measure=lambda: 0, lost=False, policy=POLICY,
          mode='card', growth=GROWTH, card='CORE-001', tools=None, card_growth=None, expands=None):
    """windows.drive() for CORE-001 on the Mac's linux-aarch64 platform under base, with a stand-in slot whose
    acquire() records containers, what Lease.acquire() found of earlier holders' containers, Docker listing none
    of the slot's containers, or, with stays, listing each container the run started whatever docker rm --force
    says, and each command (a docker run line) answered by execute. With lost, a newer generation takes the slot
    once the first command ran, and starts SUCCESSOR, which Docker lists under the slot's label, as it lists the
    run's own container until docker rm --force names it. Returns the events in order (each docker call with its
    arguments), each command with the names the lease had vouched for when it started, and drive()'s exit code or
    what it raised. measure observes the host's disk, under policy (None: budget.observe_host). mode 'suite' runs the
    suite instead, with growth as the suite's planned growth (None: none planned). card may be another repository's,
    tools the platform's docker.tools and card_growth its docker.card_growth; with expands, the snapshot's files
    are declared to unpack to that many bytes."""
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
        if options.get('check') and done.returncode:
            raise subprocess.CalledProcessError(done.returncode, command)
        return done

    zipped = snapshot(base / 'transfer' / 'r.zip', cards or {'CORE-001': {}}, expands)
    settings = {'run_id': 'r', 'zip_sha256': digest(zipped.read_bytes()), 'host': 'mac',
                'platform': 'linux-aarch64', 'snapshot': str(zipped), 'mode': mode,
                'card': 'suite' if mode == 'suite' else card,
                'fault': None, 'host_candidate': False, 'release_candidate': False, 'dirty': False,
                'runner': '' if card.startswith('CORE-') else '.yuki-runner/',
                'roots_path': str(base / 'transfer/r-roots.json'),
                'policy_path': str(base / 'transfer/r-policy.json'), 'roots_sha256': 'r' * 64,
                'policy_sha256': 'p' * 64, 'image': 'yuki-v41/linux-arm64:0123456789ab', 'image_path': IMAGE_PATH,
                'workspace': str(base)}
    with patch.object(windows.budget, 'Lease', make), patch.object(windows.budget, 'execute', run), \
            patch.object(windows, 'docker', docker), patch.object(windows.budget, 'docker', docker), \
            patch.object(windows.budget.time, 'sleep'), patch('builtins.print'):
        try:
            layout = roots(base)
            if growth is not None:
                layout['hosts']['mac']['platforms']['linux-aarch64']['docker']['suite_growth'] = {
                    'bytes': growth, 'from': 'a test'}
            if tools is not None:
                layout['hosts']['mac']['platforms']['linux-aarch64']['docker']['tools'] = tools
            if card_growth is not None:
                layout['hosts']['mac']['platforms']['linux-aarch64']['docker']['card_growth'] = card_growth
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

    def test_the_mac_plans_its_arm64_suite_s_growth_in_whole_64_mib_and_says_where_it_came_from(self):
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        growth = docker['suite_growth']
        self.assertEqual(growth['bytes'] % (64 << 20), 0)
        self.assertLess(growth['bytes'], POLICY['hard_limit_bytes'])
        self.assertRegex(growth['from'], r'\b[0-9a-f]{7}\b', 'it names the commit whose runs it came from')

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

    def test_a_card_planned_on_its_own_is_checked_against_its_own_growth_and_any_other_against_the_suite_s(self):
        # Another repository's card sends its whole checkout, EXT-073's a 290 MB zip that sits in the opening, and
        # builds far less than the suite: once the roots plan its growth on its own, from its runs, the precheck
        # takes that, smaller or larger than the suite's. A card the roots do not plan, and the suite, still take
        # the suite's. A card's own growth that is no positive whole number of bytes plans nothing: nothing starts.
        h = POLICY['hard_limit_bytes']
        small, large, suite = 1024 << 20, 2560 << 20, 2240 << 20
        for card, mode, own, opening, planned, status in [('EXT-073', 'card', small, h - small, small, 'pass'),
                                                          ('EXT-073', 'card', small, h - small + 1, small, 'fail'),
                                                          ('EXT-073', 'card', large, h - large, large, 'pass'),
                                                          ('EXT-073', 'card', large, h - large + 1, large, 'fail'),
                                                          ('EXT-072', 'card', small, h - small, suite, 'fail'),
                                                          ('EXT-073', 'suite', small, h - small, suite, 'fail'),
                                                          ('EXT-073', 'card', 0, 0, None, 'fail'),
                                                          ('EXT-073', 'card', -1, 0, None, 'fail'),
                                                          ('EXT-073', 'card', True, 0, None, 'fail'),
                                                          ('EXT-073', 'card', 1.5, 0, None, 'fail')]:
            with self.subTest(card=card, mode=mode, own=own, opening=opening), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, card=card, mode=mode, growth=suite, measure=lambda: opening,
                                            card_growth={'EXT-073': {'bytes': own, 'from': 'a test'}},
                                            execute=summarised)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                checked = record.get('precheck', {})
                self.assertEqual((checked.get('status'), checked.get('planned_bytes'), checked.get('pre_stage')),
                                 (None, None, None) if planned is None else (status, planned, opening))
                self.assertEqual((bool(started), outcome == 0), (status == 'pass', status == 'pass'))

    def test_the_mac_plans_each_card_s_own_growth_in_whole_64_mib_within_h_and_says_where_it_came_from(self):
        # A card's own growth is a positive whole number of bytes no larger than H, past which no host could
        # start it; it may be larger than the suite's, should the card's runs measure it so.
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        self.assertIn('EXT-073', docker['card_growth'])
        for card, growth in docker['card_growth'].items():
            self.assertIs(type(growth['bytes']), int, card)
            self.assertGreater(growth['bytes'], 0, card)
            self.assertLessEqual(growth['bytes'], POLICY['hard_limit_bytes'], card)
            self.assertEqual(growth['bytes'] % (64 << 20), 0, card)
            self.assertRegex(growth['from'], r'\b[0-9a-f]{7}\b', 'it names the commit whose runs it came from')

    def test_a_run_s_planned_growth_is_at_least_what_its_snapshot_and_tools_put_on_the_mac(self):
        # Before anything starts the runner knows what the run must add: its snapshot's files, as the ZIP declares
        # them unpacked, and each tool's archive and unpacked files, all of them on the Mac at once. K16 counts a
        # file by what the volume allocates for it, whole units, so the precheck rounds each file up the same way:
        # each of the snapshot's, each archive, and each tool's files, as a whole until its archive's member table
        # is read. It takes that or the roots' plan, whichever is larger. EXT-073 planned at its 1,677,721,600
        # bytes, opening at 1 GiB, with a snapshot of 2 GiB and 1 byte, would reach H + 1 by unpacking alone: it is
        # refused. A snapshot whose files' lengths fit under H but whose allocation does not is refused too. Once
        # the member tables are read, before anything of the tools unpacks, each of their files rounds up: what no
        # longer fits is refused then, with no container started.
        h = POLICY['hard_limit_bytes']
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        planned = docker['card_growth']['EXT-073']['bytes']
        tools, files, pages = tool_archives()
        with TemporaryDirectory() as tmp:
            unit = windows.allocation_unit(tmp)
            unpacks = {}
            for expands in (1 << 20, 2 << 30, (2 << 30) + 1):
                with zipfile.ZipFile(snapshot(Path(tmp) / 'probe.zip', {'CORE-001': {}}, expands)) as bundle:
                    unpacks[expands] = sum(allocated(m.file_size, unit) for m in bundle.infolist() if not m.is_dir())
        archives = sum(allocated(tool['bytes'], unit) for tool in tools.values())
        known = archives + sum(allocated(tool['unpacked'], unit) for tool in tools.values())
        members = sum(allocated(len(data), unit) for archive in files.values() for data in archive.values())
        self.assertGreater(unpacks[2 << 30], 2 << 30)
        self.assertGreater(archives + members, known, 'each file rounds up, not only their sum')
        for label, tooled, expands, opening, least, status, runs in [
                ('the 2 GiB + 1 snapshot', None, (2 << 30) + 1, 1 << 30, unpacks[(2 << 30) + 1], 'fail', False),
                ('a snapshot whose length fits and allocation does not', None, 2 << 30, h - (2 << 30),
                 unpacks[2 << 30], 'fail', False),
                ('a snapshot at H by allocation', None, 2 << 30, h - unpacks[2 << 30], unpacks[2 << 30], 'pass', True),
                ('a snapshot and the tools at H by allocation', tools, 2 << 30, h - unpacks[2 << 30] - archives - members,
                 unpacks[2 << 30] + known, 'pass', True),
                ('a byte more, seen once the tools\' member tables are read', tools, 2 << 30,
                 h - unpacks[2 << 30] - archives - members + 1, unpacks[2 << 30] + known, 'pass', False),
                ('the roots plan more', tools, 1 << 20, h - planned, planned, 'pass', True)]:
            with self.subTest(label), TemporaryDirectory() as tmp, served(pages):
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, card='EXT-073', tools=tooled, expands=expands,
                                            measure=lambda: opening,
                                            card_growth={'EXT-073': {'bytes': planned, 'from': 'roots.json'}})
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                checked = record.get('precheck', {})
                self.assertEqual((checked.get('status'), checked.get('planned_bytes'), checked.get('pre_stage')),
                                 (status, least, opening))
                self.assertEqual(checked.get('planned_from'), {'roots': planned, 'snapshot': unpacks[expands],
                                                               'tools': known if tooled else 0})
                self.assertEqual((bool(started), outcome == 0), (runs, runs))
                if status == 'pass' and not runs:
                    self.assertTrue(any(str(members) in p for p in record['problems']), record['problems'])

    def test_the_tools_fit_what_h_leaves_when_they_unpack_not_what_the_precheck_measured(self):
        # Between the precheck and the tools' unpacking the host grows by more than the snapshot and the archives
        # the precheck counted: its own record in the lease log, anything else written meanwhile. The room the
        # tools' files must fit is measured again once their archives are on disk, and the larger use wins. At
        # an opening where the precheck's arithmetic leaves the tools exactly their files, one unit more on disk
        # by then refuses them, with nothing of them unpacked and no container started.
        h = POLICY['hard_limit_bytes']
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        planned = docker['card_growth']['EXT-073']['bytes']
        tools, files, pages = tool_archives()
        expands = 2 << 30
        with TemporaryDirectory() as tmp:
            unit = windows.allocation_unit(tmp)
            with zipfile.ZipFile(snapshot(Path(tmp) / 'probe.zip', {'CORE-001': {}}, expands)) as bundle:
                unpacks = sum(allocated(m.file_size, unit) for m in bundle.infolist() if not m.is_dir())
        archives = sum(allocated(tool['bytes'], unit) for tool in tools.values())
        members = sum(allocated(len(data), unit) for archive in files.values() for data in archive.values())
        opening = h - unpacks - archives - members
        with TemporaryDirectory() as tmp, served(pages):
            base = Path(tmp).resolve()

            def measure():  # the opening, and one unit more than the precheck counted once the archives are down
                fetched = any(base.rglob('*.download'))
                return opening + (unpacks + archives + unit if fetched else 0)
            _, started, outcome = drive(base, card='EXT-073', tools=tools, expands=expands, measure=measure,
                                        card_growth={'EXT-073': {'bytes': planned, 'from': 'roots.json'}})
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
            self.assertEqual(record.get('precheck', {}).get('status'), 'pass')
            self.assertEqual((bool(started), outcome == 0), (False, False))
            self.assertTrue(any(str(members) in p for p in record['problems']), record['problems'])
            self.assertFalse(any((base / 'runs').rglob('uv*/uv')) if (base / 'runs').exists() else False)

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

    def test_another_repository_s_card_runs_uv_node_and_npm_from_the_pinned_archives_mounted_read_only(self):
        # The image has no uv or Node, and Docker.raw has no room for a layer that would carry them: the runner
        # unpacks the archives roots.json pins into the run's directory and mounts it read-only, its folders first
        # on the card's PATH. What the card finds there is each archive's own bytes, npm the npm-cli.js of the
        # same Node; uv's archive came through a redirect, as GitHub serves it. yuki-core's cards need none of
        # them, get none and fetch nothing.
        for card in ('EXT-001', 'CORE-001'):
            with self.subTest(card), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, files, pages = tool_archives()
                seen = {}

                def execute(command, **options):
                    for name in ('uv', 'node', 'npm'):
                        found = found_on_path(command, name) if any(a.startswith('PATH=') for a in command) else None
                        seen[name] = found and (found.resolve(), found.resolve().read_bytes())
                    seen['mounts'] = mounts(command)
                    seen['path'] = next((a[len('PATH='):] for a in command if a.startswith('PATH=')), None)
                    seen['read-only'] = '--read-only' in command
                    return subprocess.CompletedProcess(command, 0, b'', b'')

                with served(pages) as asked:
                    events, started, outcome = drive(base, card=card, tools=tools, execute=execute)
                self.assertEqual(outcome, 0)
                self.assertEqual(len(started), 1)
                if card.startswith('CORE-'):
                    self.assertEqual((seen['uv'], seen['node'], seen['npm'], seen['path'], asked),
                                     (None, None, None, None, []))
                    continue
                self.assertEqual(asked, [tools['uv']['archive'], 'https://assets.test/uv', tools['node']['archive']])
                node, uv = files['node'], files['uv']
                self.assertEqual({name: seen[name] and seen[name][1] for name in ('uv', 'node', 'npm')},
                                 {'uv': uv['uv-aarch64-unknown-linux-gnu/uv'],
                                  'node': node['node-v22.17.1-linux-arm64/bin/node'],
                                  'npm': node['node-v22.17.1-linux-arm64/lib/node_modules/npm/bin/npm-cli.js']})
                self.assertEqual(seen['npm'][0].parents[3], seen['node'][0].parents[1] / 'lib',
                                 'npm is the npm-cli.js of the same Node install')
                held = [m for m in seen['mounts'] if seen['node'][0].is_relative_to(Path(m['source']).resolve())
                        and Path(m['source']).resolve() != base / 'arm64']
                self.assertTrue(held, seen['mounts'])
                for mount in held:
                    self.assertIn('readonly', mount, 'the card cannot change the tools it runs')
                    self.assertTrue(Path(mount['source']).is_relative_to(base / 'arm64'),
                                    'they lie in a root K16 measures')
                self.assertNotIn(TOKEN, seen['path'], 'the PATH a card gives its children names no lease')
                self.assertTrue(seen['path'].endswith(':' + IMAGE_PATH), 'the image\'s own PATH follows them')
                # Nothing goes into the image: the container's own filesystem is read-only, and no docker command
                # builds, commits, tags, pulls, loads or copies anything, nor makes a volume.
                self.assertTrue(seen['read-only'])
                writes = {'build', 'commit', 'tag', 'pull', 'load', 'import', 'cp', 'volume', 'create'}
                self.assertEqual([e for e in events if e[0] == 'docker' and writes & set(e[1:3])], [])

    def test_no_writable_mount_reaches_the_tools_a_card_runs(self):
        # The env root is writable in the container, and the run's directory, the tools' folder in it, lies in the
        # env root: wherever a writable mount reaches the tools, the container sees there a read-only mount of
        # them, which Docker lays over the writable one as the deeper target. No writable mount lies within them.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            tools, _, pages = tool_archives()
            with served(pages):
                _, started, outcome = drive(base, card='EXT-001', tools=tools)
        self.assertEqual(outcome, 0)
        line = started[0][0]
        found = mounts(line)
        path = next(a[len('PATH='):] for at, a in enumerate(line) if line[at - 1] == '--env' and a.startswith('PATH='))
        # The tools: on the Mac, what each mount that carries a folder of the card's PATH holds.
        trees = {Path(m['source']) for m in (governing(found, folder) for folder in path.split(':')) if m}
        self.assertTrue(trees)
        writable = [m for m in found if 'readonly' not in m]
        self.assertTrue(writable)
        for tree, mount in [(tree, mount) for tree in trees for mount in writable]:
            self.assertTrue(tree.is_relative_to(base / 'arm64'), tree)
            source = Path(mount['source'])
            self.assertFalse(source.is_relative_to(tree), mount)
            if not tree.is_relative_to(source):
                continue
            at = Path(mount['target']) / tree.relative_to(source)
            over = governing(found, at)
            self.assertIn('readonly', over, f'{at} is writable through {mount}')
            self.assertEqual(Path(over['source']) / at.relative_to(over['target']), tree)
            self.assertEqual([m for m in writable if Path(m['target']).is_relative_to(at)], [])

    def test_a_tool_s_folder_already_there_is_refused_and_nothing_unpacks_through_it(self):
        # Each tool's folder is made by the run, alone: an entry already where it goes, a link out of the roots or
        # a folder, is refused, so no archive unpacks through a link to where K16 does not measure and the cleanup
        # does not reach. No container starts.
        for label in ('a link out of the roots', 'a folder'):
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                elsewhere = base / 'elsewhere'
                elsewhere.mkdir()
                planted = base / 'arm64/runs' / TOKEN / 'tools/node'
                planted.parent.mkdir(parents=True)
                if label == 'a folder':
                    planted.mkdir()
                else:
                    planted.symlink_to(elsewhere, target_is_directory=True)
                tools, _, pages = tool_archives()
                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools)
                landed = sorted(str(p.relative_to(elsewhere)) for p in elsewhere.rglob('*'))
                self.assertEqual((outcome, started, landed), (1, [], []))

    def test_a_download_whose_file_is_replaced_before_it_unpacks_is_refused(self):
        # Another process on the Mac able to write the run replaces every file in the tools' folder once Node's last
        # byte has come, with an archive of other files under the same names. Under POSIX the run then refuses: an
        # archive whose name no longer holds the file its download wrote and verified is closed, never unpacked, so
        # no file K16 cannot see stays held open, and no container starts. Windows refuses the replacement itself
        # while the download holds the file, and the card runs the pinned archives' own files.
        names = {Path(path).name for archive in tool_archives()[1].values() for path in archive}
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            tools, files, pages = tool_archives()
            other = io.BytesIO()
            with tarfile.open(fileobj=other, mode='w:gz') as bundle:
                for archive in tool_archives(node=b'not node', uv=b'not uv')[1].values():
                    for path, data in archive.items():
                        info = tarfile.TarInfo(path)
                        info.size, info.mode = len(data), 0o755
                        bundle.addfile(info, io.BytesIO(data))
            folder = base / 'arm64/runs' / TOKEN / 'tools'
            refused, unpacked, seen = [], [], {}

            def replace(body):
                if body.at_end():
                    for entry in [e for e in folder.iterdir() if e.is_file() and not e.is_symlink()]:
                        (base / 'other').write_bytes(other.getvalue())
                        try:
                            os.replace(base / 'other', entry)
                        except PermissionError:  # Windows: the download holds it open
                            refused.append(entry.name)

            def measure():  # the stage observes the host once more after it fails, before the cleanup
                runs = base / 'arm64/runs'
                unpacked.extend(str(p) for p in runs.rglob('*') if p.name in names and p.is_file())
                return 0

            def execute(command, **options):
                seen.update({name: found_on_path(command, name).read_bytes() for name in ('uv', 'node')})
                return subprocess.CompletedProcess(command, 0, b'', b'')

            pages[tools['node']['archive']] = Body(pages[tools['node']['archive']], before=replace)
            with served(pages):
                _, started, outcome = drive(base, card='EXT-001', tools=tools, execute=execute, measure=measure)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        if os.name == 'nt':
            self.assertEqual(sorted(refused), ['node.download', 'uv.download'])
            self.assertEqual((outcome, len(started)), (0, 1))
            self.assertEqual(seen, {'uv': files['uv']['uv-aarch64-unknown-linux-gnu/uv'],
                                    'node': files['node']['node-v22.17.1-linux-arm64/bin/node']})
            return
        self.assertEqual((refused, outcome, started, unpacked), ([], 1, [], []))
        self.assertTrue(any('replaced' in p for p in record['problems']), record['problems'])

    def test_a_download_stops_before_the_block_that_would_take_it_past_its_pinned_length(self):
        # A source that sends more than the length roots.json pins: the runner never writes past that length, so
        # the K16 stage holds no more of the archive than the pin, and the archive is refused. No container starts.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            tools, _, pages = tool_archives()
            folder = base / 'arm64/runs' / TOKEN / 'tools'
            held = []

            def weigh(body):
                held.append(sum(p.stat().st_size for p in folder.iterdir() if p.is_file()) if folder.is_dir() else 0)

            address = tools['node']['archive']
            pages[address] = Body(pages[address] + bytes(4 << 20), before=weigh)
            with served(pages):
                _, started, outcome = drive(base, card='EXT-001', tools=tools)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual((outcome, started), (1, []))
        self.assertLessEqual(max(held), sum(tool['bytes'] for tool in tools.values()))
        self.assertTrue(any('node' in p and str(tools['node']['bytes']) in p for p in record['problems']),
                        record['problems'])

    def test_a_download_still_coming_at_its_deadline_is_refused(self):
        # One deadline holds for each download as a whole, however its bytes trickle in: a source too slow for it
        # is cut off before it is done and its archive refused, though each read returns well within the time one
        # may block. No container starts.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            tools, _, pages = tool_archives()
            address = tools['node']['archive']
            whole = len(pages[address])
            # drive() stubs time.sleep for the stage's waits: the source waits on an event instead.
            slow = pages[address] = Body(pages[address], before=lambda body: threading.Event().wait(0.1),
                                         most=whole // 10 + 1)
            with served(pages), patch.object(windows, 'TOOL_SECONDS', 0.3, create=True):
                _, started, outcome = drive(base, card='EXT-001', tools=tools)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual((outcome, started), (1, []))
        self.assertLess(slow.sent, whole, 'the source was not read to its end')
        self.assertTrue(any('node' in p for p in record['problems']), record['problems'])

    def test_the_deadline_holds_from_the_first_request_through_every_redirect_and_read(self):
        # The deadline holds for the download as a whole, not only between its reads: a connection or its headers
        # that do not come, at roots.json's address or at the one a redirect names, and a read that blocks past the
        # time left, each stop the download at its deadline, though none blocks as long as one step may (TOOL_WAIT).
        # The archive is refused and no container starts.
        for label in ('the first address does not answer', 'the redirect\'s address does not answer',
                      'a read blocks past the deadline'):
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives()
                release = threading.Event()  # drive() stubs time.sleep: the source waits on an event instead
                name, address = {'the first address does not answer': ('uv', tools['uv']['archive']),
                                 'the redirect\'s address does not answer': ('uv', 'https://assets.test/uv'),
                                 'a read blocks past the deadline': ('node', tools['node']['archive'])}[label]
                page = pages[address]
                if label == 'a read blocks past the deadline':
                    pages[address] = Body(page, before=lambda body: release.wait(5))
                else:
                    pages[address] = lambda page=page: (release.wait(5), page)[1]
                began = time.monotonic()
                with served(pages), patch.object(windows, 'TOOL_SECONDS', 0.5):
                    try:
                        _, started, outcome = drive(base, card='EXT-001', tools=tools)
                    finally:
                        took = time.monotonic() - began
                        release.set()
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started), (1, []))
                self.assertLess(took, 3, 'the run did not wait for the source')
                self.assertTrue(any(name in p and 'seconds' in p for p in record['problems']), record['problems'])

    def test_a_redirect_is_followed_with_its_own_body_closed_unread(self):
        # A redirect's own body says nothing the runner needs, however long it runs: it is closed unread, and the
        # download goes on at the address the redirect names.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            tools, files, pages = tool_archives()
            endless = Body(bytes(16 << 20), before=lambda body: threading.Event().wait(0.01), most=1 << 10)
            pages[tools['uv']['archive']] += (endless,)
            seen = {}

            def execute(command, **options):
                seen['uv'] = found_on_path(command, 'uv').read_bytes()
                return subprocess.CompletedProcess(command, 0, b'', b'')

            with served(pages) as asked:
                _, started, outcome = drive(base, card='EXT-001', tools=tools, execute=execute)
        self.assertEqual((outcome, len(started)), (0, 1))
        self.assertEqual(asked[:2], [tools['uv']['archive'], 'https://assets.test/uv'])
        self.assertEqual((endless.sent, seen['uv']), (0, files['uv']['uv-aarch64-unknown-linux-gnu/uv']))

    def test_a_tool_is_fetched_over_https_alone_from_its_first_request_through_every_redirect(self):
        # roots.json's address must be HTTPS, and so must every address a redirect leads to: one that is not is
        # never asked for, the archive is refused and no container starts.
        for label in ('a plain HTTP pin', 'a redirect to plain HTTP'):
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives()
                address = tools['node']['archive']
                plain = 'http://' + address.removeprefix('https://')
                pages[plain] = pages[address]
                if label == 'a plain HTTP pin':
                    tools['node']['archive'] = plain
                else:
                    pages[address] = ('redirect', plain)
                with served(pages) as asked:
                    _, started, outcome = drive(base, card='EXT-001', tools=tools)
                self.assertEqual((outcome, started), (1, []))
                self.assertEqual([a for a in asked if not a.startswith('https://')], [])

    def test_an_archive_that_is_not_the_pinned_one_is_refused_before_any_archive_is_unpacked_or_run(self):
        # A changed archive or a changed pin: every archive is downloaded and checked against its SHA-256 before
        # any is opened, so no file of either is ever unpacked, uv's no more than Node's, and no container starts.
        # The record names the tool and both digests.
        names = {Path(path).name for archive in tool_archives()[1].values() for path in archive}
        for label in ('a tampered archive', 'another pin'):
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives()
                pinned = tools['node']['sha256']
                if label == 'a tampered archive':  # as long as the pinned one
                    tampered = bytearray(pages[tools['node']['archive']])
                    tampered[-1] ^= 1
                    pages[tools['node']['archive']] = bytes(tampered)
                else:
                    tools['node']['sha256'] = pinned = '0' * 64
                unpacked = []

                def measure():
                    runs = base / 'arm64/runs'
                    unpacked.extend(str(p) for p in runs.rglob('*') if p.name in names and p.is_file())
                    return 0

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, unpacked), (1, [], []))
                self.assertTrue(any('node' in p and pinned in p for p in record['problems']), record['problems'])

    def test_a_tool_whose_files_are_not_its_pinned_bytes_is_refused_before_any_archive_unpacks(self):
        # The precheck counts each tool's unpacked files by the bytes roots.json pins: once every archive's SHA-256 is
        # checked, every archive's member table is read before any unpacks, so a pin the archive does not bear out,
        # uv's or Node's, larger or smaller, is refused with nothing of either written. A wrong pin cannot shrink the
        # plan unseen and then write past it. No container starts.
        names = {Path(path).name for archive in tool_archives()[1].values() for path in archive}
        for name, change in [('uv', 1), ('node', -1), ('node', 1)]:
            with self.subTest(name=name, change=change), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives()
                tools[name]['unpacked'] += change
                unpacked = []

                def measure():  # the stage observes the host once more after it fails, before the cleanup
                    runs = base / 'arm64/runs'
                    unpacked.extend(str(p) for p in runs.rglob('*') if p.name in names and p.is_file())
                    return 0

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, unpacked), (1, [], []))
                self.assertTrue(any(name in p and str(tools[name]['unpacked']) in p for p in record['problems']),
                                record['problems'])

    def test_the_tools_bytes_count_in_the_run_s_k16_stage_and_leave_with_the_run(self):
        # The stage observes the host as K16 does (budget.observe_host), the tools' folder included while the card
        # runs; once the run is cleaned up they are gone. A random node keeps the archive as large as its file. The
        # driver runs on the Mac, never under an outer holder: the fixture's host is measured where it is.
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        node = os.urandom(8 << 20)
        outside = {k: v for k, v in os.environ.items() if k != budget.OBSERVER}
        with TemporaryDirectory() as tmp, patch.dict(os.environ, outside, clear=True):
            base = Path(tmp).resolve()
            for root in ('mac', 'yk41', 'arm64'):
                (base / root).mkdir()
            tools, _, pages = tool_archives(node=node)
            during = []

            def execute(command, **options):
                during.append(budget.observe_host(budget.host(roots(base), 'mac', platform='linux-aarch64')))
                return subprocess.CompletedProcess(command, 0, b'', b'')

            with served(pages):
                _, _, outcome = drive(base, card='EXT-001', tools=tools, execute=execute, measure=None, policy=quick)
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
        self.assertEqual(outcome, 0, record['problems'])
        self.assertGreaterEqual(min(during), len(node))
        self.assertGreaterEqual(record['peak_observed'], len(node))
        self.assertLess(record['post_cleanup'], len(node))

    def test_the_mac_pins_uv_0_12_0_and_node_22_17_1_by_their_upstream_archives(self):
        tools = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']['tools']
        self.assertEqual(tools['uv']['archive'],
                         'https://github.com/astral-sh/uv/releases/download/0.12.0/uv-aarch64-unknown-linux-gnu.tar.gz')
        self.assertEqual(tools['node']['archive'], 'https://nodejs.org/dist/v22.17.1/node-v22.17.1-linux-arm64.tar.xz')
        for name, tool in tools.items():
            self.assertRegex(tool['sha256'], r'^[0-9a-f]{64}$', name)
            self.assertIn('sha256', tool['from'].lower(), 'it says where upstream publishes the digest')
            for key in ('bytes', 'unpacked'):  # what the precheck counts before anything is fetched
                self.assertIs(type(tool[key]), int, (name, key))
                self.assertGreater(tool[key], 0, (name, key))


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
                    self.assertEqual([s['image_path'] for s in started], [IMAGE_PATH],
                                     "and tells the driver its PATH, which a card's tools go before")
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


if __name__ == '__main__':
    unittest.main()
