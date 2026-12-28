"""Reconcile immutable upstream objects, main refs and the implementation worktrees."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

if __package__:
    from .intake_420 import git, read, repository, require, sha
else:
    from intake_420 import git, read, repository, require, sha

BOOK = Path(__file__).resolve().parents[2] / "docs/taskbook/main"
BOOK_SHA = "ae88939de8522b55f88ce2ad9a1882c2db580d803c0fc6fe2c9af15d4849a5b3"
REF = "refs/heads/main"
PINS = {"Yuki": "704dd0bb48d25cd2997aa7cb1deb61aa456221d8",
        "CORE": "5e07f0850b0ae61b7816e14f51831fcf483618e1",
        "EXT": "fe56f05eda5ef9336841310fd557437b4ea7422b",
        "DESK": "4157b0bb6064b39faffda2aa4323ae7b02a28c27"}
REPOS = {"CORE": "yuki-core", "EXT": "yuki-extensions", "DESK": "Yuki-Desktop"}


def verify_refs(refs):
    require(refs == {key: (oid, REF) for key, oid in PINS.items()},
            "main refs changed or missing; reconcile differences before replacing the baseline")


def verify_book(book):
    sums = book / "SHA256SUMS.txt"
    require(sums.is_file() and sha(sums.read_bytes()) == BOOK_SHA, "unknown main taskbook")
    for line in sums.read_text(encoding="utf8").splitlines():
        digest, name = line.split("  ", 1)
        path = book / name
        require(path.is_file() and sha(path.read_bytes()) == digest, "missing or changed " + name)
    baseline = read(book / "audit/implementation-baseline.json")
    require(dict(baseline["implementation"], Yuki=baseline["upstream"]) == PINS and
            baseline["reference"] == REF, "wrong source roles")


def collect(workspace):
    verify_book(BOOK)
    audit = BOOK / "audit"
    source = workspace / "Yuki"
    urls = {key: "https://github.com/Institute-of-Agent-Life/" + name + ".git" for key, name in REPOS.items()}
    urls["Yuki"] = "https://github.com/YuanYeYouTao/Yuki.git"
    refs = {key: tuple(git(workspace, "ls-remote", "--exit-code", url, REF).split()) for key, url in urls.items()}
    verify_refs(refs)
    subprocess.run([sys.executable, "-B", str(audit / "validate.py"), "--source", str(source)], check=True)
    actual = {key: repository(workspace / name, PINS[key]) for key, name in REPOS.items()}
    for key, repo in actual.items():
        require(not repo["baseline_changed"], "fetch main before reconciling " + key)
    cards = read(audit / "execution-cards.json")
    for key, card in cards.items():
        role = key.split("-")[0]
        require(card["implementation_sha"] == PINS[role] and card["upstream"] == PINS["Yuki"],
                "invalid card pin " + key)
        old = card["prior_review"]
        if old:
            git(workspace / REPOS[role], "merge-base", "--is-ancestor", old["commit"], PINS[role])
    desktop = read(audit / "desktop-integration-lock.json")
    upstream = PINS["Yuki"]
    snapshot = dict(ref=REF, upstream=upstream, tree=git(source, "rev-parse", upstream+"^{tree}"),
                    committed=git(source, "show", "-s", "--format=%cI", upstream),
                    observed=read(audit / "upstream-sources.json")["observed_utc"],
                    tools=read(audit / "implementation-baseline.json")["tools"], book_sha256=BOOK_SHA,
                    schema=max(read(audit / "alembic-chain.json")), api=desktop["source"]["apiRevision"],
                    connector=desktop["connector"]["version"], repositories=actual, candidate=None)
    ledger = dict(cards={k: {n: v[n] for n in ("wave", "deps", "prior_review", "target_acceptance")}
                         for k, v in cards.items()}, legacy=read(audit / "legacy-review.json"),
                  waves=read(audit / "dependency-waves.json")["waves"])
    hosts = read(BOOK.parents[2] / "ci/v4/roots.json")["hosts"]
    protected = dict(cleanup_actions=[], cleanup_authorized=False,
                     roots={k: v["protected"] for k, v in hosts.items()},
                     preserve=["linked worktrees", "unique evidence", "login data", "runtime volumes"])
    return {"source-snapshot": snapshot, "ledger-reconciliation": ledger, "protected-items": protected}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    results = collect(args.workspace.resolve())
    args.out.mkdir(parents=True, exist_ok=False)
    for name, data in results.items():
        (args.out / (name + ".json")).write_text(json.dumps(data, indent=2, ensure_ascii=False)+"\n")
