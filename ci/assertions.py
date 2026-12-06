"""python ci/assertions.py derive RUN_DIR... [--only CARD...]

ci/assertions.json names, by card, the assertions its case must run. ci/check.py refuses a card's
run that lacks one, whether the card prepared its build or reused one, so an edit that deletes an
assertion from a case turns the card red; a case may add assertions freely. The names live apart from
the cases, so changing a case cannot change what its card must answer for: a change to the required
names is its own reviewed diff of this file.

derive reads every manifest.json under the run directories given, check.py's or a suite's, and
writes, for each registered card, the names that every run of it produced with all its assertions
passing, on every platform given. A name whose text varies with the run or the platform is therefore
not required. A run counts whose card verified, or whose only failure is that this file had no entry
for it yet. --only CARD rewrites those cards' entries and keeps the others as they are."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "ci/assertions.json"
UNREGISTERED = "ci/assertions.json requires no assertion of "
ABOUT = ("The assertion names each card's case must run. ci/check.py refuses a run of the card that lacks one; "
         "a case may add more. Derived by ci/assertions.py from verified runs on every platform.")


def runs(folders):
    """Each counted run's card and its assertion names, in the order the case ran them."""
    found = []
    for folder in folders:
        for path in sorted(Path(folder).rglob("manifest.json")):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(manifest, dict) or not isinstance(manifest.get("assertions"), list):
                continue
            failure = manifest.get("failure")
            counted = manifest.get("status") == "verified" or (
                failure and failure.startswith(UNREGISTERED) and manifest["assertions"]
                and all(a.get("passed") for a in manifest["assertions"]))
            if counted and manifest.get("card"):
                found.append((manifest["card"], list(dict.fromkeys(a["name"] for a in manifest["assertions"]))))
    return found


def derive(folders, only=None):
    cards = json.loads((ROOT / "ci/checks.json").read_text(encoding="utf-8"))["cards"]
    kept = json.loads(REGISTRY.read_text(encoding="utf-8"))["cards"] if only and REGISTRY.is_file() else {}
    names = {}
    for card, ran in runs(folders):
        names[card] = [n for n in names[card] if n in set(ran)] if card in names else ran
    registry = {}
    for card in cards:
        if only and card not in only:
            if card not in kept:
                raise SystemExit(f"{card} has no entry to keep")
            registry[card] = kept[card]
        elif names.get(card):
            registry[card] = names[card]
        else:
            raise SystemExit(f"no counted run of {card} under the run directories given")
    REGISTRY.write_text(json.dumps({"format_version": 1, "about": ABOUT, "cards": registry}, indent=1,
                                   ensure_ascii=False) + "\n", encoding="utf-8")
    return {card: len(entry) for card, entry in registry.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    command = sub.add_parser("derive")
    command.add_argument("runs", type=Path, nargs="+")
    command.add_argument("--only", nargs="+")
    args = parser.parse_args()
    counts = derive(args.runs, set(args.only or ()))
    print(json.dumps({"cards": len(counts), "names": sum(counts.values())}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
