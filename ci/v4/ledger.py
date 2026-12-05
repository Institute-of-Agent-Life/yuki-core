"""v4.1 execution ledger: one entry per card, derived from the taskbook audit files.

python ci/v4/ledger.py init
python ci/v4/ledger.py set CORE-059 status=done commit=<sha> ci.macos.status=verified
python ci/v4/ledger.py next          # cards whose direct prerequisites are all done
"""

import argparse
import datetime
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TASKBOOK = ROOT / "docs/taskbook/v4.1"
LEDGER = TASKBOOK / "execution-ledger.json"
REPOS = {"CORE": "yuki-core", "EXT": "yuki-extensions", "DESK": "Yuki-Desktop"}
STATUSES = {"pending", "in_progress", "blocked", "done"}
CI_PLATFORMS = ("macos", "windows@hjw-D", "linux@hjw-D")
# Values that look like credentials never enter the ledger.
SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|[A-Za-z0-9_\-]{40,}|bearer\s|api[_-]?key|token=)", re.I)
SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")


def now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def blank_card(card_id, card):
    return {
        "repo": REPOS[card_id.split("-")[0]],
        "wave": card["wave"],
        "deps": card["deps"],
        "branch": card["branch"],
        "status": "pending",
        "commit": None,
        "pr": None,
        "merged": False,
        "ci": {name: {"status": "not_run", "receipt_sha256": None} for name in CI_PLATFORMS},
        "k16": {"mac": {"peak_observed": None, "post_cleanup": None},
                "hjw": {"peak_observed": None, "post_cleanup": None}},
        "witnesses": [],
        "blockers": [],
        "notes": [],
    }


def init(existing):
    cards = json.loads((TASKBOOK / "audit/execution-cards.json").read_text(encoding="utf-8"))
    waves = json.loads((TASKBOOK / "audit/dependency-waves.json").read_text(encoding="utf-8"))
    manifest = (TASKBOOK / "DELIVERY-MANIFEST.json").read_bytes()
    ledger = existing or {"format_version": 1, "created_at": now(), "environment": {}, "cards": {}}
    ledger["taskbook"] = {"path": "docs/taskbook/v4.1",
                          "delivery_manifest_sha256": hashlib.sha256(manifest).hexdigest()}
    ledger["waves"] = waves["waves"]
    for card_id, card in cards.items():
        if card["deps"] != waves["edges"][card_id]:
            raise SystemExit(card_id + ": execution-cards deps differ from dependency-waves edges")
        entry = blank_card(card_id, card)
        entry.update({k: v for k, v in ledger["cards"].get(card_id, {}).items()
                      if k not in ("repo", "wave", "deps", "branch")})
        ledger["cards"][card_id] = entry
    stale = set(ledger["cards"]) - set(cards)
    if stale:
        raise SystemExit("ledger has cards the taskbook does not: " + ", ".join(sorted(stale)))
    return ledger


def parse_value(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def assign(ledger, card_id, pairs):
    if card_id == "environment":
        target = ledger["environment"]
    else:
        target = ledger["cards"][card_id]
    for pair in pairs:
        key, _, raw = pair.partition("=")
        value = parse_value(raw)
        text = json.dumps(value)
        if SECRET.search(text) and not (isinstance(value, str) and SHA.match(value)):
            hashes_only = re.sub(r"[0-9a-f]{40,64}", "", text)
            if SECRET.search(hashes_only):
                raise SystemExit("refusing a value that looks like a credential: " + key)
        *parents, leaf = key.split(".")
        node = target
        for part in parents:
            node = node.setdefault(part, {})
        if leaf in ("witnesses", "blockers", "notes") and not isinstance(value, list):
            node.setdefault(leaf, []).append(value)
        else:
            node[leaf] = value
    if card_id != "environment" and target["status"] not in STATUSES:
        raise SystemExit("status must be one of " + ", ".join(sorted(STATUSES)))


def ready(ledger):
    cards = ledger["cards"]
    return [cid for wave in ledger["waves"] for cid in wave
            if cards[cid]["status"] == "pending"
            and all(cards[dep]["status"] == "done" for dep in cards[cid]["deps"])]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "set", "next"])
    parser.add_argument("card", nargs="?")
    parser.add_argument("pairs", nargs="*")
    args = parser.parse_args()
    existing = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else None
    if args.command == "next":
        print("\n".join(ready(existing)))
        return 0
    ledger = init(existing)
    if args.command == "set":
        assign(ledger, args.card, args.pairs)
    ledger["updated_at"] = now()
    LEDGER.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
