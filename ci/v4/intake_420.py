"""Read-only source reconciliation for CORE-059. Only --out receives new evidence."""
import argparse
import collections
import hashlib
import json
from pathlib import Path
import re
import subprocess

if __package__:
    from . import inventory
else:
    import inventory

UPSTREAM = "9abc77ad5269ed2bb5a2bb41790bd749acef9252"
REPO = {"CORE": "core", "EXT": "extensions", "DESK": "desktop"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def git(path, *args):
    data = inventory.git(path, *args)
    require(data is not None, f"{path.name}: git {args[0]} failed")
    return data.strip()


def identity(pin, checkout, main, dirty):
    for oid in (pin, checkout, main):
        require(re.fullmatch("[a-f0-9]{40}", oid), "expected a full Git commit")
    return dict(pinned_main=pin, main_commit=main, checkout_commit=checkout, checkout_dirty=dirty,
                checkout_matches_main=checkout == main and not dirty, baseline_changed=pin != main, candidate=None)


def reconcile(card, old, merged):
    require((card["status"] == "merged_recheck") == merged, "unverified prior merge")
    return dict(historical_status=old["status"], historical_merged=old["merged"],
                historical_done_rule=old["status"] == "done", merge_verified=merged,
                prior_status=card["status"], prior_merge=card.get("prior_merge"),
                needs_reconciliation=old["merged"] != merged or (merged and old["status"] != "done"),
                branch=card["branch"], wave=card["wave"], deps=card["deps"],
                target_acceptance="pending", win_docker_receipt=None)


def verify_tests(source, tree, tests):
    require(tree["sha"] == UPSTREAM and tree["truncated"] is False, "incomplete or wrong reference")
    blobs = {entry["path"]: entry["sha"] for entry in tree["tree"] if entry["type"] == "blob"}
    require(len(set(t["path"] for t in tests)) == len(tests), "duplicate upstream test")
    for row in tests:
        path = source / row["path"]
        require(path.resolve().is_relative_to(source.resolve()) and path.is_file(), "missing indexed source")
        data = path.read_bytes()
        blob = hashlib.sha1(b"blob " + str(len(data)).encode() + bytes([0]) + data).hexdigest()
        require(blobs.get(row["path"]) == row["blob"] == blob, f"wrong upstream bytes: {row['path']}")
    return sum(t["definitions"] for t in tests)


def repository(repo, pin):
    main = git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    head = git(repo, "rev-parse", "HEAD")
    status = git(repo, "status", "--porcelain=v1", "-z")
    data = identity(pin, head, main, bool(status))
    data["main_delta"] = git(repo, "rev-list", "--left-right", "--count", f"{pin}...{main}").split()
    data["changed_since_pin"] = git(repo, "diff", "--name-only", pin, main).splitlines()
    linked = inventory.worktrees(repo)
    require(linked is not None, "cannot list linked worktrees")
    trees = []
    for entry in [dict(worktree=str(repo)), *linked]:
        work = Path(entry["worktree"])
        if not work.exists():
            trees.append(dict(commit=entry.get("HEAD"), available=False))
            continue
        state = git(work, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
        trees.append(dict(branch=git(work, "branch", "--show-current"), commit=git(work, "rev-parse", "HEAD"),
                          available=True, dirty=bool(state), status_sha256=sha(state.encode()),
                          untracked=sum(t.startswith("?? ") for t in state.split(chr(0)))))
    data["worktrees"] = trees
    return data


def collect(workspace, book, source, tree):
    audit = book / "audit"
    lock = read(audit / "desktop-integration-lock.json")
    require(lock["oracle"]["current_reference_commit"] == UPSTREAM, "wrong taskbook version")
    tests = read(audit / "upstream-tests.json")
    count = verify_tests(source, tree, tests)
    require((len(tests), count) == (887, 4485), "incomplete source index")
    pins = lock["repositories"]
    repos = {k: workspace / v["repository"].split("/")[-1] for k, v in pins.items()}
    current = {k: repository(repos[k], v["commit"]) for k, v in pins.items()}
    core = repos["core"]
    def committed(name):
        return subprocess.run(["git", "--no-optional-locks", "-C", str(core), "show",
                               pins["core"]["commit"] + ":" + name],
                              capture_output=True, check=True).stdout
    history = json.loads(committed("docs/taskbook/v4.1/execution-ledger.json"))["cards"]
    old = json.loads(committed("docs/taskbook/v4.1/audit/commit-dispositions.json"))
    later = read(audit / "commit-dispositions.json")
    require([row["ordinal"] for row in old] == list(range(1,160)), "missing historical ordinal")
    later_ids = [oid for item in later for oid in item["commits"]]
    require(len(later) == 74 and len(later_ids) == len(set(later_ids)) == 278, "incomplete change history")
    cards, graph = read(audit / "execution-cards.json"), read(audit / "dependency-waves.json")
    require(history.keys() == cards.keys() == graph["edges"].keys(), "historical card set differs")
    rows, ready = {}, []
    for wave, batch in enumerate(graph["waves"]):
        for key in batch:
            card = cards[key]
            require(card["wave"] == wave and card["deps"] == graph["edges"][key]
                    and set(card["deps"]) <= rows.keys() and key not in rows, "incorrect card graph")
            name = REPO[key.split("-")[0]]
            repo, main = repos[name], current[name]["main_commit"]
            if "prior_merge" in card:
                commit = card["prior_merge"]["commit"]
                git(repo, "merge-base", "--is-ancestor", commit, main)
                require(f"#{card['prior_merge']['pr']}" in git(repo, "show", "-s", "--format=%s", commit),
                        f"{key}: wrong PR merge")
            row = reconcile(card, history[key], "prior_merge" in card)
            row["test_groups"] = card["test_groups"]
            row["prior_receipt_refs"] = {name: item["receipt_sha256"] for name, item in
                                         history[key].get("ci", {}).items() if item.get("receipt_sha256")}
            row["original_receipt_verified"] = False
            if "worktree_head" in card:
                branch = git(repo, "rev-parse", "--verify", "refs/heads/" + card["branch"])
                row.update(pinned_worktree=card["worktree_head"], worktree_commit=branch,
                           changed=branch != card["worktree_head"], base=git(repo, "merge-base", main, branch),
                           difference=git(repo, "diff", "--shortstat", f"{main}...{branch}"))
            if not card["deps"]:
                ready.append(key)
            rows[key] = row
    require(rows.keys() == cards.keys(), "wave omits a card")
    source_row = dict(upstream_commit=UPSTREAM, upstream_test_files=len(tests), test_definitions=count,
                      repositories=current, candidate=lock["candidate"], historical_commits=len(old),
                      later_merges=len(later), later_commits=len(later_ids),
                      historical_source_lock_sha256=sha(committed("baseline/v4/source-lock.json")))
    ledger = dict(cards=rows, ready=ready, waves=graph["waves"], prior=collections.Counter(
        row["prior_status"] for row in rows.values()), historical=collections.Counter(
        row["historical_status"] for row in rows.values()))
    roots = json.loads(committed("ci/v4/roots.json"))
    protected = {key: dict(protected=item["protected"], archive=item["archive"], toolchains=item["toolchains"])
                 for key, item in roots["hosts"].items()}
    return {"source-snapshot": source_row, "ledger-reconciliation": ledger,
            "protected-items": dict(roots=protected, cleanup_authorized=False, cleanup_actions=[],
                                    preserve=["dirty worktrees", "original evidence", "login data", "runtime volumes"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("workspace", "book", "source", "tree", "out"):
        parser.add_argument("--"+name, type=Path, required=True)
    args = parser.parse_args()
    results = collect(args.workspace.resolve(), args.book.resolve(), args.source.resolve(), read(args.tree))
    args.out.mkdir(parents=True, exist_ok=False)
    for name, data in results.items():
        (args.out / (name + ".json")).write_text(json.dumps(data, indent=2, ensure_ascii=False)+"\n")
    print("Indexed",results["source-snapshot"]["test_definitions"],"test definitions")
    print(results["ledger-reconciliation"]["prior"], results["ledger-reconciliation"]["ready"])
