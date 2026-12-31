"""A T number is reported only when every node of it has its own passing assertions."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
from source import digest
from tests.harness import CaseFailure, Context
from upstream_nodes import collect, reference, select

ONE, TWO = "tests/a.py::test_x[1]", "tests/a.py::test_x[2]"


def row(*nodes, **change):
    return {"owner": "CORE-041", "expected": "passed", "minimum_variants": 1,
            "reference_nodes": [digest(n.encode()) for n in nodes], **change}


class UpstreamNodesTest(unittest.TestCase):
    def setUp(self):
        self.tests = select({"T0001": [ONE, TWO], "T0002": ["native"]},
                            {"T0001": row(ONE), "T0002": row("native", native_agent="codex")})

    def collect(self, *nodes):
        return collect(self.tests, [(f"{n}.json", "0", found) for n, found in enumerate(nodes)])

    def test_every_platform_node_is_needed(self):
        self.assertEqual(self.collect(), ({}, {"T0001": dict(owner="CORE-041", witnessed=0, required=2)}))
        self.assertEqual(self.collect({ONE: ["a"]})[1]["T0001"]["witnessed"], 1)
        results, unfinished = self.collect({ONE: ["a"]}, {TWO: ["b"]})
        self.assertEqual((set(results["T0001"]["variants"]), unfinished), ({ONE, TWO}, {}))

    def test_parameters_need_their_own_assertions(self):
        self.assertEqual(self.collect({ONE: ["a"], TWO: ["a"]})[1]["T0001"]["witnessed"], 1)
        self.assertEqual(self.collect({ONE: ["a", "b"], TWO: ["b", "a"]})[1]["T0001"]["witnessed"], 1)
        # Another card's proof of the first parameter must not take the only proof of the second.
        shared, own = ("0.json", "0", {ONE: ["a"], TWO: ["a"]}), ("1.json", "1", {ONE: ["b"]})
        for order in ([shared, own], [own, shared]):
            results, unfinished = collect(self.tests, order)
            self.assertEqual({n: v["file"] for n, v in results["T0001"]["variants"].items()}, {ONE: "1.json", TWO: "0.json"})
            self.assertEqual(unfinished, {})

    def test_refusals(self):
        for name, nodes in (("unknown", {"tests/a.py::test_y": ["a"]}), ("native", {"native": ["a"]}),
                            ("empty", {ONE: []}), ("twice", {ONE: ["a", "a"]})):
            with self.subTest(name):
                self.assertRaises(ValueError, self.collect, nodes)
        for change in ({"minimum_variants": 3}, {"reference_nodes": [digest(b"other")]}):
            self.assertRaises(ValueError, select, {"T0001": [ONE, TWO]}, {"T0001": row(ONE, **change)})
        self.assertRaises(ValueError, reference, b"{}", b"{}")

    def test_a_case_witnesses_only_what_it_passed(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Context(Path(folder), Path(folder), {"seed": 1, "clock": "2026-01-01T00:00:00Z"})
        ctx.check("kept", True)
        ctx.witness(ONE, "kept")
        for node, names in ((ONE, ["kept"]), (TWO, []), (TWO, ["later"]), (TWO, ["kept", "kept"])):
            self.assertRaises(CaseFailure, ctx.witness, node, *names)
        self.assertRaises(CaseFailure, ctx.check, "kept", False)
        self.assertRaises(CaseFailure, ctx.witness, TWO, "kept")
        self.assertEqual(ctx.upstream, {ONE: ["kept"]})


if __name__ == "__main__":
    unittest.main()
