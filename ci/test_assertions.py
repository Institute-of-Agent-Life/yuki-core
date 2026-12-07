"""What varies from run to run, a revision's digit count or how often a wait polls, cannot change what a run
must pass under ci/assertions.json."""
import json
from pathlib import Path
import sys
import threading
import unittest

import assertions

ROOT = Path(__file__).resolve().parents[1]
NAME = 'command operator control write plugin.approve {"plugin_id": "aux", "expected_revision": %d} succeeds'
POLLED = 'command operator memory vector-status succeeds'


class Normalized(unittest.TestCase):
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
        self.assertEqual(sorted(entries), ['linux', 'macos'])  # the owner dropped Windows on 2026-12-07
        for platform, counts in entries.items():
            first, second = (next((name for name in counts if f' memory edit <uuid> <uuid> {key} {{' in name), key)
                             for key in ('withdraw', 'withdraw-after-metadata'))
            self.assertEqual([counts.get(first), counts.get(second)], [1, 1], platform)
            run = [{'name': name, 'passed': True} for name, count in counts.items() for _ in range(count) if name != second]
            self.assertTrue(unanswered(counts, run + [{'name': first, 'passed': True}]), platform)

    def test_the_registry_holds_no_retired_placeholder(self):
        # <hex> and <number> are now <id>. A name still holding either passes the test above, yet no run matches it.
        text = (ROOT / 'ci/assertions.json').read_text(encoding='utf-8')
        self.assertEqual([placeholder for placeholder in ('<hex>', '<number>') if placeholder in text], [])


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
