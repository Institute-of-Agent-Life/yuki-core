"""Validate the pinned upstream references and look up an acceptance ID."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import re

from inventory import read


def require(condition, label):
    if not condition:
        raise ValueError(label)


def check(objects=None):
    index = read("source-map")
    ledger = index["items"]
    review = read("source-review")
    snapshot = read("collected-nodes")
    source = read("upstream-sources")
    public = read("public-coverage")
    require(index["commit"] == review["commit"] == snapshot["commit"] == source["commit"], "review SHA")
    added = set(review["added"])
    prior = set(ledger) - added
    require(len(prior) == review["initial_count"] == 7808 and len(added) == len(review["added"]) == 104
            and added <= ledger.keys() and ledger.keys() == review["items"].keys(), "review inventory")
    require(sha256("\n".join(sorted(prior)).encode()).hexdigest() == review["original_keys_sha256"],
            "prior IDs")
    require(Counter(k.split("/")[0] for k in added) == Counter(
        tools=72, chat=8, chat_aliases=2, branch=2, sdk_global=3, internal_env=11, manager_arg=6),
        "additional checks")
    require(all("/nested/" in k for k in added if k.startswith("tools/")), "tool properties")
    for key, old in review["previous_assignment"].items():
        require(key in prior and old != [ledger[key]["owner"], ledger[key]["case"]], "reassignment " + key)
    cases = {case["id"]: case for case in read("e2e-matrix")}
    for case in cases.values():
        require(case["lead"] in case["cards"], case["id"])
    for flow in public["flows"]:
        require(flow["lead"] in flow["cards"] and flow["primary_case"] in flow["cases"]
                and flow["lead"] in cases[flow["primary_case"]]["cards"], flow["id"])
    require(len(public["chat"]) == 253 and len(public["chat_aliases"]) == 26
            and len(public["sdk_global"]) == 16, "command and SDK totals")
    rules = Counter((r["message_only"], r["irreversible"], r["requires_message"])
                    for r in public["chat"].values() if r.get("family"))
    require(rules == {(False, False, False): 139, (True, False, True): 53, (False, True, True): 9},
            "message and confirmation gates")
    for alias, syntax in public["chat_aliases"].items():
        target = public["alias_targets"][alias]
        require(target == syntax.replace("group current", "group <current|Space ID>").removesuffix(" <id>")
                and ledger["chat_aliases/" + alias[1:]]["owner"] == public["chat"][target]["owner"], alias)
    for key in added:
        if key.startswith("chat/"):
            command = public["chat"]["/" + key.removeprefix("chat/")]
            admin = public["chat"][command["entry"]]
            require(command["who"] == "self" and command["private"] is True
                    and command["arguments"] == admin["arguments"].removeprefix("[user <Person ID>]").strip()
                    and "Person ID" not in command["arguments"], "self-service arguments " + key)
    tests = {r["id"]: r for r in read("upstream-tests")["rows"]}
    nodes = snapshot["nodes"]
    require(snapshot["collected_only"] is True and nodes.keys() == tests.keys() and len(nodes) == 4787,
            "collection coverage")
    digests = [x for group in nodes.values() for x in group]
    require(len(digests) == len(set(digests)) == snapshot["count"] == 8173
            and all(re.fullmatch("[0-9a-f]{64}", x) for x in digests), "node digests")
    require({k: r["native_agent"] for k, r in tests.items() if "native_agent" in r}
            == snapshot["native"] and len(snapshot["native"]) == 21, "native tests")
    fixtures = {k: len(nodes[k]) for k, r in tests.items() if r.get("fixture_expanded")}
    require(sorted(fixtures) == snapshot["fixture_nodes"]
            and fixtures == {"T0799": 3, "T0800": 3, "T0801": 3, "T1957": 2}, "fixture coverage")
    for key, row in tests.items():
        start, stop = row["span"]
        require(review["items"][key][0] == f"{row['file']}#L{start}-L{stop}", key + " test span")
        require(nodes[key] == ledger[key]["reference_nodes"] and len(nodes[key]) ==
                row["collected_count"] == ledger[key]["minimum_variants"] > 0, key + " node count")
    files = review["upstream_files"]
    ranges = defaultdict(set)
    for key, refs in review["items"].items():
        require(refs and len(refs) == len(set(refs)), key + " references")
        for ref in refs:
            path, sep, lines = ref.partition("#L")
            require(path in files and files[path] == source["files"][path], key + " source " + ref)
            ranges[path].add(lines if sep else "")
            if sep:
                require(re.fullmatch(r"[1-9]\d*(?:-L[1-9]\d*)?", lines), ref)
    require(files.keys() == ranges.keys(), "file references")
    if objects:
        for path, data in objects(sorted(files)):
            length = len(data.splitlines())
            for lines in ranges[path] - {""}:
                loc = list(map(int, lines.split("-L")))
                require(1 <= loc[0] <= loc[-1] <= length, path + "#L" + lines)
    print(f"OK · {len(prior)} original + {len(added)} added · {len(files)} files · {len(digests)} nodes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id", nargs="*", help="exact acceptance ID(s)")
    parser.add_argument("--added", action="store_true", help="show all additional requirements")
    opts = parser.parse_args()
    check()
    review, index = read("source-review"), read("source-map")["items"]
    for key in dict.fromkeys(opts.id + (review["added"] if opts.added else [])):
        if key not in index:
            parser.error("unknown ID " + key)
        row = index[key]
        print(key, row["owner"], row["case"] or "-", "expected=" + row["expected"])
        if "reference_nodes" in row:
            print("  collected", len(row["reference_nodes"]), "native=" + row.get("native_agent", "-"))
        for ref in review["items"][key]:
            print(f"  https://github.com/YuanYeYouTao/Yuki/blob/{review['commit']}/{ref}")


if __name__ == "__main__":
    main()
