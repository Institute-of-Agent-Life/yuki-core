"""Read and verify the frozen Yuki main reference. Does not execute the upstream or a candidate."""
import argparse
import ast
import base64
import gzip
import hashlib
import json
import types
from collections import Counter, defaultdict
from pathlib import Path

from inventory import read

HERE = Path(__file__).resolve().parent
PHASES = ("setup", "call", "teardown")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def inflate(value):
    return json.loads(gzip.decompress(base64.b64decode(value, validate=True)))


def tables(raw):
    return [None, *inflate(raw["symbols"])], [None, *inflate(raw["stacks"])]


def product(path):
    return path.startswith(("src/", "migrations/", "packages/yuki-agent-connector/src/", "scripts/")) or (
        path.startswith(("examples/", "plugins/")) and "/tests/" not in path)


def indices(row, values):
    result = []
    used = set()
    for text in row["decorators"]:
        call = ast.parse(text, mode="eval").body
        if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "parametrize":
            names = ast.literal_eval(call.args[0])
            if isinstance(names, str):
                names = [v.strip() for v in names.split(",") if v.strip()]
            indices = {values[n] for n in names}
            require(len(indices) == 1, row["id"])
            used.update(names)
            result.append(str(indices.pop() + 1))
    require(used == values.keys(), row["id"])
    return ",".join(result)


def coordinates(row, variant, axes):
    """Keep the pytest indices and recover independent axes from the collected node ID."""
    test = row["id"]
    if test not in axes:
        return indices(row, variant["indices"])
    dims = axes[test]
    names = [ast.literal_eval(ast.parse(d, mode="eval").body.args[0]) for d in row["decorators"]]
    require(names == list(dims) and len(names) == 2, test)
    require(variant["indices"] == dict.fromkeys(names, variant["ordinal"] - 1), test)
    values = variant["parameters"]
    require(values.keys() == dims.keys(), test)
    # These four stacked decorators generate IDs in reverse order.
    node = row["file"] + "::" + row["test"] + f'[{values[names[1]]}-{values[names[0]]}]'
    require(hashlib.sha256(node.encode()).hexdigest() == variant["node_digest"], test + " parameter values")
    return ",".join(str(dims[n].index(values[n]) + 1) for n in names)


def observe(streams, symbols, stacks, row):
    counts = [0, 0, 0]
    children = starts = resources = incomplete = 0
    entry = False
    touched = set()
    active = set()
    for stream in streams:
        sub = bool(stream["process"])
        starts += len(stream["launches"])
        resources += len(stream["resources"])
        incomplete += int(not stream["complete"])
        for phase, part in enumerate(stream["parts"]):
            counts[phase] += len(part)
            if sub:
                children += len(part)
            locs = set(part)
            touched.update(locs)
            if sub or phase == 1:
                active.update(locs)
            if not sub and phase == 1:
                entry = any(symbols[stacks[n][1]][::2] == [row["file"], row["test"]] for n in locs)
    leaves = {stacks[n][1] for n in active}
    points = {n for n in leaves if product(symbols[n][0])}
    return dict(phases=counts, child_events=children, child_segments=len(streams)-1, open_ends=incomplete,
                starts=starts, resources=resources, unique_stacks=len(touched), production_sites=len(points),
                test_entered=entry), points


def check_source(objects, symbols, stacks):
    # Compare qualified names and initial lines to objects compiled in memory. Never import the checkout.
    by_path = defaultdict(set)
    for path, line, name in symbols[1:]:
        by_path[path].add((line, name))
    max_line = defaultdict(int)
    for parent, _, caller, _ in stacks[1:]:
        if parent:
            path = symbols[stacks[parent][1]][0]
            max_line[path] = max(max_line[path], caller)

    def walk(code):
        yield code.co_firstlineno, code.co_qualname
        for value in code.co_consts:
            if isinstance(value, types.CodeType):
                yield from walk(value)

    for path, data in objects(sorted(by_path)):
        missing = by_path[path].difference(walk(compile(data, path, "exec", dont_inherit=True)))
        require(not missing, (path, sorted(missing)[:4]))
        require(max_line[path] <= len(data.splitlines()), "caller range " + path)
    print(f"OK · {len(by_path)} upstream code files · {len(symbols)-1} symbols")


def check(objects=None):
    raw, report = read("runtime-paths"), read("runtime-397")
    rows = {r["id"]: r for r in read("upstream-tests")["rows"]}
    current = report["items"]
    axes = read("runtime-36")["axis_order"]
    require(set(axes) == {"T2003", "T2940", "T3801", "T4051"}, "two-axis tests")
    pending = {"T0144", "T0344"}
    source = read("upstream-sources")
    transition = read("trace-transition")["entries"]
    require(report["commit"] == raw["commit"] == source["commit"], "upstream commit")
    require(len(current) == 400 and raw["runs"].keys() == current.keys() - pending, "400 current targets")
    mapped = [t for prior, v in transition.items() for t in v["current_ids"]]
    require(len(transition) == 397 and Counter(mapped) == Counter(list(current)), "397→400")
    syms, stacks = tables(raw)
    require(all(s[0] in source["files"] and s[1] >= 1 for s in syms[1:]), "symbol file")
    for i, (parent, name, line, gap) in enumerate(stacks[1:], 1):
        require(0 <= parent < i and 0 < name < len(syms) and line >= 0 and gap >= 0, i)
    if objects:
        check_source(objects, syms, stacks)
    cards = read("execution-cards")
    guide = (HERE / "runtime-397.md").read_text(encoding="utf-8")
    vocabulary, changes = inflate(report["compared_names"])
    require(changes.keys() == raw["runs"].keys(), "comparison IDs")
    nodes, used = set(), set()
    total = passed = entries = 0
    exits = report["exit_recheck"]["nodes"]
    require(set(exits) == {"T0546-1", "T1661-1", "T1661-2", "T4527-1", "T4527-2", "T4527-3"},
            "process termination recheck")
    for t, item in current.items():
        row = rows[t]
        old = item["previous"]
        ref = transition[old]
        require(t in ref["current_ids"] and item["source"] == "{}#L{}-L{}".format(row["file"], *row["span"])
                and row["body"] == item["body"] and row["case"] == item["case"] and row["owner"] == item["owner"]
                and t in cards[row["owner"]]["runtime_definitions"] and f'id="{t.lower()}"' in guide, t)
        require(ref["current_variants"] == sum(len(current[k]["variants"]) for k in ref["current_ids"])
                and ref["current_owners"] == sorted({current[k]["owner"] for k in ref["current_ids"]}), t)
        status = "pending_native" if t in pending else "reference_passed"
        require(status == item["status"] == row["reference_status"] == ref["current_trace"]
                and old == row["trace_prior"], t)
        variants = item["variants"]
        total += len(variants)
        streams = inflate(raw["runs"][t]) if t not in pending else []
        require(len(variants) > 0 and (len(variants) == len(streams) if t not in pending else
                (len(variants) == 1 and item.get("source_chain") and "pytest" not in variants[0])), t)
        require(len({v["coordinate"] for v in variants}) == len(variants), t + " parameter coordinates")
        names = set()
        for i, v in enumerate(variants):
            key = f"{t}-{i+1}"
            require(v["ordinal"] == i+1 and coordinates(row, v, axes) == v["coordinate"]
                    and len(v["node_digest"]) == 64 and v["node_digest"] not in nodes, key)
            nodes.add(v["node_digest"])
            if t in pending:
                continue
            streams_i = streams[i]
            unclosed = [p["process"] for p in streams_i if not p["complete"]]
            require(unclosed == [s["process"] for s in v.get("no_exit_marker", [])], key + " exit marker")
            if unclosed or key in exits:
                result = exits[key]
                require(result["node_digest"] == v["node_digest"] and result["pytest"] == ["passed"]*3
                        and result["trace_end"] == (not unclosed) and type(result["returncode"]) is int,
                        key + " exit recheck")
            require(streams_i[0]["process"] == 0 and streams_i[0]["complete"] and
                    len({x["process"] for x in streams_i}) == len(streams_i), key)
            for proc in streams_i:
                parts = proc["parts"]
                require(len(parts) == 3 and (proc["process"] == 0 or proc["origin"]["key"] in
                        (key, "T2448-1" if key == "T2449-1" else key)), key)
                for p, part in enumerate(parts):
                    used.update(part)
                    switches = [j for phase, j, _ in proc["thread"] if phase == p]
                    require((not switches and not part) or (switches and switches[0] == 0 and
                            switches == sorted(set(switches)) and switches[-1] < len(part)), key + " thread")
                for phase, pos, stack, line, exe in proc["launches"]:
                    require(0 <= pos <= len(parts[phase]) and 0 <= stack < len(stacks) and line >= 0 and exe, key)
                    if stack:
                        used.add(stack)
                for phase, pos, path in proc["resources"]:
                    require(0 <= pos <= len(parts[phase]) and path in source["files"], key)
            metrics, sites = observe(streams_i, syms, stacks, row)
            names.update((syms[s][0], syms[s][2]) for s in sites)
            if sites:
                sample = v["example"]
                proc = next(p for p in streams_i if p["process"] == sample["process"])
                stack = proc["parts"][PHASES.index(sample["phase"])][sample["event"]-1]
                require(stack == sample["stack"] and syms[stacks[stack][1]] == sample["symbol"], key + " sample")
            require(v["pytest"] == ["passed"]*3 and metrics["test_entered"] and v["observed"] == metrics, key)
            entries += sum(metrics["phases"])
            passed += 1
        if t in changes:
            delta = item["production_names"]
            added, absent = [{tuple(vocabulary[n]) for n in part} for part in changes[t]]
            require(added <= names and not absent & names and len(names) == delta["observed"] and
                    len(added) == delta["added"] and len(absent) == delta["absent"] and
                    delta["shared"] == len(names) - len(added), t + " comparison")
    require((total, passed) == (573, 571) and report["events"] == entries, "variant coverage")
    for n in range(len(stacks)-1, 0, -1):
        if n in used and stacks[n][0]:
            used.add(stacks[n][0])
    require(used == set(range(1, len(stacks))) and {stacks[n][1] for n in used} == set(range(1, len(syms))),
            "orphan or invalid frames")
    print(f"OK · 397→400 · {passed}/{total} upstream variants · {entries} entries · 2 pending native")


def render(pos, syms, stacks):
    segments = []
    while pos:
        prev, ident, line, gap = stacks[pos]
        path, first, name = syms[ident]
        segments.append(f"{path}#L{first} {name}")
        if prev:
            via = f" [{gap} external]" if gap else ""
            segments.append(f" @L{line}{via} → ")
        pos = prev
    return "".join(reversed(segments)) or "(external)"


def timeline(stream, phase, syms, stacks, ordered):
    lines = stream["parts"][phase]
    switches = {j: th for p, j, th in stream["thread"] if p == phase}
    marks = defaultdict(list)
    for p, n, loc, line, exe in stream["launches"]:
        if p == phase:
            marks[n].append(f"after {n} · launch {exe} · {render(loc, syms, stacks)} @L{line}")
    for p, n, path in stream["resources"]:
        if p == phase:
            marks[n].append(f"after {n} · open {path}")
    counts = Counter()
    th = None
    for j, n in enumerate(lines):
        th = switches.get(j, th)
        if ordered:
            yield from marks[j]
            yield f"{j+1} · thread {th} · {render(n, syms, stacks)}"
        else:
            counts[th, n] += 1
    if ordered:
        yield from marks[len(lines)]
    else:
        for (th, n), count in counts.items():
            yield f"×{count} · thread {th} · {render(n, syms, stacks)}"
        for offset in sorted(marks):
            yield from marks[offset]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("test", nargs="?")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--variant", type=int)
    ap.add_argument("--phase", choices=PHASES)
    ap.add_argument("--contains", default="")
    ap.add_argument("--changes", action="store_true", help="compare named production entry points")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--paths", action="store_true", help="group equal stacks within a phase and thread")
    group.add_argument("--events", action="store_true", help="keep each observed function entry in order")
    args = ap.parse_args()
    if args.check:
        check()
    if not args.test:
        if args.check:
            return
        ap.error("choose a T number or --check")
    report = read("runtime-397")
    ident = args.test.upper()
    selected = [ident] if ident in report["items"] else [
        k for k, v in report["items"].items() if v["previous"] == ident]
    if not selected:
        ap.error("outside the 397 reference set")
    raw = read("runtime-paths")
    syms, stacks = tables(raw)
    for t in selected:
        item = report["items"][t]
        print(t, item["owner"], item["case"], item["status"], item["source"], item["condition"])
        if t not in raw["runs"]:
            print("source only")
            print(*item["source_chain"], sep="\n")
            continue
        if args.changes:
            vocabulary, changes = inflate(report["compared_names"])
            for sign, indices in zip(("+", "-"), changes[t], strict=True):
                for index in indices:
                    line = " ".join(vocabulary[index])
                    if args.contains.casefold() in line.casefold():
                        print(sign, line)
        runs = inflate(raw["runs"][t])
        if args.variant is not None and not 1 <= args.variant <= len(runs):
            ap.error("out of range for " + t)
        for v, streams in zip(item["variants"], runs, strict=True):
            if args.variant is not None and v["ordinal"] != args.variant:
                continue
            print(t, v["ordinal"], "coordinate", v["coordinate"] or "–", v["platform"],
                  v["pytest"], v["observed"]["phases"])
            recheck = report["exit_recheck"]["nodes"].get(f"{t}-{v['ordinal']}")
            if recheck:
                print("parent exit recheck", recheck["phase"], recheck["returncode"],
                      "child trace end", recheck["trace_end"])
            if args.events or args.paths:
                for proc in streams:
                    for phase, name in enumerate(PHASES):
                        if args.phase and name != args.phase:
                            continue
                        tag = f"p{proc['process']} {name}"
                        if proc["process"]:
                            tag += f" from {proc['origin']['key']} end={proc['complete']}"
                        for line in timeline(proc, phase, syms, stacks, args.events):
                            if args.contains.casefold() in line.casefold():
                                print(tag, line)


if __name__ == "__main__":
    main()
