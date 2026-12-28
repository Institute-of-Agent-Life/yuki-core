"""Check the main taskbook and, optionally, the immutable upstream Git objects."""
import argparse
import ast
import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from inventory import read, required
import runtime_paths
import runtime_follow
import source_review

ROOT = Path(__file__).resolve().parents[1]
TARGET = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
OLD = "9abc77ad5269ed2bb5a2bb41790bd749acef9252"


def verify(value, message):
    if not value:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check_source(repo, source, tests, delta):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])
    verify(git("rev-parse", TARGET + "^{tree}").decode().strip() == source["git_tree"], "tree")

    def blobs(commit):
        records = git("ls-tree", "-rz", commit).decode().rstrip("\0").split("\0")
        return {r.split("\t", 1)[1]: r.split("\t", 1)[0].split()[-1] for r in records}

    tree = blobs(TARGET)
    before = blobs(OLD)
    verify(tree == source["files"], "tracked paths")
    verify(git("rev-list", "--first-parent", "--reverse", OLD + ".." + TARGET).decode().splitlines()
           == [p["head"] for p in delta["first_parent"]], "merge order")
    last = OLD
    for pr in delta["first_parent"]:
        verify(last == pr["previous"], "first parent chain")
        verify(set(git("rev-list", last + ".." + pr["head"]).decode().splitlines()) == set(pr["commits"]),
               "commit range " + str(pr["pr"]))
        last = pr["head"]
    changes = {tuple(line.split("\t")) for line in
               git("-c", "core.quotepath=false", "diff", "-M", "--name-status", OLD, TARGET).decode().splitlines()}
    for r in delta["paths"]:
        verify(r["before"] == before.get(r["previous"]) and r["after"] == tree.get(r["file"]), "changed blob")
        paths = list(dict.fromkeys(filter(None, (r["previous"], r["file"]))))
        changes.remove((r["change"], *paths))
    verify(not changes, "unlisted changes")

    def objects(paths):
        keys = [tree[k] for k in paths]
        batch = subprocess.check_output(["git", "-C", str(repo), "cat-file", "--batch"],
                                    input=("\n".join(keys) + "\n").encode())
        pos = 0
        for path in paths:
            end = batch.index(b"\n", pos)
            oid, kind, size = batch[pos:end].split()
            verify(oid.decode() == tree[path] and kind == b"blob", path)
            pos = end + 1
            yield path, batch[pos:pos + int(size)]
            pos += int(size) + 1

    rows = {(t["file"], t["test"]): t for t in tests["rows"]}
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for path, data in objects(sorted(f for f in tree if re.search(r"(^|/)(test_[^/]+|[^/]+_test)\.py$", f))):
        lines = data.splitlines(keepends=True)
        module = ast.parse(data)
        groups = [("", module.body)] + [(x.name + ".", x.body) for x in module.body
                                        if isinstance(x, ast.ClassDef) and x.name.startswith("Test")]
        for prefix, nodes in groups:
            for fn in nodes:
                if not isinstance(fn, functions) or not fn.name.startswith("test_"):
                    continue
                r = rows.pop((path, prefix + fn.name))
                start = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
                check_lines = sorted(n.lineno for n in ast.walk(fn) if isinstance(n, ast.Assert) or
                                     isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and
                                     (n.func.attr in {"fail", "warns", "raises"} or n.func.attr.startswith("assert")))
                verify(r["span"] == [start, fn.end_lineno] and
                       sha(b"".join(lines[start - 1:fn.end_lineno])) == r["body"] and
                       r["decorators"] == [ast.unparse(d) for d in fn.decorator_list] and
                       r["assertions"] == check_lines, r["id"])
    verify(not rows, "missing source tests")
    nodes = {v["path"]: v for v in read("alembic-chain").values()}
    verify(set(nodes) == {f for f in tree if f.startswith("migrations/versions/") and f.endswith(".py")}, "migrations")
    for path, data in objects(sorted(nodes)):
        r = nodes[path]
        verify(sha(data) == r["sha256"], path)
        for n in ast.parse(data).body:
            if isinstance(n, (ast.Assign, ast.AnnAssign)):
                var = getattr(n.target if isinstance(n, ast.AnnAssign) else n.targets[0], "id", "")
                if var in ("revision", "down_revision"):
                    verify(ast.literal_eval(n.value) == r[var], path)
    runtime_paths.check(objects)
    runtime_follow.check(objects)
    source_review.check(objects)
    print("OK · upstream Git objects · commit ranges, file changes, test ASTs and migrations")


def check_files():
    manifest = json.loads((ROOT / "DELIVERY-MANIFEST.json").read_text(encoding="utf-8"))
    verify(manifest["upstream_commit"] == TARGET, "manifest SHA")
    verify(manifest["requirements"] == read("source-map")["count"] == 7912, "manifest count")
    current = {p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*") if p.is_file()
               and not p.name.startswith("._") and "__pycache__" not in p.parts}
    inventory = {e["path"] for e in manifest["files"]}
    verify(current == inventory | {"DELIVERY-MANIFEST.json", "SHA256SUMS.txt"}, "file list")
    for f in manifest["files"]:
        data = (ROOT / f["path"]).read_bytes()
        verify(len(data) == f["bytes"] and sha(data) == f["sha256"], f["path"])
    sums = (ROOT / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
    verify(set(sums) == {sha((ROOT / p).read_bytes()) + "  " + p for p in current - {"SHA256SUMS.txt"}}, "SHA256SUMS")
    markdown = [p for p in ROOT.glob("*.md") if not p.name.startswith("._")] + [ROOT / "audit/README.md", ROOT / "audit/runtime-397.md", ROOT / "audit/runtime-36.md", ROOT / "audit/source-review.md"]
    texts = {p.resolve(): p.read_text(encoding="utf-8") for p in markdown}
    for page in markdown:
        raw = texts[page.resolve()]
        for ref in re.findall(r"\]\(([^)\n]+)\)", raw):
            if ref.startswith("https://"):
                continue
            fname, _, anchor = ref.partition("#")
            to = page.parent / fname if fname else page
            verify(to.is_file(), (page, ref))
            if anchor and to.suffix == ".md":
                verify(f'id="{anchor}"' in texts[to.resolve()], ref)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, help="Yuki Git clone containing the comparison range")
    opts = parser.parse_args()
    check_files()
    cards, tests, delta = read("execution-cards"), read("upstream-tests"), read("upstream-diff")
    source, dag = read("upstream-sources"), read("dependency-waves")
    basis = read("implementation-baseline")
    verify(source["commit"] == tests["commit"] == basis["upstream"] == delta["current"] == TARGET, "baseline")
    verify(basis["project_hard_limit_bytes"] == 60_000_000_000 and
           basis["slot_hard_limit_bytes"] == 3 * 1024**3 and basis["slot_warning_bytes"] == 2684354560 and
           basis["remote_ci"] == "authorized_with_budget_guard" and
           basis["max_observation_interval_seconds"] == 5, "budget")
    verify(len(cards) == 90 and len(dag["waves"]) == 18 and sum(map(len, dag["edges"].values())) == 208, "DAG")
    seen = set()
    for n, wave in enumerate(dag["waves"]):
        verify(set(wave) == {k for k in cards if k not in seen and set(dag["edges"][k]) <= seen}, "wave order")
        for k in wave:
            c = cards[k]
            verify(c["deps"] == dag["edges"][k] and c["wave"] == n and c["source"] in source["files"]
                   and c["status"] == c["target_acceptance"] == "pending" and c["upstream"] == TARGET
                   and c["implementation_sha"] == basis["implementation"][k.split("-")[0]], k)
        seen.update(wave)
    verify(seen == cards.keys(), "all cards")
    markdown = "\n".join(p.read_text(encoding="utf-8") for p in ROOT.glob("*提交級任務書*.md")
                         if not p.name.startswith("._"))
    verify(Counter(re.findall(r"^## ((?:CORE|EXT|DESK)-\d+)\s", markdown, re.M)) == Counter(list(cards)), "heading")
    verify("api_revision=21" in markdown and not re.search(
        r"api_revision=(?:19|20)\b|新的27工具|工具 41|API 9\.0|extraction-v8|connector-01011|client-rev19", markdown),
           "retired requirement in an active card")
    cases = {e["id"]: e for e in read("e2e-matrix")}
    pub = read("public-coverage")
    matrix = (ROOT / "跨倉驗收與功能反查-main.md").read_text(encoding="utf-8")
    order = (ROOT / "任務順序與續作判定-main.md").read_text(encoding="utf-8")
    totals = re.findall(r"^\| \[((?:CORE|EXT|DESK)-\d{3})\].* \| (\d+) \|$", order, re.M)
    verify(len(totals) == len(cards) and dict(totals) == {
        key: str(len(card["test_definitions"])) for key, card in cards.items()
    }, "primary test counts")
    for key, case in cases.items():
        block = matrix.partition("### " + key + "　")[2].partition("\n### ")[0]
        verify("**主責**　" + case["lead"] in block, "case lead " + key)
    for flow in pub["flows"]:
        line = matrix.partition("| " + flow["id"] + " |")[2].partition("\n")[0]
        verify(f'| {flow["lead"]} · {flow["primary_case"]} |' in line, "flow lead " + flow["id"])
    verify(all(case["assertions"] in matrix and case["failure_timing"] in matrix for case in cases.values())
           and all(flow["check"] in matrix for flow in pub["flows"]), "case text")
    verify(len(cases) == 86 and len(pub["flows"]) == 51 and set(cases) ==
           {key for f in pub["flows"] for key in f["cases"]}, "function/acceptance coverage")
    verify(len(pub["tools"]) == 29 and len(pub["config"]) == 148 and len(pub["handbook"]) == 79, "inventory")
    verify(len(pub["sdk"]) == 271 and "admission.signal.register" not in pub["permissions"], "SDK")
    for k, c in cards.items():
        block = markdown.split("## " + k + "　", 1)[1].split("入口　", 1)[0]
        verify(all(rule in block for rule in c["regression"]), "regression " + k)
        verify(c["runtime_definitions"] == [r["id"] for r in tests["rows"]
                                           if r["owner"] == k and "trace_prior" in r], "runtime " + k)
        verify(c["impl"] in markdown and c["failure_acceptance"] in markdown and
               c["test_definitions"] == [r["id"] for r in tests["rows"] if r["owner"] == k] and
               c["scenarios"] == [x for x, e in cases.items() if k in e["cards"]] and c["scenarios"] and
               c["flows"] == [f["id"] for f in pub["flows"] if k in f["cards"]] and c["flows"], "card " + k)
    rows = {r["id"]: r for r in tests["rows"]}
    removed = tests["removed"]
    verify(len(rows) == len(tests["rows"]) == 4787 and len({r["file"] for r in rows.values()}) == 925, "test count")
    verify(Counter(r["change"] for r in rows.values()) == Counter(same=4227, modified=143, added=417), "test delta")
    verify(len(removed) == 115 and not rows.keys() & removed.keys() and
           rows.keys() | removed.keys() == {f"T{n:04d}" for n in range(1, 4903)}, "historical IDs")
    verify(rows["T2970"]["retired_parameter_indices"] == [10, 12], "mixed cases")
    lookup = (ROOT / "測試逐條對照-main.html").read_text(encoding="utf-8")
    data = json.loads(lookup.split('<script id="tests" type="application/json">')[1].split("</script>")[0])
    verify(len(data) == 4902 and {r["id"] for r in data} == rows.keys() | removed.keys(), "HTML coverage")
    follow = read("runtime-36")["groups"]
    for r in data:
        if r["id"] in follow:
            verify(r["follow_count"] == r["trace_count"] and r["condition"] == follow[r["id"]]["condition"],
                   "HTML follow-up " + r["id"])
        else:
            verify("follow_count" not in r, r["id"])
        t = rows.get(r["id"]) or removed[r["id"]]
        verify(all(t[k] == r[k] for k in ("test", "file", "span", "owner")), r["id"])
        verify(all(t.get(k) == r.get(k) for k in ("native_agent", "fixture_expanded", "collected_count")),
               "HTML collection " + r["id"])
        case = t["case"] if r["id"] in rows else "、".join(t["review_cases"])
        verify(r.get("reference_status") == t.get("reference_status") and
               r.get("trace_prior") == t.get("trace_prior") and r.get("case") == case, r["id"])
    history = read("trace-transition")["entries"]
    verify(Counter(v["status"] for v in history.values()) == Counter(same=381, modified=13, absent=3), "old traces")
    verify(all(v["status"] == rows.get(k, {}).get("change", "absent") for k, v in history.items()), "trace delta")
    nodes = read("alembic-chain")
    key = "0187"
    while key:
        key = nodes.pop(key)["down_revision"]
    verify(not nodes and len(read("migration-map")) == 31, "alembic parents")
    api = read("api-operations")
    verify(Counter(r["api"] for r in api["operations"]) == Counter(client=76, admin=55)
           and len(api["additional_surfaces"]) == 6 and sum(r["added"] for r in api["operations"]) == 6, "API")
    verify(all(r["source"].split("#")[0] in source["files"] for r in api["operations"] + api["additional_surfaces"])
           and all(r["source"] in source["files"] for r in pub["flows"]), "source reference")
    verify(len(delta["first_parent"]) == 25 and len(delta["paths"]) == 706 and
           len({v for r in delta["first_parent"] for v in r["commits"]}) == 88 and
           all(r["cards"] and set(r["cards"]) <= cards.keys() for r in delta["paths"]), "comparison")
    index = read("source-map")
    verify(required() == index["items"] and index["count"] == len(index["items"]), "result index")
    for name, v in index["items"].items():
        if v["case"]:
            verify(v["owner"] in cases[v["case"]]["cards"], name)
    if opts.source:
        check_source(opts.source, source, tests, delta)
    else:
        runtime_paths.check()
        runtime_follow.check()
        source_review.check()
    print(f"OK · main {TARGET[:12]} · 90 cards · 86 cases · 4787 definitions · {index['count']} static items")


if __name__ == "__main__":
    main()
