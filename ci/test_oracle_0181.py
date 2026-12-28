"""Failure cases for the 4.2.0 reference inventory, separate from the 0171 fixtures."""
import copy
import unittest

from v4 import oracle_0181 as oracle


class Oracle0181(unittest.TestCase):
    def setUp(self):
        self.lock = oracle.read_lock()

    def test_complete_chain_follows_parents_not_arithmetic(self):
        chain = self.lock["chain"]
        self.assertEqual(oracle.lineage(chain)[-1], "0181")
        for child, parent in (("0066", "0064"), ("0126", "0124"), ("0147", "0145")):
            self.assertEqual(chain[child]["parent"], parent)
        for action in ("omit", "cycle", "branch", "unknown", "root"):
            damaged = copy.deepcopy(chain)
            if action == "omit":
                del damaged["0160"]
            else:
                damaged["0172"]["parent"] = dict(cycle="0173", branch="0170", unknown="9999", root=None)[action]
            with self.assertRaises(ValueError):
                oracle.lineage(damaged)

    def test_script_inputs_are_data_and_not_executed(self):
        script = b'revision: str = "0181"\ndown_revision = "0180"\nraise SystemExit()'
        self.assertEqual(oracle.revisions(script), ("0181", "0180"))
        for malformed in (script + b'\nrevision = "0001"', b'revision = "0181"', script.replace(b'"0180"', b'["0179","0180"]')):
            with self.assertRaises(ValueError):
                oracle.revisions(malformed)

    def test_drift_in_a_historical_or_new_script_cannot_change_the_lock(self):
        for version in ("0048", "0157", "0171", "0172", "0181"):
            changed = copy.deepcopy(self.lock)
            changed["chain"][version]["sha256"] = "0" * 64
            with self.assertRaises(ValueError):
                oracle.check(changed)

    def test_truncated_compare_wrong_contract_or_false_recording_cannot_pass(self):
        for key, value in (("client_revision", 15), ("connector_protocol", 4),
                           ("tool_names", ["execute_code"]), ("provider_recordings", "passed")):
            broken = copy.deepcopy(self.lock)
            broken["features"][key] = value
            with self.assertRaises(ValueError):
                oracle.check(broken)
        broken = copy.deepcopy(self.lock)
        broken["coverage"]["path_changes"]["modified"] = 300
        with self.assertRaises(ValueError):
            oracle.check(broken)
