"""A T number is reported only when every node of it has its own passing assertions."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
from source import digest
from tests.harness import CaseFailure, Context
from upstream_nodes import UPSTREAM, chat, collect, reference, select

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

    def test_the_scenes_with_both_repositories_count_for_their_own_commit(self):
        source = {"commit": "c", "files": {"ci/w17_chat.py": "d"}}
        summary = dict(upstream=UPSTREAM, candidate=dict(CORE="c", EXT="e", DESK="k"), driver_sha256="d", failures={},
                       upstream_nodes={ONE: dict(scene="first", fetched=1), TWO: dict(scene="second")})
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "chat-summary.json"

            def read(**change):
                file.write_text(json.dumps(summary | change))
                return chat(Path(folder), source)

            candidate, proof = read()
            self.assertEqual(candidate, summary["candidate"])
            results, unfinished = collect(self.tests, [proof])
            self.assertEqual(unfinished, {})
            self.assertEqual(results["T0001"]["variants"][ONE], dict(
                status="passed", file=Path(folder).name + "/chat-summary.json", sha256=digest(file.read_bytes()),
                assertions=["first"]))
            # One scene is no proof of two parameters.
            _, proof = read(upstream_nodes={ONE: dict(scene="first"), TWO: dict(scene="first")})
            self.assertEqual(collect(self.tests, [proof])[1]["T0001"]["witnessed"], 1)
            for change in (dict(upstream="other"), dict(candidate=dict(CORE="b")), dict(driver_sha256="b"),
                           dict(failures={"stickers": {}}), dict(upstream_nodes={ONE: dict(scene=None)})):
                with self.subTest(change):
                    self.assertRaises(ValueError, read, **change)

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
