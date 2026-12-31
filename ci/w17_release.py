"""Recheck EXT-082's retained archive on ssh win without launching installers.

python3 -B ci/w17_release.py --run /path/to/backend-run --out artifacts/ci/release-01
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import zipfile

UPSTREAM = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def unique(pairs):
    result = {}
    for name, value in pairs:
        check(name not in result, "duplicate " + name)
        result[name] = value
    return result


def replay(bundle, witness, inventory):
    check(sha(bundle) == witness["candidate_sha256"], "wrong release")
    check(inventory["commit"] == UPSTREAM, "wrong upstream")
    with zipfile.ZipFile(io.BytesIO(bundle)) as package:
        assets = unique((name.removeprefix("deployment/"), package.read(name))
                        for name in package.namelist() if name.startswith("deployment/"))
    check(set(assets) == set(inventory["release_assets"]), "asset set")
    manifest = assets.pop("yuki-release.json")
    metadata = json.loads(manifest, object_pairs_hook=unique)
    package_sums = assets.pop("SHA256SUMS")
    checksums = package_sums.decode().splitlines()
    observed = {name: sha(body) for name, body in assets.items()}
    check(metadata["revision"] == UPSTREAM and metadata["sha256"] == observed, "metadata")
    observed["yuki-release.json"] = sha(manifest)
    check(sorted(checksums) == sorted(h + "  " + n for n, h in observed.items()), "sums")
    observed["SHA256SUMS"] = sha(package_sums)
    prefix = "yuki-4.2.1-deploy"
    with zipfile.ZipFile(io.BytesIO(assets[prefix + ".zip"])) as archive:
        zipped = unique((entry.filename.rstrip("/"), None if entry.is_dir() else sha(archive.read(entry)))
                        for entry in archive.infolist())
    with tarfile.open(fileobj=io.BytesIO(assets[prefix + ".tar.gz"]), mode="r:gz") as archive:
        tarred = {}
        for member in archive:
            check(member.isfile() or member.isdir(), "unexpected archive type")
            check(member.name not in tarred, "duplicate member")
            tarred[member.name] = None if member.isdir() else sha(archive.extractfile(member).read())
    check(zipped == tarred, "ZIP and tar differ")
    installed = witness["deployment"]["installed"]
    check({k: v for k, v in zipped.items() if v is not None} ==
          {prefix + "/" + k: v for k, v in installed.items()}, "installed files")
    for folder in inventory["empty_dirs"]:
        check(zipped[prefix + "/" + folder] is None, folder)
    for file in ("install.sh", "install.ps1", "docker-compose.yml"):
        check(installed[file] == observed[file], file)
    check(installed[".env.example"] == observed["default.env.example"], "environment")
    check(b"tavily" not in assets["default.env.example"].lower(), "retired setting")
    return dict(upstream=UPSTREAM, archive=sha(bundle), members=zipped,
                assets=observed, deployed=False, scope="archive contents and installed bytes")


def guest():
    inputs = json.loads(Path("inputs.json").read_bytes())
    for name, h in inputs.items():
        check(sha(Path(name).read_bytes()) == h, name)
    def read(name):
        return json.loads(Path(name).read_bytes(), object_pairs_hook=unique)
    witness = read("witness.json")
    result = replay(Path("candidate.zip").read_bytes(), witness, read("inventory.json"))
    altered = json.loads(json.dumps(witness))
    altered["deployment"]["installed"]["install.sh"] = "0" * 64
    try:
        replay(Path("candidate.zip").read_bytes(), altered, read("inventory.json"))
    except ValueError as error:
        check(str(error) == "installed files", "unexpected rejection")
    else:
        raise ValueError("altered witness accepted")
    result["inputs"] = inputs
    Path("/tmp/yuki/out/replay.json").write_text(json.dumps(result, sort_keys=True))


def launch():
    import win_docker as win
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with win.Journal(win.HISTORY) as history, io.BytesIO() as stream:
        root = args.run / "EXT-082"
        manifest = json.loads((root / "manifest.json").read_bytes())
        check(manifest["phase"] == "acceptance" and manifest["card_status"] == "PASS", "producer")
        witness = (root / "immutable-consumer-witness.json").read_bytes()
        check(sha(witness) == manifest["files"]["immutable-consumer-witness.json"], "witness")
        files = {"witness.json": witness, "candidate.zip": (root / "packages/candidate.zip").read_bytes(),
                 "driver.py": Path(__file__).read_bytes(),
                 "inventory.json": (win.ROOT / "docs/taskbook/main/audit/public-coverage.json").read_bytes()}
        check(sha(files["candidate.zip"]) == json.loads(witness)["candidate_sha256"], "archive")
        files["inputs.json"] = json.dumps({n: sha(d) for n, d in files.items()}).encode()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        command = f"""set -eu
mkdir -p /tmp/yuki/work /tmp/yuki/out
cd /tmp/yuki/work
tar -xzf -
echo '{sha(files["inputs.json"])}  inputs.json' | sha256sum -c - >&2
python3 -B driver.py --guest
"""
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        return win.run(image, args.out.resolve(), stream, history, command=command, stage_name="W17:release")


if __name__ == "__main__":
    if sys.argv[1:] == ["--guest"]:
        guest()
    else:
        sys.exit(launch())
