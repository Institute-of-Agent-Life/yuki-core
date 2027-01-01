"""Print a partial W17 index for a verified full suite, optionally including chat.

Run from the clean Core candidate with SUITE --collection FILE --root EVIDENCE_DIR
--core SHA --ext SHA --desk SHA [--chat DIR]. All receipts and the collection
must already be under EVIDENCE_DIR, the directory of the eventual index. The
tuple is the caller's release selection. Core-only witnesses do not certify
extension or desktop CI. Merge other evidence and the continuous project budget
separately before running check_results.py. No evidence is copied or overwritten.
"""
import argparse
import json
from pathlib import Path
import re

import upstream_nodes as nodes
from local_matrix import require, rules_of, verify_suite
from source import digest, source_identity


def receipt(root, path, expected):
    item = path.resolve(strict=True)
    require(item.is_relative_to(root) and item.is_file(), f"outside evidence tree: {path}")
    raw = item.read_bytes()
    require(raw and digest(raw) == expected, f"changed evidence: {path}")
    return dict(file=item.relative_to(root).as_posix(), sha256=expected)


def export(root, suite, collection, candidate, chat=None):
    root = root.resolve(strict=True)
    require(set(candidate) == {"CORE", "EXT", "DESK"} and all(
        re.fullmatch("[0-9a-f]{40}", sha) and sha != "0" * 40 for sha in candidate.values()), "candidate tuple")
    require(not (nodes.ROOT / ".yuki-source.json").exists(), "needs a checkout")
    source = source_identity(nodes.ROOT)
    require(source["dirty"] is False and source["commit"] == candidate["CORE"], "wrong Core checkout")
    verified = verify_suite(suite, source, *rules_of(nodes.ROOT))
    run = receipt(root, suite / "suite.json", verified["suite_sha256"])
    inventory = receipt(root, collection, nodes.COLLECTION)
    tests = nodes.reference(collection.read_bytes(), (nodes.AUDIT / "source-map.json").read_bytes())
    proofs = []
    for name, sha, seen in nodes.proofs(suite, verified):
        ref = receipt(root, suite / name, sha)
        proofs.append((ref["file"], sha, seen))
    if chat is not None:
        actual, (_, sha, seen) = nodes.chat(chat.resolve(), source)
        require(actual == candidate, "chat: different candidate tuple")
        ref = receipt(root, chat / "chat-summary.json", sha)
        proofs.append((ref["file"], sha, seen))
    results, pending = nodes.collect(tests, proofs)
    for row in results.values():
        first = next(iter(row["variants"].values()))
        row.update(upstream=nodes.UPSTREAM, candidate=candidate, file=first["file"], sha256=first["sha256"])
    return dict(upstream=nodes.UPSTREAM, candidate=candidate, collection=inventory,
                suite=run, results=results, open=pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", type=Path)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--collection", type=Path, required=True)
    parser.add_argument("--chat", type=Path)
    for repo in ("core", "ext", "desk"):
        parser.add_argument("--" + repo, required=True)
    args = parser.parse_args()
    candidate = dict(CORE=args.core, EXT=args.ext, DESK=args.desk)
    print(json.dumps(export(args.root, args.suite, args.collection, candidate, args.chat), ensure_ascii=False))


if __name__ == "__main__":
    main()
