"""A run-varying number counts under one name whatever its digit count."""
import json
from pathlib import Path
import unittest

import assertions

ROOT = Path(__file__).resolve().parents[1]
NAME = 'command operator control write plugin.approve {"plugin_id": "aux", "expected_revision": %d} succeeds'


class Normalized(unittest.TestCase):
    def test_a_revision_counts_by_one_name_whatever_its_digits(self):
        # The #161 gate's CORE-050 run printed a 15-digit revision where the runs behind its entry printed 16.
        names = {assertions.normalized(NAME % value) for value in (990682720291186, 1990682720291186, 2 ** 53 - 1)}
        self.assertEqual(len(names), 1, names)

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


if __name__ == '__main__':
    unittest.main()
