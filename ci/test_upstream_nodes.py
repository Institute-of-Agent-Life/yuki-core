"""A T number is reported only for complete, unaltered witnesses of verified clean runs."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
from tests.harness import CaseFailure, Context
from upstream_nodes import collect, sha

ONE, TWO = "tests/a.py::test_x[1]", "tests/a.py::test_x[2]"


class UpstreamNodesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        row = {"owner": "CORE-041", "expected": "passed"}
        self.save("audit/collected-nodes.json", {"nodes": {"T0001": [sha(ONE.encode()), sha(TWO.encode())],
                                                           "T0002": [sha(b"native")]}})
        self.save("audit/source-map.json", {"items": {"T0001": row, "T0002": dict(row, native_agent="codex")}})

    def save(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def run_dir(self, card, nodes, commit="a" * 40, **change):
        proof = self.save(f"runs/{card}/upstream-nodes.json", nodes)
        manifest = {"card": card, "status": "verified", "exit_code": 0, "source": {"commit": commit, "dirty": False},
                    "assertions": [{"name": "kept", "passed": True}],
                    "artifacts": {"upstream-nodes.json": sha(proof.read_bytes())}}
        self.save(f"runs/{card}/manifest.json", {**manifest, **change})

    def collect(self):
        return collect([self.root / "runs"], self.root / "audit")

    def test_all_parameters_are_needed(self):
        self.run_dir("CORE-041", {ONE: ["kept"]})
        found = self.collect()
        self.assertEqual((found["results"], found["partial"]["T0001"]["witnessed"]), ({}, 1))
        self.run_dir("CORE-042", {TWO: ["kept"]})
        found = self.collect()
        self.assertEqual((set(found["results"]["T0001"]["variants"]), found["partial"]), ({ONE, TWO}, {}))

    def test_refusals(self):
        for name, nodes, change in [
                ("unknown node", {"tests/a.py::test_y": ["kept"]}, {}),
                ("failed assertion", {ONE: ["lost"]}, {}),
                ("empty", {ONE: []}, {}),
                ("native", {"native": ["kept"]}, {}),
                ("failed run", {ONE: ["kept"]}, {"status": "failed"}),
                ("dirty", {ONE: ["kept"]}, {"source": {"commit": "a" * 40, "dirty": True}}),
                ("altered", {ONE: ["kept"]}, {"artifacts": {"upstream-nodes.json": "0"}})]:
            with self.subTest(name):
                self.run_dir("CORE-041", nodes, **change)
                self.assertRaises(ValueError, self.collect)
        self.run_dir("CORE-041", {ONE: ["kept"]})
        self.run_dir("CORE-042", {TWO: ["kept"]}, commit="b" * 40)
        self.assertRaises(ValueError, self.collect)

    def test_a_case_witnesses_only_what_it_passed(self):
        ctx = Context(self.root, self.root, {"seed": 1, "clock": "2026-01-01T00:00:00Z"})
        ctx.check("kept", True)
        ctx.witness(ONE, "kept")
        for node, names in ((ONE, ["kept"]), (TWO, []), (TWO, ["later"])):
            self.assertRaises(CaseFailure, ctx.witness, node, *names)
        self.assertEqual(ctx.upstream, {ONE: ["kept"]})


if __name__ == "__main__":
    unittest.main()
