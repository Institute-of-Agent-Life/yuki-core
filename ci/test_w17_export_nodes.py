"""Exercise the W17 adapter with the suite verifier boundary isolated."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import w17_export_nodes as adapter
from source import digest


class ExportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.object(adapter.nodes, "ROOT", self.root))
        self.suite = self.root / "runs/core"
        self.folder = self.suite / "CORE-041/ci"
        self.folder.mkdir(parents=True)
        self.chat = self.root / "runs/chat"
        self.chat.mkdir()
        self.candidate = dict(CORE="a"*40, EXT="b"*40, DESK="c"*40)
        self.collection = self.root / "collection.json"
        self.collection.write_bytes(b"inventory")
        (self.suite / "suite.json").write_bytes(b"suite")
        seen = json.dumps({"one": ["first"]}).encode()
        (self.folder / "upstream-nodes.json").write_bytes(seen)
        manifest = json.dumps(dict(artifacts={"upstream-nodes.json": digest(seen)},
                                   assertions=[dict(name="first", passed=True)])).encode()
        (self.folder / "manifest.json").write_bytes(manifest)
        source = dict(commit=self.candidate["CORE"], dirty=False, files={"ci/w17_chat.py": "driver"})
        verified = dict(suite_sha256=digest(b"suite"), manifest_sha256={"CORE-041": digest(manifest)})
        self.enterContext(patch.object(adapter, "source_identity", return_value=source))
        self.enterContext(patch.object(adapter, "rules_of", return_value=({}, {})))
        self.verify = self.enterContext(patch.object(adapter, "verify_suite", return_value=verified))
        self.enterContext(patch.object(adapter.nodes, "COLLECTION", digest(b"inventory")))
        tests = {"T0001": (dict(owner="CORE-041"), ["one", "two"])}
        self.enterContext(patch.object(adapter.nodes, "reference", return_value=tests))

    def run_export(self, **change):
        return adapter.export(self.root, self.suite, self.collection, self.candidate, **change)

    def write_chat(self, **change):
        summary = dict(upstream=adapter.nodes.UPSTREAM, candidate=dict(self.candidate, **change),
                       driver_sha256="driver", failures={}, upstream_nodes={"two": dict(scene="second")})
        (self.chat / "chat-summary.json").write_text(json.dumps(summary), encoding="utf-8")

    def test_partial_then_complete(self):
        partial = self.run_export()
        self.assertEqual(partial["results"], {})
        self.assertEqual(partial["open"]["T0001"]["witnessed"], 1)
        self.write_chat()
        row = self.run_export(chat=self.chat)["results"]["T0001"]
        self.assertEqual(row["candidate"], self.candidate)
        self.assertEqual(set(row["variants"]), {"one", "two"})
        for proof in [row, *row["variants"].values()]:
            self.assertFalse(Path(proof["file"]).is_absolute())
            self.assertEqual(digest((self.root / proof["file"]).read_bytes()), proof["sha256"])

    def test_other_candidates(self):
        for repo in ("EXT", "DESK"):
            self.write_chat(**{repo: "d"*40})
            with self.assertRaisesRegex(ValueError, "different candidate"):
                self.run_export(chat=self.chat)
        self.candidate["CORE"] = "d"*40
        with self.assertRaisesRegex(ValueError, "wrong Core"):
            self.run_export()

    def test_guest_source_is_not_a_checkout(self):
        (self.root / ".yuki-source.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "needs a checkout"):
            self.run_export()

    def test_incomplete_suite(self):
        self.verify.side_effect = ValueError("incomplete suite")
        with self.assertRaisesRegex(ValueError, "incomplete suite"):
            self.run_export()

    def test_changed_witness(self):
        (self.folder / "upstream-nodes.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "witness changed"):
            self.run_export()

    def test_outside_index(self):
        with self.assertRaisesRegex(ValueError, "outside evidence"):
            adapter.receipt(self.suite, self.collection, digest(b"inventory"))


if __name__ == "__main__":
    unittest.main()
