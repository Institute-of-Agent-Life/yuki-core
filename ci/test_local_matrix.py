import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from unittest.mock import patch

import local_matrix
from local_matrix import verify_suite
from source import digest

POLICY = {'hard_limit_bytes': 3221225472, 'warning_bytes': 2684354560}
RULES = {'policy': POLICY, 'policy_sha256': 'p' * 64, 'roots_sha256': 'r' * 64}  # the checkout's


def k16_record(stage, suite_bytes, peak=10, h=3221225472, first=10, switched=None, **bound):
    """A passing K16 stage record of a suite run, bound to that run's suite.json and the checkout's
    policy and roots; switched is the host after the stage emptied its other platforms."""
    seen = [('pre_stage', first, 0.0), ('during', peak, 1.0), ('post_stage', 10, 2.0), ('post_cleanup', 0, 3.0)]
    if switched is not None:
        seen.insert(1, ('pre_stage_after_switch', switched, 0.2))
    observations = [{'at': at, 'bytes': value, 'start': start, 'end': start + 0.1} for at, value, start in seen]
    top = max(peak, first, 10, switched or 0)
    if switched is not None:
        bound.setdefault('switch', {'windows': {'removed': 1, 'skipped': {}}})
    return {'stage': stage, 'h_bytes': h, 'warning_bytes': POLICY['warning_bytes'], 'observations': observations,
            'pre_stage': first if switched is None else switched, 'post_stage': 10, 'post_cleanup': 0,
            'work': {'start': 0.5, 'end': 1.5},
            'peak_observed': top, 'over_h': top > h, 'problems': [], 'status': 'fail' if top > h else 'pass',
            'reclaimed': False, 'exit_code': 0, 'suite_sha256': digest(suite_bytes),
            'policy_sha256': RULES['policy_sha256'], 'roots_sha256': RULES['roots_sha256'], **bound}


def twice_switched(record):
    """record with a second measurement after its switch, over the warning line, which it then states."""
    second = dict(record['observations'][1], bytes=POLICY['warning_bytes'] + 1)
    record['observations'].insert(2, second)
    return dict(record, pre_stage=second['bytes'], peak_observed=max(record['peak_observed'], second['bytes']))


def reclaimed(record, after):
    """record whose stage reclaimed right after its opening measurement, leaving the host at after."""
    at = 2 if record['observations'][1]['at'] == 'pre_stage_after_switch' else 1
    record['observations'].insert(at, {'at': 'pre_stage_after_reclaim', 'bytes': after, 'start': 0.3, 'end': 0.4})
    return dict(record, reclaim={'removed': 1}, reclaimed=True, pre_stage=after)


def measured_last(record):
    """record with its measurement after the reclaim moved to the end, after the work."""
    after = next(o for o in record['observations'] if o['at'] == 'pre_stage_after_reclaim')
    record['observations'] = [o for o in record['observations'] if o is not after] + [dict(after, start=3.5, end=3.6)]
    return record


class LocalMatrix(unittest.TestCase):
    def test_the_gate_takes_a_linux_suite_of_each_architecture_and_nothing_else(self):
        # The owner, 2026-12-07: Yuki ships in Docker, so a merge passes on Linux x86_64 (hjw) and Linux aarch64
        # (Docker on the Mac). macOS leaves the gate, as Windows did.
        class Parsed(Exception):
            pass

        def run(*platforms):
            # An empty checkout: on hjw the suite runs from a snapshot, whose .yuki-source.json the gate refuses.
            argv = ['local_matrix.py', '1', '--out', 'receipt.json', '--checkout', checkout]
            argv += [arg for platform in platforms for arg in ('--' + platform, platform)]
            with patch.object(local_matrix.sys, 'argv', argv), \
                    patch.object(local_matrix, 'source_identity', side_effect=Parsed), \
                    patch('sys.stderr'):  # argparse's usage line on a refusal
                try:
                    local_matrix.main()
                except Parsed:
                    return 'parsed'
                except SystemExit as stop:
                    return f'refused {stop.code}'
        with TemporaryDirectory() as checkout:
            self.assertEqual(run('linux-x86_64', 'linux-aarch64'), 'parsed')
            for other in ('macos', 'windows', 'linux'):
                self.assertEqual(run('linux-x86_64', 'linux-aarch64', other), 'refused 2', other)
            self.assertEqual(run('linux-x86_64'), 'refused 2')
            self.assertEqual(run('linux-aarch64'), 'refused 2')
            self.assertEqual(run('macos', 'linux'), 'refused 2')

    def test_each_linux_slot_takes_only_its_own_architecture(self):
        registry = b'{"cards":{"CORE-001":{"artifact":"proof.json"}}}'
        source = dict(commit='merge', dirty=False, tree_sha256='tree', files={'file': 'hash'})
        x86_64 = 'Linux-6.18-microsoft-standard-WSL2-x86_64-with-glibc2.39'
        aarch64 = 'Linux-6.10.14-linuxkit-aarch64-with-glibc2.41'

        def suite(root, platform, stage):
            """A one-card suite whose manifest names platform, with its K16 record of stage."""
            folder = root / 'CORE-001/ci'
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'proof.json').write_bytes(b'{}')
            manifest = dict(card='CORE-001', platform=platform, source=source, lock_sha256=digest(registry),
                            exit_code=0, status='verified', failure=None, assertions=[{'passed': True}],
                            artifacts={'proof.json': digest(b'{}')})
            (folder / 'manifest.json').write_text(json.dumps(manifest))
            (root / 'suite.json').write_text(json.dumps(dict(verified=True, registered=1, failed=[],
                not_finished=[], seconds=1, cards={'CORE-001': {
                    'exit_code': 0, 'manifest_sha256': digest((folder / 'manifest.json').read_bytes())}})))
            (root / 'k16-stage.json').write_text(json.dumps(k16_record(stage, (root / 'suite.json').read_bytes())))
            return root

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # hjw's runner names its stage linux:suite; the Docker runner names its own by its architecture.
            for slot, platform, stage in [('linux-x86_64', x86_64, 'linux:suite'),
                                          ('linux-aarch64', aarch64, 'linux-aarch64:suite')]:
                with self.subTest(slot=slot):
                    result = verify_suite(suite(root / slot, platform, stage), slot, source, registry, RULES)
                    self.assertEqual((result['platform'], result['cards']), (slot, 1))
            for slot, platform, stage in [('linux-x86_64', aarch64, 'linux:suite'),
                                          ('linux-aarch64', x86_64, 'linux-aarch64:suite'),
                                          ('linux-x86_64', 'macOS-26.1-arm64-arm-64bit-Mach-O', 'linux:suite'),
                                          ('linux-aarch64', 'macOS-26.1-arm64-arm-64bit-Mach-O', 'linux-aarch64:suite')]:
                with self.subTest(slot=slot, platform=platform), \
                        self.assertRaisesRegex(ValueError, 'wrong source or platform'):
                    verify_suite(suite(root / ('other-' + slot + platform), platform, stage), slot, source,
                                 registry, RULES)
            # Each slot's K16 record is its own runner's: hjw's stage passes in the aarch64 slot no more than
            # the Docker runner's passes in the x86_64 slot.
            for slot, platform, stage in [('linux-aarch64', aarch64, 'linux:suite'),
                                          ('linux-x86_64', x86_64, 'linux-aarch64:suite'),
                                          ('linux-aarch64', aarch64, 'mac:suite')]:
                with self.subTest(slot=slot, stage=stage), self.assertRaisesRegex(ValueError, 'K16'):
                    verify_suite(suite(root / ('stage-' + slot + stage), platform, stage), slot, source,
                                 registry, RULES)

    def test_stacked_pr_is_bound_to_the_current_base_and_merge(self):
        repo = {'full_name': local_matrix.REPO}
        pr = {'state': 'open', 'head': {'repo': repo, 'sha': 'head'},
              'base': {'repo': repo, 'ref': 'main', 'sha': 'previous-base'},
              'merge_commit_sha': 'merge'}
        def check():
            local_matrix.verify_pr(96, ['current-base', 'head'], 'merge', True)
        live = {'object': {'sha': 'current-base'}}
        with patch.object(local_matrix, 'api', side_effect=[pr, live]) as api:
            check()
            self.assertEqual([c.args[0] for c in api.call_args_list],
                             ['pulls/96', 'git/ref/heads/main'])
        for bad, ref in [
            (pr, {'object': {'sha': 'newer-base'}}),
            ({**pr, 'head': {**pr['head'], 'sha': 'new-head'}}, live),
            ({**pr, 'merge_commit_sha': 'another-merge'}, live),
            ({**pr, 'state': 'closed'}, live),
            ({**pr, 'base': {**pr['base'], 'ref': 'other'}}, live),
            ({**pr, 'base': {**pr['base'], 'repo': {'full_name': 'elsewhere'}}}, live),
            ({**pr, 'head': {**pr['head'], 'repo': {'full_name': 'elsewhere'}}}, live),
        ]:
            with self.subTest(pr=bad, ref=ref), patch.object(local_matrix, 'api',
                    side_effect=[bad, ref]), self.assertRaises(ValueError):
                check()

    def test_mismatched_evidence_is_rejected(self):
        registry = b'{"cards":{"CORE-001":{"artifact":"proof.json"}}}'
        source = dict(commit='merge', dirty=False, tree_sha256='tree', files={'file': 'hash'})
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'CORE-001/ci'
            folder.mkdir(parents=True)
            artifact = folder / 'proof.json'
            artifact.write_bytes(b'{}')
            manifest = dict(card='CORE-001', platform='Linux-6.18-microsoft-standard-WSL2-x86_64-with-glibc2.39', source=source,
                lock_sha256=digest(registry), exit_code=0, status='verified', failure=None,
                assertions=[{'passed': True}], artifacts={'proof.json': digest(b'{}')})
            (folder / 'manifest.json').write_text(json.dumps(manifest))
            (root / 'suite.json').write_text(json.dumps(dict(verified=True, registered=1, failed=[],
                not_finished=[], seconds=1, cards={'CORE-001': {
                    'exit_code': 0, 'manifest_sha256': digest((folder / 'manifest.json').read_bytes())}})))
            suite = (root / 'suite.json').read_bytes()
            stage = root / 'k16-stage.json'  # where hjw's runner puts it
            stage.write_text(json.dumps(k16_record('linux:suite', suite)))
            self.assertEqual(verify_suite(root, 'linux-x86_64', source, registry, RULES)['cards'], 1)
            # The x86_64 slot takes hjw's x86_64 suite alone.
            for other in ('Linux-6.8-aarch64-with-glibc2.39', 'Linux-6.1-armv7l-with-glibc2.36'):
                (folder / 'manifest.json').write_text(json.dumps(dict(manifest, platform=other)))
                suite_record = json.loads((root / 'suite.json').read_text())
                suite_record['cards']['CORE-001']['manifest_sha256'] = digest((folder / 'manifest.json').read_bytes())
                (root / 'suite.json').write_text(json.dumps(suite_record))
                stage.write_text(json.dumps(k16_record('linux:suite', (root / 'suite.json').read_bytes())))
                with self.subTest(platform=other), self.assertRaisesRegex(ValueError, 'wrong source or platform'):
                    verify_suite(root, 'linux-x86_64', source, registry, RULES)
            (folder / 'manifest.json').write_text(json.dumps(manifest))
            suite_record['cards']['CORE-001']['manifest_sha256'] = digest((folder / 'manifest.json').read_bytes())
            (root / 'suite.json').write_text(json.dumps(suite_record))
            suite = (root / 'suite.json').read_bytes()
            stage.write_text(json.dumps(k16_record('linux:suite', suite)))
            self.assertEqual(verify_suite(root, 'linux-x86_64', source, registry, RULES)['cards'], 1)
            for platform, expected in [('linux-aarch64', source), ('linux-x86_64', dict(source, commit='other'))]:
                with self.assertRaises(ValueError):
                    verify_suite(root, platform, expected, registry, RULES)
            for label, record in [('another platform', k16_record('windows:suite', suite)),
                                  ('another run', k16_record('linux:suite', suite + b' ')),
                                  ('another H', k16_record('linux:suite', suite, h=4 * 2 ** 30)),
                                  ('over H', k16_record('linux:suite', suite, peak=3221225473)),
                                  ('another policy', k16_record('linux:suite', suite, policy_sha256='x' * 64)),
                                  ('other roots', k16_record('linux:suite', suite, roots_sha256='x' * 64)),
                                  ('no reclaim over W', k16_record('linux:suite', suite, first=2684354561)),
                                  ('no reclaim over W after the switch',
                                   k16_record('linux:suite', suite, first=10, switched=2684354561)),
                                  ('a switch that emptied without the host measured after it',
                                   k16_record('linux:suite', suite, switch={'windows': {'removed': 1, 'skipped': {}}})),
                                  ('a measurement after a switch that never ran',
                                   k16_record('linux:suite', suite, switched=10, switch={})),
                                  ('two measurements after the switch, the last over W',
                                   twice_switched(k16_record('linux:suite', suite, switched=10))),
                                  ('a reclaim stated over W without its result or the host measured after it',
                                   k16_record('linux:suite', suite, first=2684354561, reclaimed=True)),
                                  ('a reclaim measured only after the work began',
                                   measured_last(reclaimed(k16_record('linux:suite', suite, first=2684354561), 10)))]:
                stage.write_text(json.dumps(record))
                with self.subTest(label=label), self.assertRaisesRegex(ValueError, 'K16'):
                    verify_suite(root, 'linux-x86_64', source, registry, RULES)
            # The stage reclaims only above the warning line, so a start exactly on it needs none.
            stage.write_text(json.dumps(k16_record('linux:suite', suite, first=POLICY['warning_bytes'])))
            self.assertEqual(verify_suite(root, 'linux-x86_64', source, registry, RULES)['cards'], 1)
            # A stage that began over the warning line reclaims first, and measures the host right after.
            stage.write_text(json.dumps(reclaimed(k16_record('linux:suite', suite, first=2900000000), 10)))
            self.assertEqual(verify_suite(root, 'linux-x86_64', source, registry, RULES)['cards'], 1)
            # The platform switch empties the host's other platform first; the own reclaim follows what is left.
            stage.write_text(json.dumps(k16_record('linux:suite', suite, first=2900000000, switched=10)))
            self.assertEqual(verify_suite(root, 'linux-x86_64', source, registry, RULES)['cards'], 1)
            stage.write_text(json.dumps(k16_record('linux:suite', suite)))
            (folder / 'manifest.json').write_text(json.dumps(dict(manifest, assertions=[{'passed': True}] * 2)))
            with self.assertRaises(ValueError):  # a manifest the suite did not record
                verify_suite(root, 'linux-x86_64', source, registry, RULES)
            (folder / 'manifest.json').write_text(json.dumps(manifest))
            artifact.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                verify_suite(root, 'linux-x86_64', source, registry, RULES)
