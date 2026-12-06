"""The binary this run's cargo build reported, with the bytes it had then."""

import hashlib
import json
import os
from pathlib import Path

ROLES = {"ci": "service", "release": "release"}  # the binary each profile's build reports


def cargo_binary(root, profile="ci", name="yuki-core"):
    """The yuki-core binary profile's build of this run reported, by the record ci/check.py names in
    YUKI_RUST_BUILD, under the CARGO_TARGET_DIR the build used, else under root/target; ci/check.py
    runs cargo from root, so a relative CARGO_TARGET_DIR is relative to root. Refused, never found
    elsewhere, when this run has no record, its build made no such binary, or the file at its path no
    longer has the bytes cargo reported."""
    if name != "yuki-core" or profile not in ROLES:
        raise ValueError(f"this run's build records no {name} binary under {profile}")
    record = os.environ.get("YUKI_RUST_BUILD")
    if not record:
        raise FileNotFoundError("no build record: YUKI_RUST_BUILD names none, so no binary is this run's")
    entry = json.loads(Path(record).read_text(encoding="utf-8"))["binaries"].get(ROLES[profile])
    if not entry:
        raise FileNotFoundError(f"this run's build made no {ROLES[profile]} binary")
    target = Path(os.environ.get("CARGO_TARGET_DIR") or "target")
    path = (target if target.is_absolute() else Path(root) / target) / entry["path"]
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
        raise RuntimeError(f"{entry['path']} is not the {ROLES[profile]} binary cargo reported for this run")
    return path


def verified_build(root):
    """The build record YUKI_RUST_BUILD names, for a benchmark that runs its binaries: refused unless
    the manifest.json beside it is a verified ci/check.py run whose artifacts list this record's
    digest, and unless the source the record was built from has the checkout's tree digest. A
    benchmark takes its source from this record, never from the checkout it happens to run in."""
    from ci.source import source_identity
    record = os.environ.get("YUKI_RUST_BUILD")
    if not record:
        raise FileNotFoundError("no build record: YUKI_RUST_BUILD names none")
    path = Path(record)
    data = path.read_bytes()
    manifest = json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("status") != "verified" or (manifest.get("artifacts") or {}).get(path.name) != (
            hashlib.sha256(data).hexdigest()):
        raise RuntimeError(f"{path.name} is not the build record of a verified ci/check.py run")
    build = json.loads(data)
    built = (build.get("source") or {}).get("tree_sha256")
    if not built or built != source_identity(root)["tree_sha256"]:
        raise RuntimeError("the build record's source tree is not this checkout's: it was built from "
                           f"{built or 'an unrecorded source'}, not from the source this benchmark runs")
    return build
