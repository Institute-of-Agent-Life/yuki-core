"""ci/v4/docker/image.py, which makes the image the Mac's linux-aarch64 platform runs in: it leaves Docker's
other records alone, and marks the image accepted only once it answers as the runner needs."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('linux_arm64_image', HERE / 'v4/docker/image.py')
image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(image)

RECIPE = (HERE / 'v4/docker/linux-arm64.Dockerfile').read_bytes()
TAG = image.image_tag(RECIPE)
PINNED = re.search(rb'^FROM \S+@(sha256:[0-9a-f]{64})', RECIPE, re.M).group(1).decode()
STEP = 'mount / from exec /bin/sh -c ' + re.sub(r'\\\n', '', RECIPE.decode()).split('\nRUN ', 1)[1].split('\n', 1)[0]
INFO = {'Id': 'sha256:' + '1' * 64, 'Os': 'linux', 'Architecture': 'arm64', 'Config': {'User': 'ci', 'Volumes': None}}


class Daemon:
    """Docker as image.py asks it, with the builder's cache records by ID and the image the build makes.
    During the build another project's build adds records too, and with peer another checkout's build adds one
    BuildKit describes as this recipe's RUN step: it changed only the FROM line. tested lists the ID of each image a
    container ran; with moves, the tag names that image once the first container ran."""

    def __init__(self, made=INFO, answers=None, moves=None, fails=False, peer=False):
        self.made, self.images, self.calls, self.tested, self.moves, self.fails = made, {}, [], [], moves, fails
        self.peer = peer
        self.answers = answers or {command: start + 'x' for command, start in image.ANSWERS.items()}
        self.records = {'before': 'mount / from exec /bin/sh -c ' + 'make'}  # there before the build: never pruned

    def build(self, command, *rest, **options):
        if command[:2] != ['docker', 'build']:
            return subprocess.run(command, *rest, **options)
        self.calls.append(tuple(command[1:3]))
        self.records.update({
            'base': f'pulled from docker.io/library/python:3.12-slim-trixie@{PINNED}',
            'dockerfile': 'local source for dockerfile',  # every build makes one: which build's, nobody can say
            'theirs': 'mount / from exec /bin/sh -c npm ci',
            'their-base': 'pulled from docker.io/library/node:22@sha256:' + 'e' * 64,
            # another project pulling the same public base: the same description under its own ID
            'their-same-base': f'pulled from docker.io/library/python:3.12-slim-trixie@{PINNED}'})
        if self.peer:
            self.records['peer'] = STEP
        if self.fails:  # before its own step ran
            return subprocess.CompletedProcess(command, 1)
        self.records['step'] = STEP
        self.images[TAG] = self.made
        return subprocess.CompletedProcess(command, 0)

    def __call__(self, *args, check=True, timeout=None):
        self.calls.append(args)
        if args[:2] == ('buildx', 'du'):
            return ''.join(json.dumps({'ID': key, 'Description': text}) + '\n' for key, text in self.records.items())
        if args[:2] == ('buildx', 'prune'):
            self.records.pop(args[-1].removeprefix('id='), None)
            return ''
        if args[0] == 'run':
            named = args[args.index('sh') - 1]
            self.tested.append(self.images[named]['Id'] if named in self.images else named)
            if self.moves:
                self.images[TAG] = self.moves
            return ''.join(f'== {command}\n{said}\n' for command, said in self.answers.items())
        if args[:2] == ('image', 'inspect'):
            info = self.images[args[-1]]
            return info['Id'] + '\n' if '--format' in args else json.dumps([info])
        if args[:2] == ('image', 'ls'):
            if '--quiet' in args:
                return ''.join(self.images[t]['Id'] + '\n' for t in self.images if t == args[-1])
            if '{{json .}}' in args:
                return json.dumps({'ID': self.images[args[-1]]['Id'][7:19], 'Size': '2.4GB'}) + '\n'
            return ''.join(f"{info['Id'][7:19]} {t}\n" for t, info in self.images.items())
        raise AssertionError(args)


def make(base, daemon, accepted='linux-arm64-image.json'):
    """image.py's main() against daemon, the Mac's roots under base, its acceptance record at accepted below base.
    Returns its exit code or the message it exited with, and the acceptance record it left (None: none)."""
    base = base.resolve()  # as {workspace} is: reached without links
    accepted = base / accepted
    roots = json.loads((HERE / 'v4/roots.json').read_text(encoding='utf-8'))
    sealed = roots['hosts']['mac']['platforms']['linux-aarch64']['docker']
    sealed.update(raw=str(base / 'Docker.raw'), accepted=str(accepted))
    (base / 'roots.json').write_text(json.dumps(roots), encoding='utf-8')
    with patch.dict(os.environ, {'YUKI_V4_ROOTS_PATH': str(base / 'roots.json')}), \
            patch.object(image, 'docker', daemon), patch.object(image, 'docker_disk', lambda settings: {}), \
            patch.object(image.subprocess, 'run', daemon.build), patch('sys.argv', ['image.py']), \
            contextlib.redirect_stdout(io.StringIO()):
        try:
            outcome = image.main()
        except SystemExit as exit:
            outcome = exit.code
    return outcome, json.loads(accepted.read_text(encoding='utf-8')) if accepted.exists() else None


class Image(unittest.TestCase):
    def test_the_build_prunes_only_the_cache_records_of_its_own_steps(self):
        # A base image's pull record can be another project's, which pulled the same digest: it stays.
        for fails in (False, True):
            with self.subTest('the build fails before its own step' if fails else 'the build passes'), \
                    TemporaryDirectory() as tmp:
                daemon = Daemon(fails=fails)
                outcome, _ = make(Path(tmp), daemon)
                self.assertEqual(outcome != 0, fails)
                pruned = sorted(call[-1].removeprefix('id=') for call in daemon.calls if call[:2] == ('buildx', 'prune'))
                self.assertEqual(pruned, [] if fails else ['step'])
                self.assertEqual(sorted(daemon.records),
                                 ['base', 'before', 'dockerfile', 'their-base', 'their-same-base', 'theirs'])

    def test_a_failed_build_prunes_nothing_though_another_build_made_a_record_like_its_own_step(self):
        # This build failed before its own step ran, so a record described as that step is another build's.
        with TemporaryDirectory() as tmp:
            daemon = Daemon(fails=True, peer=True)
            outcome, accepted = make(Path(tmp), daemon)
        self.assertNotEqual(outcome, 0)
        self.assertIsNone(accepted)
        self.assertEqual([call for call in daemon.calls if call[:2] == ('buildx', 'prune')], [])
        self.assertIn('peer', daemon.records)

    def test_only_an_image_that_answers_for_its_platform_is_accepted(self):
        cases = {'answering': Daemon(),
                 'for another platform': Daemon(made=dict(INFO, Architecture='amd64')),
                 'declaring a volume': Daemon(made=dict(INFO, Config={'User': 'ci', 'Volumes': {'/cache': {}}})),
                 'without its toolchain': Daemon(answers={command: '' for command in image.ANSWERS})}
        for label, daemon in cases.items():
            with TemporaryDirectory() as tmp:
                base = Path(tmp)
                (base / 'linux-arm64-image.json').write_text('{"image": "an earlier one"}', encoding='utf-8')
                outcome, accepted = make(base, daemon)
            with self.subTest(label, part='acceptance'):
                if label == 'answering':
                    self.assertEqual(outcome, 0)
                    self.assertEqual(accepted, {'image': TAG, 'id': INFO['Id'],
                                                'recipe_sha256': image.digest(RECIPE)})
                else:
                    self.assertNotEqual(outcome, 0)
                    self.assertIsNone(accepted, 'an image that fails is never accepted, nor an earlier one kept')
            with self.subTest(label, part='self-test'):
                runs = [call for call in daemon.calls if call[0] == 'run']
                if label in ('for another platform', 'declaring a volume'):
                    self.assertEqual(runs, [], 'what docker image inspect refuses never runs')
                    continue
                self.assertEqual([call[call.index('--platform') + 1] for call in runs if '--platform' in call],
                                 ['linux/arm64'], runs)
                self.assertIn(INFO['Id'], runs[0], 'the self-test names the image by its ID, which no tag moves')

    def test_the_image_accepted_is_the_one_inspected_and_self_tested(self):
        # The tag can move between two docker commands: another build or a docker tag points it elsewhere.
        moved = dict(INFO, Id='sha256:' + '2' * 64)
        with TemporaryDirectory() as tmp:
            daemon = Daemon(moves=moved)
            outcome, accepted = make(Path(tmp), daemon)
        self.assertEqual(outcome, 0)
        self.assertEqual(daemon.tested, [INFO['Id']])
        self.assertEqual((accepted or {}).get('id'), INFO['Id'], 'what was accepted is what ran')


    def test_a_fresh_workspace_accepts_its_first_image(self):
        # No {workspace}/.yuki-v41/mac yet: the record's folder is made, without links, before anything else.
        with TemporaryDirectory() as tmp:
            outcome, accepted = make(Path(tmp), Daemon(), accepted='.yuki-v41/mac/linux-arm64-image.json')
        self.assertEqual(outcome, 0)
        self.assertEqual((accepted or {}).get('id'), INFO['Id'])

    def test_a_record_folder_reached_through_a_link_is_refused_before_anything_is_built(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / 'elsewhere').mkdir()
            os.symlink(base / 'elsewhere', base / 'linked', target_is_directory=True)
            daemon = Daemon()
            outcome, _ = make(base, daemon, accepted='linked/linux-arm64-image.json')
            self.assertNotEqual(outcome, 0)
            self.assertEqual(os.listdir(base / 'elsewhere'), [])
        self.assertEqual([call for call in daemon.calls if call[0] in ('build', 'run')], [])


if __name__ == '__main__':
    unittest.main()
