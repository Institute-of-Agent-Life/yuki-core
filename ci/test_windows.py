"""The Linux arm64 runner: ci/windows.py --linux-arm64 runs a card or the suite in Docker on the Mac, in
the Mac's one K16 slot, with the source read-only and every byte it writes under the platform's env root."""
import ast
import contextlib
import email.message
import io
import json
import lzma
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


def ar(members):
    """An ar archive as dpkg-deb writes a Debian package: each of members, (name, bytes), or (name, bytes, size) with
    size the length its header gives in place of the bytes' own, then a newline after an odd length."""
    package = b'!<arch>\n'
    for name, member, *size in members:
        package += f'{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{size[0] if size else len(member):<10}`\n'.encode()
        package += member + (b'\n' if len(member) % 2 else b'')
    return package


def debian_tar(entries, links=None, extra=(), compression='xz', executable=()):
    """A tar archive as dpkg-deb packs a package's member: ./ and every folder above entries, {path: bytes}, and links,
    {path: target}, then each of them, its path under ./ as Debian writes it, executable's 0755; then extra,
    (TarInfo, bytes or None) pairs, laid in as they are. compression '' leaves it a plain tar."""
    entries = dict(entries, **(links or {}))
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode='w:' + compression, **({'preset': 0} if compression == 'xz' else {})
                      ) as bundle:
        for folder in ['.', *sorted({str(p) for path in entries for p in Path(path).parents} - {'.'})]:
            info = tarfile.TarInfo('./' if folder == '.' else './' + folder + '/')
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            bundle.addfile(info)
        for path, content in entries.items():
            info = tarfile.TarInfo('./' + path)
            if path in (links or {}):
                info.type, info.linkname = tarfile.SYMTYPE, content
                bundle.addfile(info)
                continue
            info.size, info.mode = len(content), 0o755 if path in executable else 0o644
            bundle.addfile(info, io.BytesIO(content))
        for info, content in extra:
            bundle.addfile(info, None if content is None else io.BytesIO(content))
    return archive.getvalue()


def deb(data, links=None, scripts=None, extra=(), compression='xz', members=None):
    """A Debian binary package as dpkg-deb lays it out: an ar archive (ar()) of debian-binary, control.tar.xz (its
    control file, and scripts, {name: text}, as its maintainer scripts) and its data member, data.tar.xz, or data.tar
    with compression '', of data, links and extra (debian_tar()). members, when given, turns the ar archive's
    [(name, bytes)] into what it holds."""
    scripts = {name: text.encode() for name, text in (scripts or {}).items()}
    parts = [('debian-binary', b'2.0\n'),
             ('control.tar.xz', debian_tar(dict({'control': b'Package: p\nArchitecture: arm64\n'}, **scripts),
                                           executable=scripts)),
             ('data.tar' + ('.' + compression if compression else ''), debian_tar(data, links, extra, compression))]
    return ar(members(parts) if members else parts)


def repin(tools, pages, name, package, unpacked):
    """The tool name's address answers package, which tools pins by its own SHA-256 and length, its files unpacked
    bytes."""
    pages[tools[name]['archive']] = package
    tools[name].update(sha256=digest(package), bytes=len(package), unpacked=unpacked)


def landed_in(base):
    """Each file and link drive() under base has unpacked so far into its tools' folders, by its path there; no link
    is followed."""
    tools = base / 'arm64/runs' / TOKEN / 'tools'
    return sorted(str(Path(folder, name).relative_to(tools)) for folder, folders, names in os.walk(tools)
                  if Path(folder) != tools for name in [*names, *(f for f in folders if Path(folder, f).is_symlink())])


def sparse_tar(path, data, size):
    """A plain tar archive of one GNU sparse file, path, size bytes long: data, then a hole to its end. tarfile reads
    such a member but cannot write one, so its header is written here: tarfile's own for data, then the type, the
    sparse map's one part and the file's length set in it, and its checksum made again."""
    info = tarfile.TarInfo(path)
    info.size, info.mode = len(data), 0o755
    header = bytearray(info.tobuf(tarfile.GNU_FORMAT))
    header[156:157] = tarfile.GNUTYPE_SPARSE
    header[386:410] = tarfile.itn(0, 12, tarfile.GNU_FORMAT) + tarfile.itn(len(data), 12, tarfile.GNU_FORMAT)
    header[483:495] = tarfile.itn(size, 12, tarfile.GNU_FORMAT)
    header[148:156] = b' ' * 8
    header[148:155] = b'%06o\0' % sum(header)
    return bytes(header) + data + bytes(-len(data) % 512) + bytes(1024)


LIB, INCLUDE, MULTIARCH ='usr/lib/aarch64-linux-gnu', 'usr/include', 'usr/include/aarch64-linux-gnu'
OPENSSL_LINKS = {f'{LIB}/libssl.so': 'libssl.so.3', f'{LIB}/libcrypto.so': 'libcrypto.so.3'}  # libssl-dev's


def openssl_packages(crypto=b'!<arch>\nlibcrypto.a', marker=None, **dev):
    """libssl-dev and the libssl3t64 it depends on, at one version, in small: Debian's paths and layout, with the
    multiarch headers apart and libssl-dev's libssl.so and libcrypto.so linking to libssl3t64's libraries; crypto the
    bytes of its libcrypto.a; each with a postinst that writes to marker, should anything run it; dev, any, passed on
    to deb() for libssl-dev, whose pin counts the files its extra adds. Returns the docker.tools entries that pin them,
    libssl-dev's setting the variables roots.json itself pins for it, which openssl-sys and the C compiler read; each
    package's data files by path; and the pages their pool addresses answer."""
    files = {'libssl-dev': {f'{INCLUDE}/openssl/opensslv.h': b'# define OPENSSL_VERSION_MAJOR 3\n',
                            f'{INCLUDE}/openssl/macros.h': b'# define OPENSSL_MACROS_H\n',
                            f'{MULTIARCH}/openssl/opensslconf.h': b'# include <openssl/configuration.h>\n',
                            f'{MULTIARCH}/openssl/configuration.h': b'# define OPENSSL_CONFIGURED_API 30000\n',
                            f'{LIB}/libcrypto.a': crypto, f'{LIB}/libssl.a': b'!<arch>\nlibssl.a',
                            f'{LIB}/pkgconfig/openssl.pc': b'Name: OpenSSL\nVersion: 3.5.0\n'},
             'libssl3t64': {f'{LIB}/libssl.so.3': b'\x7fELF libssl.so.3',
                            f'{LIB}/libcrypto.so.3': b'\x7fELF libcrypto.so.3'}}
    links = {'libssl-dev': OPENSSL_LINKS}
    scripts = {'postinst': f'#!/bin/sh\necho ran >> {marker or "/dev/null"}\n'}
    tools, pages = {}, {}
    for name in ('libssl-dev', 'libssl3t64'):
        options = dev if name == 'libssl-dev' else {}
        data = deb(files[name], links.get(name), scripts, **options)
        address = f'https://deb.test/pool/{name}_3.5.0-1_arm64.deb'
        added = sum(info.size for info, _ in options.get('extra', ()) if info.isreg())
        tools[name] = {'archive': address, 'sha256': digest(data), 'bytes': len(data),
                       'unpacked': sum(len(d) for d in files[name].values()) + added}
        pages[address] = data
    tools['libssl-dev']['env'] = dict(json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(
        encoding='utf-8'))['hosts']['mac']['platforms']['linux-aarch64']['docker']['tools']['libssl-dev']['env'])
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


def environment(command):
    """The variables a docker run line sets in its container, by name."""
    return dict(a.partition('=')[::2] for at, a in enumerate(command) if command[at - 1] == '--env')


def opened(command, at):
    """What a container started by command reads at the path at, as the Mac holds it, and the mount it reads it
    through: each link on the way followed as the container follows it, inside its own view of the mounts. None
    for the bytes when nothing is there."""
    at = Path(at)
    for _ in range(8):
        mount = governing(mounts(command), at)
        if mount is None:
            return None, None
        here = Path(mount['source']) / at.relative_to(mount['target'])
        if not here.is_symlink():
            return (here.read_bytes() if here.is_file() else None), mount
        at = Path(os.path.normpath(at.parent / os.readlink(here)))
    return None, None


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


def committed(repo, files):
    """repo made a git checkout of files, {path: bytes}, in one commit on main; its source identity."""
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    for line in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-q', '-m', 'the run\'s source']):
        git(repo, *line)
    return windows.source_identity(repo)


RECIPE = 'ci/v4/docker/linux-arm64.Dockerfile'
TAG = windows.image_tag((windows.ROOT / RECIPE).read_bytes())
IMAGE = {'Id': 'sha256:' + '1' * 64, 'Os': 'linux', 'Architecture': 'arm64',
         'Config': {'User': 'ci', 'Volumes': None, 'Env': ['PATH=' + IMAGE_PATH, 'LANG=C.UTF-8']}}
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
          meanwhile=None, tools=None, card_growth=None):
    """windows.drive() for CORE-001 on the Mac's linux-aarch64 platform under base, with a stand-in slot whose
    acquire() records containers, what Lease.acquire() found of earlier holders' containers, Docker listing none
    of the slot's containers, or, with stays, listing each container the run started whatever docker rm --force
    says, and each command (a docker run line) answered by execute. With lost, a newer generation takes the slot
    once the first command ran, and starts SUCCESSOR, which Docker lists under the slot's label, as it lists the
    run's own container until docker rm --force names it. Returns the events in order (each docker call with its
    arguments), each command with the names the lease had vouched for when it started, and drive()'s exit code or
    what it raised. measure observes the host's disk, under policy (None: budget.observe_host). mode 'suite' runs the
    suite instead, with growth as the suite's planned growth (None: none planned). Each container that execute
    leaves no record of its own leaves final as its record (None: none). The run's source is the git checkout under
    base/checkout, one commit holding files besides ci/checks.json, as the launch fixed its identity and each file's
    length in the run's settings, to which settings_added adds; meanwhile(checkout), when given, then changes the
    checkout. card names the card, which may be another repository's, tools the platform's docker.tools and
    card_growth its docker.card_growth."""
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
    source = committed(repo, checkout(cards or {'CORE-001': {}}, files))
    sizes = {name: (repo / name).stat().st_size for name in source['files']}  # as the launch fixes them
    if meanwhile:  # once the launch fixed its identity
        meanwhile(repo)
    settings = {'run_id': 'r', 'zip_sha256': snapshot(source['files']), 'host': 'mac', 'platform': 'linux-aarch64',
                'snapshot': str(base / 'transfer/r.zip'), 'source': source, 'repo': str(repo),
                'mode': mode, 'card': 'suite' if mode == 'suite' else card,
                'fault': None, 'host_candidate': False, 'release_candidate': False, 'dirty': False,
                'runner': '',
                'roots_path': str(base / 'transfer/r-roots.json'),
                'policy_path': str(base / 'transfer/r-policy.json'), 'roots_sha256': 'r' * 64,
                'policy_sha256': 'p' * 64, 'image': 'yuki-v41/linux-arm64:0123456789ab', 'image_path': IMAGE_PATH,
                'sizes': sizes, 'workspace': str(base), **(settings_added or {})}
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

    def test_a_card_planned_on_its_own_is_checked_against_its_own_growth_and_any_other_against_the_suite_s(self):
        # Another repository's card builds far less than the suite: once the roots plan its growth on its own, from
        # its runs, the precheck takes that, smaller or larger than the suite's. A card the roots do not plan, and the
        # suite, still take the suite's. A card's own growth that is no positive whole number of bytes plans nothing:
        # nothing starts.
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

    def test_a_card_with_no_growth_of_its_own_is_planned_at_its_repository_s_and_yuki_core_s_never_by_another_s(self):
        # Another repository's card in Docker takes a full checkout of it, so its opening and the suite's growth never
        # fit under H: a card the roots plan no growth of its own for takes its repository's, card_growth keyed by
        # its prefix. Its own, smaller or larger, still wins. yuki-core's cards and the suite take the suite's.
        h = POLICY['hard_limit_bytes']
        small, repository, large, suite = 1024 << 20, 1600 << 20, 2560 << 20, 2240 << 20
        for card, mode, own, opening, planned, status in [('EXT-082', 'card', None, h - repository, repository, 'pass'),
                                                          ('EXT-082', 'card', None, h - repository + 1, repository,
                                                           'fail'),
                                                          ('EXT-073', 'card', small, h - small, small, 'pass'),
                                                          ('EXT-073', 'card', large, h - large, large, 'pass'),
                                                          ('CORE-001', 'card', None, h - suite, suite, 'pass'),
                                                          ('EXT-082', 'suite', None, h - suite, suite, 'pass')]:
            with self.subTest(card=card, mode=mode, own=own, opening=opening), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                plans = {'EXT': {'bytes': repository, 'from': 'a test'}}
                if own is not None:
                    plans[card] = {'bytes': own, 'from': 'a test'}
                _, started, outcome = drive(base, card=card, mode=mode, growth=suite, measure=lambda: opening,
                                            card_growth=plans, execute=summarised)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                checked = record.get('precheck', {})
                self.assertEqual((checked.get('status'), checked.get('planned_bytes'), checked.get('pre_stage')),
                                 (status, planned, opening))
                self.assertEqual((bool(started), outcome == 0), (status == 'pass', status == 'pass'))

    def test_the_mac_plans_an_ext_card_s_growth_a_quarter_over_the_most_ext_073_s_runs_grew(self):
        # The largest growth of EXT-073's runs, each its highest stage peak less its opening, a quarter over, rounded
        # up to 64 MiB, plans an EXT card the roots plan no growth of its own for.
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        growth = docker['card_growth']['EXT']
        measured = [tuple(map(int, found)) for found in re.findall(r'(\d+) - (\d+) = (\d+)', growth['from'])]
        self.assertGreaterEqual(len(measured), 2, growth['from'])
        self.assertTrue(all(peak - opening == grew for peak, opening, grew in measured), measured)
        quarter_over = -(-max(grew for _, _, grew in measured) * 5 // 4)
        self.assertEqual(growth['bytes'], -(-quarter_over // (64 << 20)) * (64 << 20))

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

    def test_a_run_s_planned_growth_is_at_least_what_its_checkout_and_tools_put_on_the_mac(self):
        # Before anything starts the runner knows what the run must add: the files take_checkout() writes, at the
        # lengths the launch fixed for them (it refuses a file of another length), with the record beside them, and
        # each tool's archive and unpacked files, all of them on the Mac at once. K16 counts a file by what the
        # volume allocates for it, whole units, so the precheck rounds each file up the same way: each file of the
        # checkout, each archive, and each tool's files, as a whole until its archive's member table is read. It
        # takes that or the roots' plan, whichever is larger. EXT-073 planned at its 1,677,721,600 bytes, opening at
        # 1 GiB, with a checkout of 2 GiB and 1 byte, would reach H + 1 by its copy alone: it is refused before a
        # file of it is read. With the card's own plan at one byte, so that the checkout and the tools decide: a
        # checkout whose files' lengths fit under H but whose allocation does not is refused too, and once the member
        # tables are read, before anything of the tools unpacks, each of their files rounds up: what no longer fits
        # is refused then, with no container started.
        h = POLICY['hard_limit_bytes']
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        planned = docker['card_growth']['EXT-073']['bytes']
        tools, files, pages = tool_archives()
        extra = {'large.bin': b'\0' * 100}
        taken = {name: len(data) for name, data in checkout({'CORE-001': {}}, extra).items()}
        declared = dict(taken, **{'large.bin': (2 << 30) + 1})
        with TemporaryDirectory() as tmp:
            unit = windows.allocation_unit(tmp)
            named = len(json.dumps(committed(Path(tmp) / 'probe', checkout({'CORE-001': {}}, extra)),
                                   ensure_ascii=False).encode())
        lengths = sum(taken.values()) + named
        copied = sum(allocated(size, unit) for size in [*taken.values(), named])
        huge = sum(allocated(size, unit) for size in [*declared.values(), named])
        archives = sum(allocated(tool['bytes'], unit) for tool in tools.values())
        known = archives + sum(allocated(tool['unpacked'], unit) for tool in tools.values())
        members = sum(allocated(len(data), unit) for archive in files.values() for data in archive.values())
        self.assertGreater(copied, allocated(lengths, unit), 'each file rounds up, not only their sum')
        self.assertGreater(archives + members, known, 'each file rounds up, not only their sum')
        for label, sizes, tooled, own, opening, least, status, runs in [
                ('the 2 GiB + 1 checkout', declared, None, planned, 1 << 30, huge, 'fail', False),
                ('a checkout whose length fits and allocation does not', None, None, 1, h - lengths, copied, 'fail',
                 False),
                ('a checkout at H by allocation', None, None, 1, h - copied, copied, 'pass', True),
                ('a checkout and the tools at H by allocation', None, tools, 1, h - copied - archives - members,
                 copied + known, 'pass', True),
                ('a byte more, seen once the tools\' member tables are read', None, tools, 1,
                 h - copied - archives - members + 1, copied + known, 'pass', False),
                ('the roots plan more', None, tools, planned, h - planned, planned, 'pass', True)]:
            with self.subTest(label), TemporaryDirectory() as tmp, served(pages), \
                    patch.object(windows, 'take_checkout', wraps=windows.take_checkout) as took:
                base = Path(tmp).resolve()
                _, started, outcome = drive(base, card='EXT-073', tools=tooled, files=extra, measure=lambda: opening,
                                            settings_added={'sizes': sizes} if sizes else None,
                                            card_growth={'EXT-073': {'bytes': own, 'from': 'roots.json'}})
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                checked = record.get('precheck', {})
                self.assertEqual((checked.get('status'), checked.get('planned_bytes'), checked.get('pre_stage')),
                                 (status, least, opening))
                self.assertEqual(checked.get('planned_from'), {'roots': own, 'snapshot': huge if sizes else copied,
                                                               'tools': known if tooled else 0})
                self.assertEqual((bool(started), outcome == 0), (runs, runs))
                self.assertEqual(took.called, status == 'pass', 'a refused run reads no file of its checkout')
                if status == 'pass' and not runs:
                    self.assertTrue(any(str(members) in p for p in record['problems']), record['problems'])

    def test_the_tools_fit_what_h_leaves_when_they_unpack_not_what_the_precheck_measured(self):
        # Between the precheck and the tools' unpacking the host grows by more than the checkout and the archives
        # the precheck counted: its own record in the lease log, anything else written meanwhile. The room the
        # tools' files must fit is measured again once their archives are on disk, and the larger use wins. At
        # an opening where the precheck's arithmetic leaves the tools exactly their files, one unit more on disk
        # by then refuses them, with nothing of them unpacked and no container started.
        h = POLICY['hard_limit_bytes']
        tools, files, pages = tool_archives()
        with TemporaryDirectory() as tmp:
            unit = windows.allocation_unit(tmp)
            source = committed(Path(tmp) / 'probe', checkout({'CORE-001': {}}))
        copied = sum(allocated(size, unit) for size in [*map(len, checkout({'CORE-001': {}}).values()),
                                                        len(json.dumps(source, ensure_ascii=False).encode())])
        archives = sum(allocated(tool['bytes'], unit) for tool in tools.values())
        members = sum(allocated(len(data), unit) for archive in files.values() for data in archive.values())
        opening = h - copied - archives - members
        with TemporaryDirectory() as tmp, served(pages):
            base = Path(tmp).resolve()

            def measure():  # the opening, and one unit more than the precheck counted once the archives are down
                fetched = any(base.rglob('*.download'))
                return opening + (copied + archives + unit if fetched else 0)
            _, started, outcome = drive(base, card='EXT-073', tools=tools, measure=measure,
                                        card_growth={'EXT-073': {'bytes': 1, 'from': 'a test'}})
            record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
            self.assertEqual(record.get('precheck', {}).get('status'), 'pass')
            self.assertEqual((bool(started), outcome == 0), (False, False))
            self.assertTrue(any(str(members) in p for p in record['problems']), record['problems'])
            self.assertFalse(any((base / 'runs').rglob('uv*/uv')) if (base / 'runs').exists() else False)

    def test_a_file_the_run_takes_at_another_length_than_its_launch_fixed_is_refused_before_it_is_written(self):
        # The precheck counts each file take_checkout() writes at the length the launch fixed for it: a file the run
        # would take at another length, or one the launch fixed none for, is refused before it is written, so the
        # copy never puts on the Mac a byte the precheck did not count. The record beside them is counted as written.
        files = checkout({'CORE-001': {}})
        for label, sizes in [('as the launch fixed them', {name: len(data) for name, data in files.items()}),
                             ('a byte shorter', {name: len(data) - 1 for name, data in files.items()}),
                             ('none fixed', {})]:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                source = committed(base / 'checkout', files)
                fixed = {'repo': str(base / 'checkout'), 'source': source, 'runner': '', 'sizes': sizes,
                         'zip_sha256': snapshot(source['files'])}
                if label == 'as the launch fixed them':
                    windows.take_checkout(fixed, base / 'taken')
                    self.assertEqual({str(p.relative_to(base / 'taken')): p.stat().st_size
                                      for p in (base / 'taken').rglob('*') if p.is_file()},
                                     dict(sizes, **{'.yuki-source.json': len(windows.source_record(source))}))
                    continue
                with self.assertRaisesRegex(ValueError, 'ci/checks.json'):
                    windows.take_checkout(fixed, base / 'taken')
                self.assertFalse((base / 'taken/ci/checks.json').exists(), 'nothing uncounted is written')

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
            given = {**checkout({'CORE-001': {}}, files), windows.TOOLS + '/ci/v4/budget.py': b'# the pinned tool\n',
                     **{windows.RUNNER + name: (windows.ROOT / name).read_bytes() for name in windows.RUNNER_FILES}}
            taken = {name: digest(data) for name, data in given.items()}
            sizes = {name: len(data) for name, data in given.items()}  # as the launch fixes them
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
                                'runner_sha256': digest(runner.read_bytes()), 'core': str(core), 'sizes': sizes})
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

    def test_observer_skips_a_question_removed_after_listing(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            stale, live = directory / "a.ask", directory / "b.ask"
            stale.touch()
            live.touch()
            listed = sorted(directory.glob("*.ask"))
            # The first client consumed its reply after glob returned.
            stale.unlink()
            stop = threading.Event()
            readings = iter([1234])

            def measure():
                stop.set()
                return next(readings)

            with patch.object(Path, "glob", return_value=listed):
                budget.answer_observations(directory, measure, stop)
            self.assertFalse(stale.with_suffix(".answer").exists())
            self.assertEqual(json.loads(live.with_suffix(".answer").read_bytes()), {"bytes": 1234})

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

    def test_another_repository_s_card_builds_against_debian_s_openssl_development_files_mounted_read_only(self):
        # The image carries libssl3t64, OpenSSL's shared libraries, but not libssl-dev, so openssl-sys finds no
        # OpenSSL; Docker.raw has no room for a layer that would add it. The runner unpacks Debian's own packages,
        # pinned in roots.json beside uv and Node, into the run's directory and mounts them read-only. openssl-sys
        # finds the headers at OPENSSL_INCLUDE_DIR and the libraries at OPENSSL_LIB_DIR; the C compiler finds
        # Debian's multiarch opensslconf.h and configuration.h on C_INCLUDE_PATH; and libssl-dev's libssl.so and
        # libcrypto.so lead, inside the same read-only mount, to libssl3t64's libraries, as dpkg would have
        # installed them side by side. Those three variables are all the packages add to the container's
        # environment, and uv and Node stay first on its PATH. yuki-core's cards get none of it and fetch nothing.
        names = ('OPENSSL_INCLUDE_DIR', 'OPENSSL_LIB_DIR', 'C_INCLUDE_PATH')
        lib = 'usr/lib/aarch64-linux-gnu'
        for card, with_openssl in [('EXT-001', False), ('EXT-001', True), ('CORE-001', True)]:
            with self.subTest(card=card, with_openssl=with_openssl), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, files, pages = tool_archives()
                openssl, packaged, packages = openssl_packages()
                if with_openssl:
                    tools, pages = dict(tools, **openssl), dict(pages, **packages)
                wanted = [('OPENSSL_INCLUDE_DIR', 'openssl/opensslv.h'), ('C_INCLUDE_PATH', 'openssl/opensslconf.h'),
                          ('C_INCLUDE_PATH', 'openssl/configuration.h'), ('OPENSSL_LIB_DIR', 'libssl.so'),
                          ('OPENSSL_LIB_DIR', 'libcrypto.so')]
                seen, read = [], {}

                def execute(command, **options):  # what the container reads, while the run's directory is there
                    seen.append(command)
                    env = environment(command)
                    read.update({(folder, name): opened(command, Path(env[folder]) / name)
                                 for folder, name in wanted if folder in env})
                    uv = found_on_path(command, 'uv') if 'PATH' in env else None
                    read['uv'] = uv and uv.read_bytes()
                    return subprocess.CompletedProcess(command, 0, b'', b'')

                with served(pages) as asked:
                    events, started, outcome = drive(base, card=card, tools=tools, execute=execute)
                self.assertEqual((outcome, len(started)), (0, 1))
                env = environment(seen[0])
                if card.startswith('CORE-'):
                    self.assertEqual(([name for name in names if name in env], asked), ([], []))
                    continue
                self.assertEqual(read['uv'], files['uv']['uv-aarch64-unknown-linux-gnu/uv'], 'uv is still on PATH')
                if not with_openssl:
                    self.assertEqual([name for name in names if name in env], [])
                    without = set(env)
                    continue
                self.assertEqual(set(env) - without, set(names), 'the packages add these variables and no other')
                dev, runtime = packaged['libssl-dev'], packaged['libssl3t64']
                multiarch = 'usr/include/aarch64-linux-gnu'
                for (folder, name), data in zip(wanted, [
                        dev['usr/include/openssl/opensslv.h'], dev[f'{multiarch}/openssl/opensslconf.h'],
                        dev[f'{multiarch}/openssl/configuration.h'], runtime[f'{lib}/libssl.so.3'],
                        runtime[f'{lib}/libcrypto.so.3']]):
                    found, mount = read[folder, name]
                    self.assertEqual(found, data, (folder, name))
                    self.assertIn('readonly', mount, 'the card cannot change what it builds against')
                    self.assertTrue(Path(mount['source']).is_relative_to(base / 'arm64'),
                                    'it lies in a root K16 measures')
                self.assertNotIn(TOKEN, ':'.join(env[name] for name in names), 'no variable names the lease')
                # Nothing goes into the image: the container's own filesystem is read-only, and no docker command
                # builds, commits, tags, pulls, loads or copies anything, nor makes a volume.
                self.assertIn('--read-only', seen[0])
                writes = {'build', 'commit', 'tag', 'pull', 'load', 'import', 'cp', 'volume', 'create'}
                self.assertEqual([e for e in events if e[0] == 'docker' and writes & set(e[1:3])], [])

    def test_a_debian_package_unpacks_its_files_alone_and_none_of_its_maintainer_scripts(self):
        # dpkg would unpack a package's control member and run its maintainer scripts as root. The runner is no
        # dpkg: it takes the data member out of the package's ar archive and unpacks that alone, with the filter
        # every tool's archive unpacks with. What lands in the tools' folder is each package's files and links and
        # nothing else, no control file or script of any; no script ever runs, wherever it would run, so none leaves
        # its mark, which is looked for while the folder it would write in is still there.
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            marker = base / 'a-maintainer-script-ran'
            tools, files, pages = openssl_packages(marker=marker)
            folder = base / 'arm64/runs' / TOKEN / 'tools'
            landed = []

            def execute(command, **options):
                landed.extend(str(p.relative_to(folder)) for p in folder.rglob('*') if not p.is_dir() or p.is_symlink())
                return subprocess.CompletedProcess(command, 0, b'', b'')

            with served(pages):
                _, started, outcome = drive(base, card='EXT-001', tools=tools, execute=execute)
            self.assertFalse(marker.exists(), 'no maintainer script ran')
        self.assertEqual((outcome, len(started)), (0, 1))
        expected = sorted([*files['libssl-dev'], *files['libssl3t64'], *OPENSSL_LINKS])
        self.assertEqual(len(landed), len(expected), landed)
        for path in expected:
            self.assertTrue(any(name.endswith('/' + path) for name in landed), path)
        self.assertFalse(any(Path(name).name in ('control', 'postinst') for name in landed), landed)

    def test_debian_packages_that_would_write_one_path_twice_or_through_a_link_are_refused_before_either_unpacks(self):
        # Debian's packages unpack side by side, as dpkg installs them into one root, and dpkg refuses a package that
        # would overwrite another's file. So does the runner, with paths compared as the Mac's volume compares names,
        # which ignores case: two pinned packages that carry one path, but as a folder in both, are refused once their
        # member tables are read, before anything of either unpacks, as is a member under the other's file or link,
        # which would be written through it, onto whatever it leads to. No container starts, and the record names
        # both packages.
        other = b'# define OPENSSL_VERSION 9\n'
        through = tarfile.TarInfo(f'./{LIB}/openssl/opensslv.h')  # under libssl-dev's link to its own headers
        through.size = len(other)
        link = tarfile.TarInfo(f'./{LIB}/openssl')
        link.type, link.linkname = tarfile.SYMTYPE, '../../include/openssl'
        for label, carried, extra, dev in [
                ('the same path', {f'{INCLUDE}/openssl/opensslv.h': other}, (), {}),
                ('a path that differs in case alone', {f'{INCLUDE}/openssl/OPENSSLV.H': other}, (), {}),
                ('a folder in one and a file in the other', {f'{INCLUDE}/openssl': other}, (), {}),
                ('a file under the other\'s link', {}, [(through, other)], {'extra': [(link, None)]})]:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, files, pages = openssl_packages(**dev)
                runtime = dict(files['libssl3t64'], **carried)
                repin(tools, pages, 'libssl3t64', deb(runtime, extra=extra),
                      sum(map(len, runtime.values())) + sum(info.size for info, _ in extra))
                landed = []

                def measure():  # the stage observes the host once more after it fails, before the cleanup
                    landed.extend(landed_in(base))
                    return 0

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, landed), (1, [], []))
                self.assertTrue(any('libssl-dev' in p and 'libssl3t64' in p for p in record['problems']),
                                record['problems'])

    def test_a_pin_that_would_reach_outside_its_folder_or_set_path_is_refused(self):
        # A tool's bin folder and each variable it names are paths in its own folder, as the container sees the tools:
        # one that is absolute or climbs out of it is refused, as is one with a colon, which a search path such as
        # PATH or C_INCLUDE_PATH reads as a second folder, relative to wherever the compiler or shell then works; and
        # so is a variable named PATH, which the runner itself puts together, or one two tools both name. The refusal
        # comes before anything is fetched.
        tools, _, _ = openssl_packages()
        windows.tool_pins(tools)
        for label, change in [('an absolute variable', {'env': {'OPENSSL_LIB_DIR': '/usr/lib'}}),
                              ('a variable that climbs out', {'env': {'OPENSSL_LIB_DIR': 'usr/../../x'}}),
                              ('a variable of two folders', {'env': {'C_INCLUDE_PATH': 'usr/include:compat'}}),
                              ('PATH', {'env': {'PATH': 'usr/bin'}}),
                              ('a name no shell takes', {'env': {'OPENSSL LIB': 'usr/lib'}}),
                              ('a bin folder that climbs out', {'bin': '../uv'}),
                              ('a bin folder of two folders', {'bin': 'usr/bin:bin'})]:
            with self.subTest(label):
                changed = json.loads(json.dumps(tools))
                changed['libssl-dev'].update(change)
                with self.assertRaisesRegex(ValueError, 'libssl-dev'):
                    windows.tool_pins(changed)
        twice = json.loads(json.dumps(tools))
        twice['libssl3t64']['env'] = {'OPENSSL_LIB_DIR': 'usr/lib'}
        with self.assertRaisesRegex(ValueError, 'OPENSSL_LIB_DIR'):
            windows.tool_pins(twice)

    def test_a_tool_variable_the_runner_or_the_policy_sets_is_refused_before_any_download(self):
        # The runner sets the container's environment: what the policy requires (CARGO_HOME, TMPDIR and the rest),
        # what it tells another repository's card of its source and of the yuki-core files it carries (YUKI_*), and
        # HOME, LANG and the like. A tool only adds variables of its own: one that would replace any of these, or
        # any YUKI_ variable, is refused before anything is fetched, so no card runs with a tool's path standing in
        # for its source's digest or a cache. No container starts, and the record names the tool and the variable.
        for key in ('YUKI_SOURCE_SNAPSHOT_SHA256', 'YUKI_OPENSSL', 'HOME', 'CARGO_HOME'):
            with self.subTest(key), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = openssl_packages()
                tools['libssl-dev']['env'][key] = 'usr/include'
                with served(pages) as asked:
                    _, started, outcome = drive(base, card='EXT-001', tools=tools)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, asked), (1, [], []))
                self.assertTrue(any('libssl-dev' in p and key in p for p in record['problems']), record['problems'])

    def test_a_member_named_out_of_its_folder_or_past_the_longest_path_or_linking_out_is_refused_up_front(self):
        # Each member of an archive names a path in its tool's folder. One that is absolute, or climbs with '..',
        # even to come back in, is refused once the member tables are read, before anything of any archive unpacks:
        # unpacking makes each folder above a member by its name as written, so a name that climbs out of the run's
        # root and back would leave a folder outside it, where neither K16 nor the cleanup looks. So is one that
        # makes a path longer than the volume takes (PC_PATH_MAX, 1024 bytes on the Mac), before the walk of the
        # folders above it. A link may climb, but only first, as Node's npm link does: one that leads out of its
        # folder, or climbs after it descends, which Python versions resolve differently (3.12.13 drops 'sub/..',
        # 3.12.7 keeps it for the volume to follow through whatever sub is), is refused. No container starts, and
        # nothing is made outside the tools' folder.
        back = f'x/{"../" * 6}escaped/../arm64/runs/{TOKEN}/tools/debian/f'  # out of the run's root, then back in
        climbing, absolute, long, link, turning = (tarfile.TarInfo(name) for name in (
            back, '/usr/include/openssl/evil.h', ('d' * 200 + '/') * 21 + 'f', f'./{LIB}/up', f'./{LIB}/libssl.so.1'))
        climbing.size = absolute.size = long.size = 1
        link.type, link.linkname = tarfile.SYMTYPE, '../../../..'
        turning.type, turning.linkname = tarfile.SYMTYPE, 'sub/../libssl.so.3'
        for label, member in [('a name that climbs out and back', climbing), ('an absolute name', absolute),
                              ('a name past the longest path', long), ('a link out of its folder', link),
                              ('a link that climbs after it descends', turning)]:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = openssl_packages(extra=[(member, b'f' if member.isreg() else None)])
                landed = []

                def measure():  # the stage observes the host once more after it fails, before the cleanup
                    landed.extend(landed_in(base))
                    return 0

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual([str(p.relative_to(base)) for p in base.rglob('escaped')], [])
                self.assertEqual((outcome, started, landed), (1, [], []))
                self.assertTrue(any('libssl-dev' in p for p in record['problems']), record['problems'])

    def test_a_debian_package_whose_ar_lengths_do_not_hold_is_refused_at_once_and_unpacks_nothing(self):
        # A package's ar archive gives each member's length in ASCII decimal digits. A length that is anything else,
        # a negative one, say, which would step back onto the same header for ever and hold the Mac's one slot, or
        # that with its even padding runs past the end of the file whose SHA-256 was verified, is refused before the
        # runner seeks past or reads the member. The data member is read whole or not at all: a package cut short,
        # whose data member's first part still reads as a tar, never unpacks that part. Each is refused within
        # seconds, with nothing unpacked and no container started.
        cut = openssl_packages(compression='')
        repin(cut[0], cut[2], 'libssl-dev', cut[2][cut[0]['libssl-dev']['archive']][:-1024],
              cut[0]['libssl-dev']['unpacked'])
        for label, (tools, _, pages) in [
                ('a length past the end', openssl_packages(members=lambda parts: [
                    *parts[:2], (*parts[2], len(parts[2][1]) + 100)])),
                ('a data member cut short', cut),
                ('a negative length', openssl_packages(members=lambda parts: [
                    parts[0], (*parts[1], -60), parts[2]]))]:  # last: before the fix it never returns
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                landed, done = [], []

                def measure():  # the stage observes the host once more after it fails, before the cleanup
                    landed.extend(landed_in(base))
                    return 0

                with served(pages):
                    reading = threading.Thread(target=lambda: done.append(
                        drive(base, card='EXT-001', tools=tools, measure=measure)), daemon=True)
                    reading.start()
                    reading.join(30)
                self.assertTrue(done, 'the run still reads the package after 30 seconds')
                _, started, outcome = done[0]
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, landed), (1, [], []))
                self.assertTrue(any('libssl-dev' in p for p in record['problems']), record['problems'])

    def test_a_debian_package_unpacks_its_own_data_member_alone_and_only_after_debian_binary(self):
        # dpkg reads a package's members in order: debian-binary first, whose first line is the format's version,
        # 2.x, then control.tar and the data member, named data.tar, or data.tar with a compression's suffix
        # (data.tar.lzma among them, LZMA's older format), padded with spaces in the ar header and, as GNU ar writes
        # names, ended by one '/'. The runner reads them the same way. A member whose name only begins like the data
        # member's, data.tar.bak, is passed over as the control member is, so the files the card reads are the data
        # member's. A name ended by two '/', a package whose first member is not debian-binary, or whose format is
        # another major version, a data member before the control member, or one this Python's tarfile cannot open
        # (data.tar.zst before 3.14) is refused, with nothing unpacked and no container started.
        _, files, _ = openssl_packages()
        header = files['libssl-dev'][f'{INCLUDE}/openssl/opensslv.h']
        bak = debian_tar({path: b'x' * len(data) for path, data in files['libssl-dev'].items()}, OPENSSL_LINKS)
        alone = lzma.compress(debian_tar(files['libssl-dev'], OPENSSL_LINKS, compression=''), format=lzma.FORMAT_ALONE)
        for label, members, runs in [
                ('names ended by GNU ar\'s /', lambda parts: [(name + '/', data) for name, data in parts], True),
                ('a data.tar.bak before the data member', lambda parts: [*parts[:2], ('data.tar.bak', bak), parts[2]],
                 True),
                ('a data.tar.lzma member', lambda parts: [*parts[:2], ('data.tar.lzma', alone)], True),
                ('format 2.1, with a line after', lambda parts: [('debian-binary', b'2.1\nmore\n'), *parts[1:]], True),
                ('a data member\'s name ended by two /', lambda parts: [*parts[:2], (parts[2][0] + '//', parts[2][1])],
                 False),
                ('debian-binary second', lambda parts: [parts[1], parts[0], parts[2]], False),
                ('format 3.0', lambda parts: [('debian-binary', b'3.0\n'), *parts[1:]], False),
                ('the data member before the control member', lambda parts: [parts[0], parts[2], parts[1]], False),
                ('a data.tar.zst member', lambda parts: [*parts[:2], ('data.tar.zst', parts[2][1])], False)]:
            with self.subTest(label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = openssl_packages(members=members)
                landed, read = [], []

                def measure():  # the stage observes the host once more after it fails, before the cleanup
                    landed.extend(landed_in(base))
                    return 0

                def execute(command, **options):
                    read.append(opened(command, Path(environment(command)['OPENSSL_INCLUDE_DIR'],
                                                     'openssl/opensslv.h'))[0])
                    return subprocess.CompletedProcess(command, 0, b'', b'')

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure, execute=execute)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                if runs:
                    self.assertEqual((outcome, read), (0, [header]), record['problems'])
                    continue
                self.assertEqual((outcome, started, landed), (1, [], []))
                self.assertTrue(any('libssl-dev' in p for p in record['problems']), record['problems'])

    def test_an_archive_that_carries_a_hard_link_or_a_sparse_file_is_refused_before_anything_unpacks(self):
        # A hard link has no bytes of its own, and the budget counts none for it; but where the volume cannot make
        # one, Python's tarfile writes a copy of its target instead, bytes the budget never counted. A sparse file
        # counts at its length, but tarfile writes each of its parts where its map says, which may lie past that
        # length, before it cuts the file back. No pinned archive carries either, so an archive that does, a Debian
        # package or a release's tarball, is refused once the member tables are read, before anything unpacks. No
        # container starts.
        node = 'node-v22.17.1-linux-arm64/bin/node'
        for name, carried in [('libssl-dev', 'a hard link'), ('node', 'a hard link'), ('node', 'a sparse file')]:
            with self.subTest(name=name, carried=carried), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, files, pages = tool_archives()
                if name == 'node' and carried == 'a sparse file':
                    data = files['node'][node]
                    archive = sparse_tar(node, data, len(data) + 4096)
                    repin(tools, pages, 'node', lzma.compress(archive), len(data) + 4096)
                elif name == 'node':
                    archive = io.BytesIO()
                    with tarfile.open(fileobj=archive, mode='w:xz') as bundle:
                        for path, data in files['node'].items():
                            info = tarfile.TarInfo(path)
                            info.size, info.mode = len(data), 0o755
                            bundle.addfile(info, io.BytesIO(data))
                        again = tarfile.TarInfo(node + '-again')
                        again.type, again.linkname = tarfile.LNKTYPE, node
                        bundle.addfile(again)
                    repin(tools, pages, 'node', archive.getvalue(), tools['node']['unpacked'])
                else:
                    again = tarfile.TarInfo(f'./{LIB}/libcrypto.a.again')
                    again.type, again.linkname = tarfile.LNKTYPE, f'./{LIB}/libcrypto.a'
                    packages, _, debian = openssl_packages(extra=[(again, None)])
                    tools, pages = dict(tools, **packages), dict(pages, **debian)
                landed = []

                def measure():  # the stage observes the host once more after it fails, before the cleanup
                    landed.extend(landed_in(base))
                    return 0

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, landed), (1, [], []))
                self.assertTrue(any(name in p for p in record['problems']), record['problems'])

    def test_a_link_the_volume_will_not_make_stops_the_run_rather_than_land_as_a_copy_or_not_at_all(self):
        # Where the volume refuses a symbolic link, Python's tarfile writes a copy of what it leads to, when that is
        # in the same archive, as Node's npm link is: bytes the budget never counted, and no longer the link to
        # Node's own npm. When it is not, as libssl-dev's libssl.so leads into libssl3t64, tarfile passes over the
        # link without a word, and openssl-sys would find no libssl.so. So once everything is unpacked, each link
        # must be there as a link to its own target and each file must be there at its own length; otherwise the
        # run stops before any container starts, and the record names the tool.
        for name in ('node', 'libssl-dev'):
            with self.subTest(name), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives() if name == 'node' else openssl_packages()
                with served(pages), patch('os.symlink', side_effect=PermissionError(1, 'links are refused here')):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started), (1, []))
                self.assertTrue(any(name in p for p in record['problems']), record['problems'])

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
        # A changed archive or a changed pin, Node's or a Debian package's: every archive is downloaded and checked
        # against its SHA-256 before any is opened, so no file of any is ever unpacked, uv's no more than Node's or
        # the packages', and no container starts. The record names the tool and both digests.
        names = {Path(path).name for archive in [*tool_archives()[1].values(), *openssl_packages()[1].values()]
                 for path in archive}
        for name, label in [(name, label) for name in ('node', 'libssl-dev')
                            for label in ('a tampered archive', 'another pin')]:
            with self.subTest(name=name, label=label), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives()
                packages, _, debian = openssl_packages()
                tools, pages = dict(tools, **packages), dict(pages, **debian)
                pinned = tools[name]['sha256']
                if label == 'a tampered archive':  # as long as the pinned one
                    tampered = bytearray(pages[tools[name]['archive']])
                    tampered[-1] ^= 1
                    pages[tools[name]['archive']] = bytes(tampered)
                else:
                    tools[name]['sha256'] = pinned = '0' * 64
                unpacked = []

                def measure():
                    runs = base / 'arm64/runs'
                    unpacked.extend(str(p) for p in runs.rglob('*') if p.name in names and p.is_file())
                    return 0

                with served(pages):
                    _, started, outcome = drive(base, card='EXT-001', tools=tools, measure=measure)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual((outcome, started, unpacked), (1, [], []))
                self.assertTrue(any(name in p and pinned in p for p in record['problems']), record['problems'])

    def test_a_tool_whose_files_are_not_its_pinned_bytes_is_refused_before_any_archive_unpacks(self):
        # The precheck counts each tool's unpacked files by the bytes roots.json pins: once every archive's SHA-256 is
        # checked, every archive's member table is read before any unpacks, so a pin the archive does not bear out,
        # uv's, Node's or a Debian package's data, larger or smaller, is refused with nothing of any written. A wrong
        # pin cannot shrink the plan unseen and then write past it. No container starts.
        names = {Path(path).name for archive in [*tool_archives()[1].values(), *openssl_packages()[1].values()]
                 for path in archive}
        for name, change in [('uv', 1), ('node', -1), ('node', 1), ('libssl-dev', 1), ('libssl3t64', -1)]:
            with self.subTest(name=name, change=change), TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                tools, _, pages = tool_archives()
                packages, _, debian = openssl_packages()
                tools, pages = dict(tools, **packages), dict(pages, **debian)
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
        # runs; once the run is cleaned up they are gone. A random node, or a random libcrypto.a in libssl-dev, keeps
        # the archive as large as its file. The driver runs on the Mac, never under an outer holder: the fixture's
        # host is measured where it is.
        quick = dict(POLICY, observation=dict(POLICY['observation'], interval_seconds=0.05))
        payload = os.urandom(8 << 20)
        outside = {k: v for k, v in os.environ.items() if k != budget.OBSERVER}
        for carrier in ('node', 'libssl-dev'):
            with self.subTest(carrier), TemporaryDirectory() as tmp, patch.dict(os.environ, outside, clear=True):
                base = Path(tmp).resolve()
                for root in ('mac', 'yk41', 'arm64'):
                    (base / root).mkdir()
                if carrier == 'node':
                    tools, _, pages = tool_archives(node=payload)
                else:
                    tools, _, pages = openssl_packages(crypto=payload)
                during = []

                def execute(command, **options):
                    during.append(budget.observe_host(budget.host(roots(base), 'mac', platform='linux-aarch64')))
                    return subprocess.CompletedProcess(command, 0, b'', b'')

                with served(pages):
                    _, _, outcome = drive(base, card='EXT-001', tools=tools, execute=execute, measure=None,
                                          policy=quick)
                record = json.loads((base / 'transfer/r-k16.json').read_text(encoding='utf-8'))
                self.assertEqual(outcome, 0, record['problems'])
                self.assertGreaterEqual(min(during), len(payload))
                self.assertGreaterEqual(record['peak_observed'], len(payload))
                self.assertLess(record['post_cleanup'], len(payload))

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

    def test_the_mac_pins_debian_s_libssl_dev_at_the_version_of_the_image_s_libssl3t64(self):
        # libssl-dev and libssl3t64 at the one version the image's own libssl3t64 has, so the headers are of the
        # library the binaries load and libssl-dev's links lead to the same library's bytes: arm64 packages from
        # Debian's archive (deb.debian.org's pool, or snapshot.debian.org for a version the pool dropped), each
        # pinned by the SHA-256 Debian's signed Packages index lists. Its record names the version the image's
        # libssl3t64 has, as dpkg-query reads it in the image.
        docker = json.loads((Path(windows.__file__).parent / 'v4/roots.json').read_text(encoding='utf-8'))[
            'hosts']['mac']['platforms']['linux-aarch64']['docker']
        tools = docker['tools']
        pool = re.compile(r'https://(deb\.debian\.org/debian(-security)?|snapshot\.debian\.org/archive/debian'
                          r'(-security)?/[0-9]{8}T[0-9]{6}Z)/pool/(updates/)?main/o/openssl/'
                          r'(?P<name>[a-z0-9-]+)_(?P<version>[0-9][^_/]*)_arm64\.deb')
        versions = set()
        for name in ('libssl-dev', 'libssl3t64'):
            found = pool.fullmatch(tools[name]['archive'])
            self.assertTrue(found and found['name'] == name, tools[name]['archive'])
            versions.add(found['version'])
            self.assertIn('Packages', tools[name]['from'], 'it says where Debian publishes the digest')
            self.assertNotIn('bin', tools[name])
        self.assertEqual(len(versions), 1, versions)
        self.assertIn('libssl3t64 ' + versions.pop(), tools['libssl3t64']['from'], 'it names what the image carries')
        self.assertEqual(set(tools['libssl-dev']['env']), {'OPENSSL_INCLUDE_DIR', 'OPENSSL_LIB_DIR', 'C_INCLUDE_PATH'})
        windows.tool_pins(tools)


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
                self.assertEqual(started[0]['sizes'], {name: len((windows.ROOT / name).read_bytes())
                                                       for name in windows.RUNNER_FILES}, 'the length of each file')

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
            lengths = {str(p.relative_to(into)).replace(os.sep, '/'): p.stat().st_size
                       for p in into.rglob('*') if p.is_file() and p.name != '.yuki-source.json'}
        self.assertEqual(len(started), 1, said)
        self.assertEqual(started[0]['sizes'], lengths, 'the launch fixes the length of each file the driver takes')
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
