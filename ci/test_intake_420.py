"""The 4.2 inventory must not promote historical merge evidence to a candidate pass."""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from v4 import intake_420 as intake


class Intake(unittest.TestCase):
    def test_merge_reachability_and_historical_status_are_independent(self):
        card = dict(status="merged_recheck", prior_merge={"commit": "a"*40, "pr": 158},
                    target_acceptance="pending", wave=0, deps=[], branch="new")
        for status in ("merged", "done", "pending"):
            row = intake.reconcile(card, {"status": status, "merged": status == "merged"}, True)
            self.assertEqual(row["target_acceptance"], "pending")
            self.assertEqual(row["historical_status"], status)
            self.assertTrue(row["merge_verified"])
        with self.assertRaises(ValueError):
            intake.reconcile(card, {"status":"done"}, False)

    def test_dirty_worktree_or_desktop_version_does_not_replace_main_or_candidate(self):
        snapshot = intake.identity("a"*40, "b"*40, "a"*40, True)
        self.assertEqual(snapshot["checkout_commit"], "b"*40)
        self.assertEqual(snapshot["main_commit"], "a"*40)
        self.assertIsNone(snapshot["candidate"])
        with self.assertRaises(ValueError):
            intake.identity("a"*40, "a"*40, "4.2.0", False)

    def test_missing_one_upstream_test_or_wrong_tag_is_rejected(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"a.py").write_bytes(b"x")
            digest = hashlib.sha1(b"blob 1" + bytes([0]) + b"x").hexdigest()
            tests = [{"path":"a.py", "blob":digest, "definitions":1}]
            tree = {"sha":intake.UPSTREAM, "truncated":False, "tree":[dict(type="blob",path="a.py",sha=digest)]}
            self.assertEqual(intake.verify_tests(root, tree, tests), 1)
            for bad in (dict(tree, sha="main"), dict(tree, truncated=True), dict(tree, tree=[])):
                with self.assertRaises(ValueError):
                    intake.verify_tests(root, bad, tests)
            (root/"a.py").write_text("edited")
            with self.assertRaises(ValueError):
                intake.verify_tests(root, tree, tests)
