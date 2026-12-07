"""The released Plugin Base 1.4 Host and the released extension plugins it has no record of running, fetched
for this platform and verified before anything runs them.

Every byte comes from a fixed public release URL over HTTPS and is checked before it is kept: the 1.4 main
package against its signed SHA256SUMS (ssh-keygen -Y verify, by the key pinned for 1.4), the Host inside it
against the digest the signed manifest names, and each plugin zip against the digest GitHub reports for it and
the line its release's SHA256SUMS asset holds for it, that asset checked against GitHub's digest first.

  python ci/released_host.py acquire --out DIR    fetch and verify into DIR; print what it holds
"""

import argparse
import hashlib
import json
import platform
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stable_contract as sc  # noqa: E402
from verify_dist import binary_target  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
HERE = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}[platform.system()]
MAIN = f"yuki-plugin-base-{sc.LATEST}.zip"
# Where the 1.4 main package holds each platform's Host.
HOST_MEMBER = {"linux": "evidence/assets/linux/yuki-core", "macos": "evidence/assets/macos/yuki-core",
               "windows": "evidence/assets/windows/yuki-core.exe"}
# What each platform's Host and plugins are built for, as the releases name them.
TARGET = {"linux": ("linux", "arm64"), "macos": ("darwin", "arm64"), "windows": ("windows", "x86_64")}


def url(repository, release, asset):
    return f"https://github.com/{repository}/releases/download/{quote(release)}/{quote(asset)}"


def download(address, path, size, digest):
    """address's bytes at path, once they are size bytes long and hash to digest; nothing is kept otherwise."""
    sc.require(address.startswith("https://github.com/Institute-of-Agent-Life/"), "download",
               f"{address} is no fixed public release asset")
    hasher, written = hashlib.sha256(), 0
    with urlopen(address, timeout=120) as response, path.open("xb") as target:
        while block := response.read(1 << 20):
            written += len(block)
            sc.require(written <= size, "download", f"{path.name} is larger than its release says")
            hasher.update(block)
            target.write(block)
    if (written, hasher.hexdigest()) != (size, digest):
        path.unlink()
        raise sc.Refused("download", f"{path.name} differs from the digest its release signed or GitHub reports")
    return path


def pending(lock, here):
    """The released plugins whose bytes for here no record ran on the released 1.4 Host."""
    return sorted(p["tag"] for p in lock["consumers"]["released_plugins"]
                  if p["on_latest"].get(here, {}).get("status") == "pending")


def runner(here):
    """How this machine runs here's released executables: natively (None), or on x86_64 Linux through a fixed
    qemu-aarch64 binfmt handler, since the Linux Host and plugins were released for linux-arm64 only."""
    if here != "linux":
        return None
    from compat_matrix import consumer_target
    return consumer_target({"platforms": {"-".join(TARGET["linux"]): {}}})[1]


def acquire(root, folder, here=HERE):
    """Fetch into folder the released 1.4 Host for here and every released plugin pending there, each verified
    first. Returns {platform, host: {path, sha256, target, emulation, package}, plugins: {tag: {path, sha256,
    asset}}}."""
    emulation = runner(here)  # before any download: a Linux host that cannot run arm64 fails here
    index = sc.records(root)  # every committed record, each release's SHA256SUMS signed by its pinned key
    lock = sc.build_lock(root)
    signed = sc.verify_signature(root / sc.COMPAT / sc.tag(sc.LATEST), sc.LATEST)
    release = index["core"]["releases"][sc.tag(sc.LATEST)]
    sc.require(signed[MAIN] == release["assets"][MAIN]["sha256"] == lock["stable"]["packages"][MAIN]["sha256"],
               "signature", f"{MAIN} is not the package 1.4's signed SHA256SUMS names")
    package = download(url(sc.CORE, sc.tag(sc.LATEST), MAIN), folder / MAIN, release["assets"][MAIN]["size"],
                       signed[MAIN])
    want = lock["stable"]["packages"]["host-" + here]["sha256"]
    with zipfile.ZipFile(package) as archive:
        data = archive.read(HOST_MEMBER[here])
        evidence = json.loads(archive.read("evidence/evidence.json"))
    sc.require(hashlib.sha256(data).hexdigest() == want == evidence["assets"]["host-" + here]["sha256"], "host",
               f"the {here} Host in {MAIN} is not the one 1.4's signed manifest names")
    sc.require(binary_target(data) == TARGET[here], "host", f"the {here} Host is built for {binary_target(data)}")
    host = folder / Path(HOST_MEMBER[here]).name
    host.write_bytes(data)
    host.chmod(0o755)
    package.unlink()  # the Host is all this check runs from it
    plugins = {}
    for name in pending(lock, here):
        assets = index["extensions"]["releases"][name]["assets"]
        (asset,) = [a for a in assets if sc.platform_of(a) == here]
        sums = download(url(sc.EXTENSIONS, name, "SHA256SUMS"), folder / f"{name.replace('/', '-')}.SHA256SUMS",
                        assets["SHA256SUMS"]["size"], assets["SHA256SUMS"]["sha256"])
        sc.require(sc.sums(sums.read_bytes()).get(asset) == assets[asset]["sha256"], "download",
                   f"{name}'s SHA256SUMS does not name {asset} by the digest GitHub reports")
        path = download(url(sc.EXTENSIONS, name, asset), folder / asset, assets[asset]["size"],
                        assets[asset]["sha256"])
        plugins[name] = {"path": str(path), "sha256": assets[asset]["sha256"], "asset": asset}
    package = {"name": MAIN, "sha256": signed[MAIN], "signer_sha256": sc.SIGNERS[sc.LATEST]}
    return {"platform": here, "host": {"path": str(host), "sha256": want, "target": "-".join(TARGET[here]),
                                       "emulation": emulation, "package": package},
            "plugins": plugins}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("acquire").add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    print(json.dumps(acquire(ROOT, args.out.resolve()), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
