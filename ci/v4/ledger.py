"""v4.1 execution ledger: one entry per card, derived from the taskbook audit files.

python ci/v4/ledger.py init
python ci/v4/ledger.py set CORE-059 status=done commit=<sha> ci.win-docker.status=verified
python ci/v4/ledger.py next          # cards whose direct prerequisites are all done

Only the fields below can be set, and nothing that looks like a credential is written.
Every update reads, changes and replaces the file under one lock.
"""

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TASKBOOK = ROOT / "docs/taskbook/v4.1"
LEDGER = TASKBOOK / "execution-ledger.json"
REPOS = {"CORE": "yuki-core", "EXT": "yuki-extensions", "DESK": "Yuki-Desktop"}
STATUSES = {"pending", "in_progress", "blocked", "done"}
# Older receipts stay readable. New cards have just the current merge gate and its host.
CI_PLATFORMS = ("win-docker", "macos", "windows@hjw-D", "linux@hjw-D")
K16_HOSTS = ("win", "mac", "hjw")
K16_FIELDS = ("pre_stage", "post_stage", "peak_observed", "post_cleanup")
LISTS = ("witnesses", "blockers", "notes")
# Settable card fields, as dotted paths. A digest is allowed only where a digest belongs.
CARD_FIELDS = {"status", "commit", "pr", "merged", "started_at", "finished_at", *LISTS,
               *(f"ci.{p}.{f}" for p in CI_PLATFORMS for f in ("status", "receipt_sha256", "run")),
               *(f"k16.{h}.{f}" for h in K16_HOSTS for f in K16_FIELDS)}
DIGEST_FIELD = re.compile(r"(^|\.)(commit|base|head|[a-z_]*_commit|[a-z_]*sha256)$")
CREDENTIAL_KEY = re.compile(r"key|token|secret|passw|credential|auth|bearer|cookie|session", re.I)
CREDENTIAL_VALUE = re.compile(
    r"sk-[A-Za-z0-9_\-]{8,}"                    # provider API keys
    r"|\b[0-9a-f]{32,}\b"                        # bare digests outside digest fields
    r"|\b(?=[A-Za-z0-9_+/=]*\d)(?=[A-Za-z0-9_+/=]*[A-Za-z])[A-Za-z0-9_+/=]{24,}"  # unbroken key-like runs
    r"|[a-z][a-z0-9+.\-]*://[^/\s:@]*:[^/\s@]+@"   # a URI carrying a password
    r"|bearer\s|api[_-]?key|token=|password", re.I)
SHA = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
CI_STATUSES = {"not_run", "running", "verified", "failed", "skipped"}


def is_time(value):
    try:
        return isinstance(value, str) and datetime.datetime.fromisoformat(value) is not None
    except ValueError:
        return False


def count(value):
    return value is None or (type(value) is int and value >= 0)


# The shape each card field must have, so a wrong value cannot be filed under a trusted name.
FIELD_TYPES = {
    "status": lambda v: v in STATUSES,
    "commit": lambda v: v is None or (isinstance(v, str) and re.fullmatch(r"[0-9a-f]{40}", v) is not None),
    "pr": lambda v: v is None or (type(v) is int and v > 0),
    "merged": lambda v: type(v) is bool,
    "started_at": lambda v: v is None or is_time(v),
    "finished_at": lambda v: v is None or is_time(v),
    **{name: lambda v: isinstance(v, list) and all(isinstance(i, str) for i in v) for name in LISTS},
    **{f"ci.{p}.status": lambda v: v in CI_STATUSES for p in CI_PLATFORMS},
    **{f"ci.{p}.receipt_sha256": lambda v: v is None or (isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v))
       for p in CI_PLATFORMS},
    **{f"ci.{p}.run": lambda v: v is None or isinstance(v, str) for p in CI_PLATFORMS},
    **{f"k16.{h}.{f}": count for h in K16_HOSTS for f in K16_FIELDS},
}


def check_card(card_id, entry):
    """Every settable field on a card has its shape; nothing unknown sits under ci or k16."""
    flat = {key: value for key, value in entry.items() if key in FIELD_TYPES}
    for group in ("ci", "k16"):
        for name, fields in entry.get(group, {}).items():
            flat.update({f"{group}.{name}.{field}": value for field, value in fields.items()})
    for path, value in flat.items():
        check = FIELD_TYPES.get(path)
        if check is None or not check(value):
            raise SystemExit(f"{card_id}: {path} has the wrong shape: {value!r}")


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
        "ci": {},
        "k16": {},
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
        entry["ci"].setdefault("win-docker", {"status": "not_run", "receipt_sha256": None})
        entry["k16"].setdefault("win", {"peak_observed": None, "post_cleanup": None})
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


def check_entry(key, value):
    """Refuse a credential-like key anywhere, and a credential-like value outside digest fields."""
    if any(CREDENTIAL_KEY.search(part) for part in key.split(".")):
        raise SystemExit("refusing a credential-like field name: " + key)
    if DIGEST_FIELD.search(key) and (value is None or (isinstance(value, str) and SHA.match(value))):
        return
    if CREDENTIAL_VALUE.search(json.dumps(value, ensure_ascii=False)):
        raise SystemExit("refusing a value that looks like a credential or bare digest: " + key)


def check_tree(node, prefix=""):
    """The whole ledger, keys and values, before it is written."""
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, (dict, list)):
                if CREDENTIAL_KEY.search(key):
                    raise SystemExit("refusing a credential-like field name: " + path)
                check_tree(value, path)
            else:
                check_entry(path, value)
    elif isinstance(node, list):
        for value in node:
            check_tree(value, prefix) if isinstance(value, (dict, list)) else check_entry(prefix, value)


def assign(ledger, card_id, pairs):
    if card_id == "environment":
        target = ledger["environment"]
    elif card_id in ledger["cards"]:
        target = ledger["cards"][card_id]
    else:
        raise SystemExit("unknown card: " + str(card_id))
    for pair in pairs:
        key, _, raw = pair.partition("=")
        value = parse_value(raw)
        if card_id != "environment" and key not in CARD_FIELDS:
            raise SystemExit("not a settable card field: " + key)
        if card_id != "environment" and key not in LISTS and not FIELD_TYPES[key](value):
            raise SystemExit(f"{key} has the wrong shape: {value!r}")
        check_entry(key, value)
        *parents, leaf = key.split(".")
        node = target
        for part in parents:
            node = node.setdefault(part, {})
        if leaf in LISTS and not isinstance(value, list):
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


@contextlib.contextmanager
def locked(path):
    """An exclusive lock on a sibling file, held across read, change and replace."""
    with open(path.with_name(path.name + ".lock"), "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def replace(path, text):
    """Write beside the target and rename over it, so a crash leaves the old or the new file."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init", "set", "next"])
    parser.add_argument("card", nargs="?")
    parser.add_argument("pairs", nargs="*")
    parser.add_argument("--file", type=Path, default=LEDGER)
    args = parser.parse_args()
    path = args.file
    with locked(path):
        existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if args.command == "next":
            print("\n".join(ready(existing)))
            return 0
        ledger = init(existing)
        if args.command == "set":
            assign(ledger, args.card, args.pairs)
        ledger["updated_at"] = now()
        check_tree(ledger)
        for card_id, entry in ledger["cards"].items():
            check_card(card_id, entry)
        replace(path, json.dumps(ledger, indent=2, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
