"""What varies from run to run, a revision's digit count or how often a wait polls, cannot change what a run
must pass under ci/assertions.json."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

import assertions

ROOT = Path(__file__).resolve().parents[1]
NAME = 'command operator control write plugin.approve {"plugin_id": "aux", "expected_revision": %d} succeeds'
POLLED = 'command operator memory vector-status succeeds'


class Normalized(unittest.TestCase):
    def test_win_scratch_root_is_one_placeholder_and_preserves_the_rejected_path(self):
        suffix = "/media/outside/private"
        original = assertions.normalized("reject /tmp/yc-abcdef" + suffix)
        observed = assertions.normalized("reject /tmp/yuki/tmp/yc-i1b9smsu" + suffix)
        self.assertEqual(observed, original)
        self.assertEqual(observed, "reject <tmp>" + suffix)
        self.assertNotEqual(observed, assertions.normalized("reject /tmp/yuki/tmp/yc-abcdef/media/allowed"))

    def test_a_revision_counts_by_one_name_whatever_its_length(self):
        # A hashed revision runs from 1 to 2**52. The #161 gate's CORE-050 run printed 15 digits where the runs
        # behind its entry printed 16, and a 9-digit one would still have named the approval apart.
        for name in (NAME, NAME.replace('expected_revision', 'revision')):
            names = {assertions.normalized(name % value) for value in (7, 999999999, 990682720291186, 2 ** 52)}
            self.assertEqual(len(names), 1, names)

    def test_a_short_number_outside_a_revision_keeps_its_value(self):
        for name in ('invalid-18 ../outside/private', 'owner listening 3', '{"count": 999999999}', '{"revision_count": 5}'):
            self.assertEqual(assertions.normalized(name), name)

    def test_a_long_hex_identifier_and_a_long_number_share_a_placeholder(self):
        # A hex identifier can be all digits, and a number can be long enough to read as hex.
        self.assertEqual(assertions.normalized('id 0123456789abcdef0123'), assertions.normalized('id 01234567890123456789'))
        self.assertEqual(assertions.normalized('id 1234567890'), assertions.normalized('id 0123456789abcdef'))

    def test_the_registry_holds_only_normalized_names(self):
        registry = json.loads((ROOT / 'ci/assertions.json').read_text(encoding='utf-8'))
        names = [name for entry in registry['platforms'].values() for counts in entry.values() for name in counts]
        names += [name for counts in registry['cards'].values() for name in counts]
        self.assertTrue(names)
        self.assertEqual([name for name in names if assertions.normalized(name) != name], [])

    def test_each_of_core_026s_withdrawals_counts_under_its_own_name(self):
        # Two scenarios withdraw a fact by requests that differ only in their revision, which now normalizes, so
        # under one name a run that withdrew the first fact twice and never the second would answer for both.
        from check import unanswered
        registry = json.loads((ROOT / 'ci/assertions.json').read_text(encoding='utf-8'))
        entries = registry['platforms']['CORE-026']
        self.assertTrue(entries)
        for platform, counts in entries.items():  # each platform's entry, whichever runs derived them
            first, second = (next((name for name in counts if f' memory edit <uuid> <uuid> {key} {{' in name), key)
                             for key in ('withdraw', 'withdraw-after-metadata'))
            self.assertEqual([counts.get(first), counts.get(second)], [1, 1], platform)
            run = [{'name': name, 'passed': True} for name, count in counts.items() for _ in range(count) if name != second]
            self.assertTrue(unanswered(counts, run + [{'name': first, 'passed': True}]), platform)

    def test_the_registry_holds_no_retired_placeholder(self):
        # <hex> and <number> are now <id>. A name still holding either passes the test above, yet no run matches it.
        text = (ROOT / 'ci/assertions.json').read_text(encoding='utf-8')
        self.assertEqual([placeholder for placeholder in ('<hex>', '<number>') if placeholder in text], [])


class Platforms(unittest.TestCase):
    """Linux is keyed by architecture: the Mac's Docker aarch64, which the merge gate requires, and hjw's x86_64,
    kept as an ungated platform, answer for different entries."""

    def test_a_run_is_keyed_by_the_platform_its_manifest_names(self):
        for text, key in [('Linux-6.6.87.2-microsoft-standard-WSL2-x86_64-with-glibc2.39', 'linux-x86_64'),
                          ('Linux-6.10.14-linuxkit-aarch64-with-glibc2.41', 'linux-aarch64'),
                          ('Linux-6.8-aarch64', 'linux-aarch64'),
                          ('macOS-26.1-arm64-arm-64bit-Mach-O', 'macos'),  # a Mac dev run answers for macos
                          ('Windows-11-10.0.26100-SP0', 'windows'),
                          ('Linux-6.1-armv7l-with-glibc2.36', None), ('', None)]:
            self.assertEqual(assertions.platform_of({'platform': text}), key, text)

    def test_the_registry_keys_linux_by_architecture(self):
        registry = json.loads((ROOT / 'ci/assertions.json').read_text(encoding='utf-8'))
        keys = {platform for section in ('platforms', 'derived_from') for entry in registry[section].values()
                for platform in entry}
        self.assertLessEqual(keys, {'linux-x86_64', 'linux-aarch64', 'macos', 'windows'})


class Rename(unittest.TestCase):
    """The rename that keys hjw's existing Linux entries by their architecture moves each entry whole."""

    REGISTRY = {'format_version': 2, 'about': 'fixture',
                'cards': {'CORE-001': {'a': 1}, 'CORE-002': {'b': 2}},
                'platforms': {'CORE-001': {'linux': {'a': 1, 'x': 3}, 'macos': {'a': 2}, 'windows': {'a': 1}},
                              'CORE-002': {'macos': {'b': 2}}},
                'derived_from': {'CORE-001': {'linux': [{'run': 'suite-l/CORE-001/ci/manifest.json', 'commit': 'c',
                                                         'manifest_sha256': 'm', 'case_sha256': 's'}],
                                              'macos': [{'run': 'm'}], 'windows': [{'run': 'w'}]},
                                 'CORE-002': {'macos': [{'run': 'm2'}]}}}

    def write(self, folder, registry):
        path = Path(folder) / 'assertions.json'
        path.write_text(json.dumps(registry, indent=1) + '\n', encoding='utf-8')
        return path

    def test_every_linux_entry_moves_with_its_sources_and_nothing_else_changes(self):
        with TemporaryDirectory() as folder:
            path = self.write(folder, self.REGISTRY)
            assertions.rename('linux', 'linux-x86_64', path)
            after, before = json.loads(path.read_text(encoding='utf-8')), self.REGISTRY
            self.assertEqual(after['platforms']['CORE-001'], {'linux-x86_64': before['platforms']['CORE-001']['linux'],
                                                              'macos': {'a': 2}, 'windows': {'a': 1}})
            self.assertEqual(after['derived_from']['CORE-001'], {
                'linux-x86_64': before['derived_from']['CORE-001']['linux'],
                'macos': [{'run': 'm'}], 'windows': [{'run': 'w'}]})
            self.assertEqual(list(after['platforms']['CORE-001']), ['linux-x86_64', 'macos', 'windows'])
            for key in ('format_version', 'about', 'cards'):
                self.assertEqual(after[key], before[key])
            for section in ('platforms', 'derived_from'):
                self.assertEqual(after[section]['CORE-002'], before[section]['CORE-002'])
            written = path.read_bytes()
            assertions.rename('linux', 'linux-x86_64', path)  # once main brings more entries, it runs again
            self.assertEqual(path.read_bytes(), written)

    def test_a_card_holding_both_names_is_refused_and_nothing_is_written(self):
        both = json.loads(json.dumps(self.REGISTRY))
        both['platforms']['CORE-001']['linux-x86_64'] = {'a': 1}
        both['derived_from']['CORE-001']['linux-x86_64'] = [{'run': 'x'}]
        with TemporaryDirectory() as folder:
            path = self.write(folder, both)
            written = path.read_bytes()
            with self.assertRaises(SystemExit):
                assertions.rename('linux', 'linux-x86_64', path)
            self.assertEqual(path.read_bytes(), written)


class Waiting(unittest.TestCase):
    """A case waits for a condition by polling it as often as the run needs, so only the poll that finds it
    holding may record: what the earlier polls ran would count a different number of times in every run."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from tests.harness import CaseFailure, Context
        from tests.harness.compact import Owner
        self.failure = CaseFailure
        self.ctx = Context(ROOT, None, {'seed': 0, 'clock': None})
        self.owner = Owner.__new__(Owner)  # until needs only the owner's context, not a running owner
        self.owner.ctx = self.ctx

    def wait(self, polls, during=lambda: None):
        """Wait with compact's Owner for a status that holds at its polls-th poll, each poll recording the
        command it ran and calling during(); what the run recorded."""
        left = iter(range(polls, 0, -1))

        def status():
            self.ctx.check(POLLED, True)
            during()
            return next(left) == 1
        self.owner.until(status)
        return self.ctx.assertions

    def test_a_wait_records_its_polled_command_once_however_often_it_polls(self):
        first = list(self.wait(1))
        self.ctx.assertions.clear()
        self.assertEqual(self.wait(4), first)
        self.assertEqual(first, [{'name': POLLED, 'passed': True}])

    def test_what_another_thread_records_during_a_poll_counts(self):
        def elsewhere():
            worker = threading.Thread(target=self.ctx.check, args=('command run by a pool succeeds', True))
            worker.start()
            worker.join()
        names = [a['name'] for a in self.wait(3, elsewhere)]
        self.assertEqual(names.count('command run by a pool succeeds'), 3)
        self.assertEqual(names.count(POLLED), 1)

    def test_a_check_that_fails_during_a_poll_records(self):
        def failing():
            self.ctx.check('a check during the poll', False)
        with self.assertRaises(self.failure):
            self.wait(2, failing)
        self.assertIn({'name': 'a check during the poll', 'passed': False}, self.ctx.assertions)


if __name__ == '__main__':
    unittest.main()
