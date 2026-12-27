"""python ci/assertions.py derive RUN_DIR... [--only CARD...]
python ci/assertions.py rename OLD NEW

ci/assertions.json names, by card and platform, the assertions its case must pass and how often.
ci/check.py refuses a card's run on a platform that passes any of them fewer times, whether the card
prepared its build or reused one, so an edit that deletes an assertion, or a repeat of one, from a
case turns the card red; a case may add assertions freely. The names live apart from the cases, so
changing a case cannot change what its card must answer for: a change to the required names is its
own reviewed diff of this file.

An assertion's name counts by its normalized form (normalized()): the parts of it that vary with the
run, UUIDs, timestamps, temporary paths, loopback ports, revisions, long hex identifiers and long
numbers, become placeholders, both here and when ci/check.py checks a run. So a check whose name
carries a run's UUID is required as often as its runs passed it, under one name.

derive reads every manifest.json under the run directories given, check.py's or a suite's, and
writes for each registered card, on each platform it has a counted run on, the normalized assertions
every counted run of it there passed, each with the fewest times one of them passed it. A name whose
text still varies with the run is therefore not required. "cards" holds what a platform without a
counted run falls back to: the names every platform's entry requires, each at its fewest count.
"derived_from" records the runs behind each entry, by the manifest's path below the directory holding
every run directory given, with the commit they ran, the manifest's digest and the SHA-256 of the
card's case as the run ran it. Runs of one card on one platform that ran different versions of its
case are refused, never intersected. A run counts whose card verified, or whose only failure is that
this file had no entry for it yet. --only CARD rewrites those cards' entries and keeps the others as
they are.

A platform is its system, and on Linux its architecture too: linux-x86_64 (hjw) and linux-aarch64 (Docker on
the Mac) answer for different entries. rename moves every card's OLD entry, with the runs behind it, to NEW,
and writes the registry only once everything else is shown unchanged; it refuses a card that holds both."""

import argparse
import collections
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "ci/assertions.json"
UNREGISTERED = "ci/assertions.json requires no assertion of "
PLATFORMS = {"macOS": "macos", "Darwin": "macos", "Windows": "windows"}
# platform.platform() on Linux: system, release (which may hold dashes), machine, then the C library.
LINUX = re.compile(r"Linux-(?:.+-)?(x86_64|aarch64)(?:-with-[^-]*)?")
ABOUT = ("The assertions each card's case must pass on each platform, and how often: \"platforms\" holds what "
         "a platform's verified runs passed, each at the fewest times a run passed it; \"cards\" is what a "
         "platform without a verified run falls back to, the names every platform requires at their fewest "
         "count. Names are normalized: what varies with the run is a placeholder, such as <uuid> or <tmp>. "
         "ci/check.py refuses a run that passes one fewer times; a case may add more. Derived by "
         "ci/assertions.py; \"derived_from\" names the runs behind each entry and the case each ran.")
# The parts of a name that vary with the run, in the order they are replaced, each with its placeholder.
VARYING = (
    (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "<uuid>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"), "<time>"),
    # Consume the complete win container scratch root before the generic /tmp rule sees it twice.
    (re.compile(r"/tmp/yuki/tmp/"), "/tmp/"),
    # A path below a temporary directory, up to its first name there: /tmp/x, /var/folders/../T/x, C:\..\Temp\x.
    (re.compile(r"(?:[A-Za-z]:)?([\\/])(?:[^\s\"'<>|\\/]+\1)*?(?:(?i:tmp|temp)|T)\1[^\s\"'<>|\\/]+"), "<tmp>"),
    (re.compile(r"(127\.0\.0\.1|localhost|\[::1\]):\d+"), r"\1:<port>"),
    # A revision field's whole integer, whatever its length: a hashed revision runs from 1 to 2**52.
    (re.compile(r"(\"\w*revision\": )\d+(?![\w.])"), r"\1<id>"),
    # One placeholder for a long hex identifier and a long number: a random number's digit count varies with the
    # run, and from 16 digits on it reads as hex, so two placeholders would name one assertion two ways.
    (re.compile(r"(?<![0-9A-Za-z])(?:[0-9a-fA-F]{16,}|\d{10,})(?![0-9A-Za-z])"), "<id>"),
)


def normalized(name):
    """name with each part that varies with the run (VARYING) replaced by its placeholder."""
    for pattern, placeholder in VARYING:
        name = pattern.sub(placeholder, name)
    return name


SECTIONS = ("platforms", "derived_from")  # keyed by card, then by platform


def platform_of(manifest):
    """The platform a manifest's run ran on, from its platform.platform() string: macos, windows, or Linux
    by its architecture, linux-x86_64 or linux-aarch64; None when it names no known platform."""
    text = str(manifest.get("platform") or "")
    linux = LINUX.fullmatch(text)
    return "linux-" + linux.group(1) if linux else PLATFORMS.get(text.split("-", 1)[0])


def runs(folders, cases=None):
    """Each counted run: its card, platform, passed assertions counted by normalized name, and where it
    came from, by its manifest's path below the directory that holds every run directory given, with
    the SHA-256 its source recorded for the card's case (cases: each card's case path)."""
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
                passed = collections.Counter(normalized(a["name"]) for a in manifest["assertions"]
                                             if a.get("passed") is True)
                source = manifest.get("source") or {}
                found.append({"card": manifest["card"], "platform": platform, "passed": passed, "from": {
                    "run": path.relative_to(base).as_posix(), "commit": source.get("commit"),
                    "manifest_sha256": hashlib.sha256(data).hexdigest(),
                    "case_sha256": (source.get("files") or {}).get((cases or {}).get(manifest["card"]))}})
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
    for run in runs(folders, {card: spec.get("case") for card, spec in cards.items()}):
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
            for platform, origin in sorted(sources[card].items()):
                versions = sorted({str(run["case_sha256"]) for run in origin})
                if len(versions) > 1:
                    raise SystemExit(f"the runs of {card} on {platform} ran {len(versions)} versions of its case "
                                     f"({', '.join(v[:12] for v in versions)}); derive from runs of one case version")
            entries[card] = {platform: dict(sorted(counts[card][platform].items())) for platform in sorted(counts[card])}
            origins[card] = {platform: sources[card][platform] for platform in sorted(sources[card])}
        else:
            raise SystemExit(f"no counted run of {card} under the run directories given")
    REGISTRY.write_text(json.dumps({"format_version": 2, "about": ABOUT,
                                    "cards": {card: common(entry) for card, entry in entries.items()},
                                    "platforms": entries, "derived_from": origins}, indent=1,
                                   ensure_ascii=False) + "\n", encoding="utf-8")
    return entries


def rename(old, new, path=REGISTRY):
    """Move every card's old platform entry, with the runs behind it, to new, in derive()'s order of platforms,
    and return what moved: cards, names, required count and runs, the same under new as they were under old.
    A card that holds both names is refused, and nothing is written; a registry without old stays as it is.
    Entries already under new count in what it returns."""
    before = json.loads(path.read_text(encoding="utf-8"))
    both = sorted({card for section in SECTIONS for card, entry in before[section].items() if {old, new} <= set(entry)})
    if both:
        raise SystemExit(f"{', '.join(both)} hold both {old} and {new}; nothing written")

    def moved(entry):
        named = {(new if platform == old else platform): value for platform, value in entry.items()}
        return {platform: named[platform] for platform in sorted(named)}

    def tally(registry, platform):
        entries = [entry[platform] for entry in registry["platforms"].values() if platform in entry]
        return {"cards": len(entries), "names": sum(map(len, entries)), "required": sum(sum(e.values()) for e in entries),
                "runs": sum(len(entry[platform]) for entry in registry["derived_from"].values() if platform in entry)}
    after = dict(before, **{section: {card: moved(entry) for card, entry in before[section].items()}
                            for section in SECTIONS})
    had, was = tally(before, new), tally(before, old)
    if tally(after, new) != {key: had[key] + was[key] for key in had} or tally(after, old)["cards"]:
        raise SystemExit("the rename would not move every entry whole; nothing written")
    if after != before:
        path.write_text(json.dumps(after, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return tally(after, new)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    command = sub.add_parser("derive")
    command.add_argument("runs", type=Path, nargs="+")
    command.add_argument("--only", nargs="+")
    command = sub.add_parser("rename")
    command.add_argument("old")
    command.add_argument("new")
    args = parser.parse_args()
    if args.mode == "rename":
        print(json.dumps({"renamed": rename(args.old, args.new)}))
        return 0
    entries = derive(args.runs, set(args.only or ()))
    print(json.dumps({"cards": len(entries), "platform_entries": sum(len(e) for e in entries.values()),
                      "required": sum(sum(c.values()) for e in entries.values() for c in e.values())}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
