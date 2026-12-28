"""Prepare the CORE-062 Alembic comparison for the existing win Docker slot."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile

import win_docker as win
from v4.intake_main import BOOK, PINS, verify_book


def snapshot(repo):
    verify_book(BOOK)
    paths = ["migrations/env.py", "migrations/versions", "uv.lock", "src/yuki/__init__.py",
             "src/yuki/conversation/__init__.py", "src/yuki/conversation/*_schema.py",
             "src/yuki/asr/__init__.py", "src/yuki/asr/schema.py", "src/yuki/domain/*.py",
             "src/yuki/persistence/__init__.py", "src/yuki/persistence/history_search*.py"]
    audit = BOOK / "audit"
    files = {"audit/" + name: (audit / name).read_bytes()
             for name in ("upstream-sources.json", "alembic-chain.json", "migration-map.json", "upstream-tests.json")}
    objects = json.loads(files["audit/upstream-sources.json"])["files"]
    raw = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", PINS["Yuki"], "--", *paths],
                         capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for entry in archive:
            if not entry.isfile():
                continue
            data = archive.extractfile(entry).read()
            if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != objects[entry.name]:
                raise ValueError("upstream file mismatch: " + entry.name)
            files["upstream/" + entry.name] = data
    for path in ("ci/v4/oracle_0187.py", "tests/harness/migration_replay.py", "ci/v4/run_migrations.py"):
        files[Path(path).name] = (win.ROOT / path).read_bytes()
    files["inputs.json"] = json.dumps({n: win.digest(data) for n, data in files.items()}, sort_keys=True).encode()
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with win.Journal(win.HISTORY) as history, io.BytesIO() as packed:
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        files = snapshot(args.source)
        with tarfile.open(mode="w:gz", fileobj=packed) as archive:
            for n, data in files.items():
                info = tarfile.TarInfo(n)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        command = """set -eu
mkdir -p /tmp/yuki/work /tmp/yuki/home /tmp/yuki/out
cd /tmp/yuki/work
tar -xzf -
python3 -B run_migrations.py """ + win.digest(files["inputs.json"])
        return win.run(image, args.out.resolve(), packed, history, command=command, stage_name="CORE-062:alembic")


if __name__ == "__main__":
    sys.exit(main())
