from pathlib import Path
import unittest

from v4 import intake_main as intake


class MainIntake(unittest.TestCase):
    def test_only_complete_main_refs_of_the_right_repository(self):
        refs = {key: (value, intake.REF) for key, value in intake.PINS.items()}
        intake.verify_refs(refs)
        for key, (oid, ref) in refs.items():
            for replacement in ((oid, "refs/heads/local"), (oid, "refs/tags/v4.2.0"),
                                (oid[:12], ref), (intake.PINS["EXT" if key != "EXT" else "CORE"], ref)):
                with self.subTest(repo=key, replacement=replacement), self.assertRaises(ValueError):
                    intake.verify_refs(dict(refs, **{key: replacement}))
            with self.assertRaises(ValueError):
                intake.verify_refs({k: v for k, v in refs.items() if k != key})

    def test_missing_or_modified_intake_data(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for content in (None, b"wrong"):
                if content:
                    (root / "SHA256SUMS.txt").write_bytes(content)
                with self.assertRaises(ValueError):
                    intake.verify_book(root)

    def test_active_snapshot(self):
        intake.verify_book(intake.BOOK)
