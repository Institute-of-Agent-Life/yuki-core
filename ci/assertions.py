"""python ci/assertions.py derive RUN_DIR... [--only CARD...]

ci/assertions.json names, by card and platform, the assertions its case must pass and how often.
ci/check.py refuses a card's run on a platform that passes any of them fewer times, whether the card
prepared its build or reused one, so an edit that deletes an assertion, or a repeat of one, from a
case turns the card red; a case may add assertions freely. The names live apart from the cases, so
changing a case cannot change what its card must answer for: a change to the required names is its
own reviewed diff of this file.

derive reads every manifest.json under the run directories given, check.py's or a suite's, and
writes for each registered card, on each platform it has a counted run on, the assertions every
counted run of it there passed, each with the fewest times one of them passed it. A name whose text
varies with the run is therefore not required. "cards" holds what a platform without a counted run
falls back to: the names every platform's entry requires, each at its fewest count. "derived_from"
records the runs behind each entry, by the manifest's path below the directory holding every run
directory given, with the commit they ran and the manifest's digest. A run counts whose card verified, or whose only
failure is that this file had no entry for it yet. --only CARD rewrites those cards' entries and
keeps the others as they are."""

import argparse
import collections
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "ci/assertions.json"
UNREGISTERED = "ci/assertions.json requires no assertion of "
PLATFORMS = {"Linux": "linux", "macOS": "macos", "Darwin": "macos", "Windows": "windows"}
ABOUT = ("The assertions each card's case must pass on each platform, and how often: \"platforms\" holds what "
         "a platform's verified runs passed, each at the fewest times a run passed it; \"cards\" is what a "
         "platform without a verified run falls back to, the names every platform requires at their fewest "
         "count. ci/check.py refuses a run that passes one fewer times; a case may add more. Derived by "
         "ci/assertions.py; \"derived_from\" names the runs behind each entry.")


def platform_of(manifest):
    """The platform a manifest's run ran on, as budget.platform_name() names it, from its
    platform.platform() string; None when it names no known platform."""
    return PLATFORMS.get(str(manifest.get("platform") or "").split("-", 1)[0])


def runs(folders):
    """Each counted run: its card, platform, passed assertions counted by name, and where it came from,
    by its manifest's path below the directory that holds every run directory given."""
    found = []
    folders = [Path(folder).absolute() for folder in folders]
    base = Path(os.path.commonpath([folder.parent for folder in folders])) if folders else None
    for folder in folders:
        for path in sorted(folder.rglob("manifest.json")):
            try:
                data = path.read_bytes()
                manifest = json.loads(data)
            except (OSError, ValueError):
                continue
            if not isinstance(manifest, dict) or not isinstance(manifest.get("assertions"), list):
                continue
            failure = manifest.get("failure")
            counted = manifest.get("status") == "verified" or (
                failure and failure.startswith(UNREGISTERED) and manifest["assertions"]
                and all(a.get("passed") for a in manifest["assertions"]))
            platform = platform_of(manifest)
            if counted and manifest.get("card") and platform:
                passed = collections.Counter(a["name"] for a in manifest["assertions"] if a.get("passed") is True)
                found.append({"card": manifest["card"], "platform": platform, "passed": passed, "from": {
                    "run": path.relative_to(base).as_posix(),
                    "commit": (manifest.get("source") or {}).get("commit"),
                    "manifest_sha256": hashlib.sha256(data).hexdigest()}})
    return found


def common(platforms):
    """The names every platform's entry requires, each at its fewest count."""
    shared = set.intersection(*(set(counts) for counts in platforms.values()))
    return {name: min(counts[name] for counts in platforms.values()) for name in sorted(shared)}


def derive(folders, only=None):
    cards = json.loads((ROOT / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    kept = json.loads(REGISTRY.read_text(encoding="utf-8")) if only and REGISTRY.is_file() else {}
    if kept and kept.get("format_version") != 2:
        raise SystemExit("--only keeps entries of a format 2 registry only")
    counts, sources = {}, {}
    for run in runs(folders):
        card, platform = run["card"], run["platform"]
        have = counts.setdefault(card, {}).get(platform)
        counts[card][platform] = dict(run["passed"]) if have is None else {
            name: min(have[name], run["passed"][name]) for name in have if run["passed"][name]}
        sources.setdefault(card, {}).setdefault(platform, []).append(run["from"])
    entries, origins = {}, {}
    for card in cards:
        if only and card not in only:
            if card not in kept.get("platforms", {}):
                raise SystemExit(f"{card} has no entry to keep")
            entries[card], origins[card] = kept["platforms"][card], kept["derived_from"][card]
        elif counts.get(card) and all(counts[card].values()):
            entries[card] = {platform: dict(sorted(counts[card][platform].items())) for platform in sorted(counts[card])}
            origins[card] = {platform: sources[card][platform] for platform in sorted(sources[card])}
        else:
            raise SystemExit(f"no counted run of {card} under the run directories given")
    REGISTRY.write_text(json.dumps({"format_version": 2, "about": ABOUT,
                                    "cards": {card: common(entry) for card, entry in entries.items()},
                                    "platforms": entries, "derived_from": origins}, indent=1,
                                   ensure_ascii=False) + "\n", encoding="utf-8")
    return entries


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    command = sub.add_parser("derive")
    command.add_argument("runs", type=Path, nargs="+")
    command.add_argument("--only", nargs="+")
    args = parser.parse_args()
    entries = derive(args.runs, set(args.only or ()))
    print(json.dumps({"cards": len(entries), "platform_entries": sum(len(e) for e in entries.values()),
                      "required": sum(sum(c.values()) for e in entries.values() for c in e.values())}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
