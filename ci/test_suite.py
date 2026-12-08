"""A failed or omitted card cannot turn a bounded parallel suite green, and the unit tests the suite runs first pass
wherever it runs."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
import uuid

import suite
from test_budget import MAC_HOME

CI = Path(__file__).resolve().parent
sys.path.insert(0, str(CI / 'v4'))
import budget  # noqa: E402

# The unit tests as ci/suite.py discovers and runs them, before any card.
DISCOVER = ('import sys, unittest\n'
            'tests = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test_*.py")\n'
            'sys.exit(0 if unittest.TextTestRunner().run(tests).wasSuccessful() else 1)\n')


class Scheduling(unittest.TestCase):
    def test_coverage_failure_and_capacity(self):
        cards = {f'CORE-{n:03}': {} for n in range(1, 8)}
        for failing in (False, True):
            with self.subTest(failing=failing), TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'ci').mkdir()
                (root / 'ci/checks.json').write_text(json.dumps({'cards': cards}))
                first = threading.Barrier(2, timeout=5)
                called = []
                def check(args, prepared):
                    self.assertIsNone(prepared)
                    if args.card in ('CORE-001', 'CORE-002'):
                        first.wait()
                    called.append(args.card)
                    return int(failing and args.card == 'CORE-001')
                with patch.object(suite, 'ROOT', root), patch.object(suite, 'run_card', check):
                    code = suite.run(root / 'out')
                summary = json.loads((root / 'out/suite.json').read_text())
                self.assertEqual(len(called), len(set(called)))
                self.assertEqual(summary['verified'], not failing)
                self.assertEqual(set(called) | set(summary['not_finished']), set(cards))
                if failing:
                    self.assertNotEqual(code, 0)
                    self.assertEqual(summary['failed'], ['CORE-001'])
                else:
                    self.assertEqual(code, 0)
                    self.assertEqual(set(called), set(cards))


class OneBuilder(unittest.TestCase):
    def test_in_the_mac_s_docker_the_cards_that_build_run_one_at_a_time_even_under_a_lease(self):
        # Every card of the arm64 suite shares one container's tmpfs, and two cards that built together held both
        # cards' temporaries at once (ci-arm64 g-diag-2). Elsewhere under a lease two still run together.
        cards = {f'CORE-{n:03}': {'builds': n <= 4} for n in range(1, 7)}
        for one_builder in (True, False):
            with self.subTest(one_builder=one_builder), TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {'YUKI_V4_LEASE': 'l' * 32}):
                root = Path(tmp)
                (root / 'ci').mkdir()
                (root / 'ci/checks.json').write_text(json.dumps({'cards': cards}))
                lock, running, together = threading.Lock(), set(), []

                def check(args, prepared):
                    with lock:
                        running.add(args.card)
                        together.append(frozenset(running))
                    threading.Event().wait(0.05)
                    with lock:
                        running.discard(args.card)
                    return 0
                with patch.object(suite, 'ROOT', root), patch.object(suite, 'run_card', check):
                    self.assertEqual(suite.run(root / 'out', one_builder=one_builder), 0)
                building = [s for s in together if len(s) > 1 and any(cards[c]['builds'] for c in s)]
                if one_builder:
                    self.assertEqual(building, [])
                    self.assertIn(2, [len(s) for s in together], 'the cards that do not build still run two at once')
                else:
                    self.assertTrue(building, 'under a lease two cards that build run together, as before')


class WhatACardBuildsForItself(unittest.TestCase):
    CARDS = {'CORE-001': {'builds': True, 'rust': True, 'footprint': True}, 'CORE-002': {'builds': True},
             'CORE-003': {'builds': True, 'rust': True}, 'CORE-004': {'builds': False}}
    TRIPLE = 'aarch64-unknown-linux-gnu'

    def suite(self, one_builder=True, lease='l' * 32, explicit=False, failing=()):
        """ci/suite.py run over CARDS with the shared target in a temporary folder, where the anchor CORE-001
        prepares the ci and release profiles, under TRIPLE too with explicit, and each other card builds a probe in
        debug/<card>, under TRIPLE too with explicit; each of failing exits 1. Returns what the target held as each
        card started, what it holds once the suite ends, and what the suite printed."""
        layers = [self.TRIPLE + '/', ''] if explicit else ['']
        with TemporaryDirectory() as tmp:
            root, target = Path(tmp).resolve() / 'repo', Path(tmp).resolve() / 'cargo-target'  # no link above it
            (root / 'ci').mkdir(parents=True)
            (root / 'ci/checks.json').write_text(json.dumps({'cards': self.CARDS}))
            seen, printed = {}, []

            def files():
                return sorted(str(p.relative_to(target)) for p in target.rglob('*') if p.is_file())

            def check(args, prepared):
                seen[args.card] = files()
                if args.card == 'CORE-001':  # the anchor prepares the shared build under its key
                    for built in ('ci/deps/libyuki.rlib', 'ci/yuki-core', 'release/yuki-core'):
                        for layer in layers:
                            (target / layer / built).parent.mkdir(parents=True, exist_ok=True)
                            (target / layer / built).write_bytes(b'b')
                    args.out.mkdir(parents=True)
                    (args.out / 'manifest.json').write_text(json.dumps({
                        'status': 'verified', 'card': 'CORE-001',
                        'build_key': {'target': {'triple': self.TRIPLE, 'explicit': explicit}}}))
                else:
                    for layer in layers:
                        (target / layer / 'debug' / args.card).mkdir(parents=True)
                        (target / layer / 'debug' / args.card / 'probe').write_bytes(b'p')
                return int(args.card in failing)
            environment = {'CARGO_TARGET_DIR': str(target)} | ({'YUKI_V4_LEASE': lease} if lease else {})
            clean = {k: v for k, v in os.environ.items() if k not in ('YUKI_V4_LEASE', 'CARGO_TARGET_DIR')}
            with patch.dict(os.environ, clean | environment, clear=True), patch.object(suite, 'ROOT', root), \
                    patch.object(suite, 'run_card', check), \
                    patch('builtins.print', lambda *args, **kwargs: printed.append(' '.join(map(str, args)))):
                code = suite.run(root / 'out', one_builder=one_builder)
            self.assertEqual(code, int(bool(failing)))
            return seen, files(), printed

    def test_in_the_arm64_suite_a_card_s_own_build_leaves_the_shared_target_before_the_next_card_starts(self):
        # CORE-074 builds the Rust SDK's probes into the shared target, 111 MB that stayed to the end of suite-165;
        # each later card that built for itself would have added its own on top. Under the suite's lease, with the
        # cards that build one at a time, a card starts on the prepared build alone. Where two cards may build at
        # once, or each takes the slot itself, the suite empties nothing.
        for one_builder, lease, shed in [(True, 'l' * 32, True), (False, 'l' * 32, False), (True, None, False)]:
            with self.subTest(one_builder=one_builder, lease=bool(lease)):
                seen, left, _ = self.suite(one_builder, lease)
                prepared = ['ci/deps/libyuki.rlib', 'ci/yuki-core', 'release/yuki-core']
                if shed:
                    self.assertEqual(seen, {'CORE-001': [], 'CORE-002': prepared, 'CORE-003': prepared,
                                            'CORE-004': prepared})
                else:
                    self.assertIn('debug/CORE-002/probe', seen['CORE-004'] if one_builder else left)

    def test_with_an_explicit_target_a_card_s_own_build_leaves_both_layers_and_the_prepared_profiles_stay(self):
        # Astra (ci-headroom r1, B6): with an explicit target, cargo builds the host's layer and <triple>/'s; the
        # cleanup kept the whole <triple> folder, so a card's own debug folder under it stayed to the end of the suite.
        seen, _, _ = self.suite(explicit=True)
        prepared = sorted(layer + built for layer in (self.TRIPLE + '/', '')
                          for built in ('ci/deps/libyuki.rlib', 'ci/yuki-core', 'release/yuki-core'))
        self.assertEqual(seen, {'CORE-001': [], 'CORE-002': prepared, 'CORE-003': prepared, 'CORE-004': prepared})

    def test_a_card_that_failed_leaves_the_shared_target_as_it_is_and_says_so(self):
        # Astra (ci-headroom r1, B5): a card that timed out, or lost the lease, may have left a cargo still writing in
        # the shared target. The suite empties nothing after a card that exited other than 0, and its log says so.
        seen, left, printed = self.suite(failing=('CORE-002',))
        self.assertIn('debug/CORE-002/probe', left, 'what the failed card built stays')
        said = [line for line in printed if 'CORE-002' in line and 'shared target' in line]
        self.assertEqual(len(said), 1, printed)


class UnderAnOuterHolder(unittest.TestCase):
    def test_the_unit_tests_pass_where_an_outer_holder_measures_the_host(self):
        # In the Mac's linux-aarch64 container the suite runs them first with what its holder outside hands down:
        # the Mac's host name, the directory where that holder answers for the host, the slot's lease, and the Mac's
        # home, here one as long, whatever this machine's is. Each test's fixture is measured where it is, never by
        # that holder, which answers here for another host.
        if os.environ.get(budget.OBSERVER):
            self.skipTest('this run is already the suite\'s discovery under an outer holder')
        with TemporaryDirectory() as tmp:
            stop = threading.Event()
            holder = threading.Thread(target=budget.answer_observations, args=(Path(tmp), lambda: 37, stop),
                                      daemon=True)
            holder.start()
            try:
                env = dict(os.environ, YUKI_V4_HOST='mac', YUKI_V4_OBSERVER=tmp, YUKI_V4_LEASE=uuid.uuid4().hex,
                           HOME=MAC_HOME)
                ran = subprocess.run([sys.executable, '-B', '-c', DISCOVER, str(CI)], env=env, capture_output=True,
                                     text=True, timeout=600)
            finally:
                stop.set()
                holder.join()
        self.assertEqual(ran.returncode, 0, ran.stderr[-3000:])
