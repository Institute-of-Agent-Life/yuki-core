"""The released Plugin Base 1.4 Host and the released extension plugins it has no record of running, fetched
for this platform and verified before anything runs them.

Every byte comes from a fixed public release URL over HTTPS and is checked before it is kept: the 1.4 main
package against its signed SHA256SUMS (ssh-keygen -Y verify, by the key pinned for 1.4), the Host inside it
against the digest the signed manifest names, and each plugin zip against the digest GitHub reports for it and
the line its release's SHA256SUMS asset holds for it, that asset checked against GitHub's digest first.

Each request and each redirect it follows goes over HTTPS to GitHub's release downloads of yuki-core and
yuki-extensions or the release-asset hosts they redirect to, and the whole fetch has one deadline. A download
stopped short, an interruption included, takes its partial file with it. On Linux the arm64 guest the released
Host runs in is checked before the first download.

  python ci/released_host.py acquire --out DIR [--seconds N]   fetch and verify into DIR; print what it holds
"""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import platform
import shutil
from shutil import rmtree
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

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
# The hops a release download may take, each over HTTPS on the default port: GitHub's release downloads of the
# two repositories, then the hosts GitHub serves release assets from when it redirects them.
RELEASES = tuple(f"/{repository}/releases/download/" for repository in (sc.CORE, sc.EXTENSIONS))
ASSET_HOSTS = ("release-assets.githubusercontent.com", "objects.githubusercontent.com")
BLOCK = 1 << 16
WAIT = 30  # the longest one connect or read may block, so a stalled read ends this long past the deadline at most
SECONDS = 1800  # standalone acquire's deadline, as long as ci/checks.json gives the card


def url(repository, release, asset):
    return f"https://github.com/{repository}/releases/download/{quote(release)}/{quote(asset)}"


def allowed(address):
    """Whether address is a hop a release download may take."""
    parts = urlsplit(address)
    try:
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or port not in (None, 443) or parts.username is not None or parts.password is not None:
        return False
    if parts.hostname == "github.com":
        return (parts.path.startswith(RELEASES) and ".." not in unquote(parts.path).split("/")
                and not parts.query and not parts.fragment)
    return parts.hostname in ASSET_HOSTS


class Hops(HTTPRedirectHandler):
    """Follows a redirect only to a hop allowed() takes."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        sc.require(allowed(newurl), "download", f"a release download was redirected off GitHub's release hosts: "
                                                f"{urlsplit(newurl).scheme}://{urlsplit(newurl).netloc}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urlopen(address, timeout):
    """address's response, every redirect on the way checked by Hops before it is followed."""
    return build_opener(Hops).open(address, timeout=timeout)


def download(address, path, size, digest, deadline):
    """address's bytes at path, once they are size bytes long and hash to digest, fetched by deadline (a
    time.monotonic() value) over allowed() hops only. Whatever stops it short, an interruption included, takes
    the partial file with it; a file already at path is refused and left as it was."""
    sc.require(allowed(address), "download", f"{address} is no fixed public release asset")
    created = False
    try:
        left = deadline - time.monotonic()
        sc.require(left > 0, "deadline", f"no time is left to fetch {path.name}")
        with urlopen(address, min(WAIT, left)) as response, path.open("xb") as target:
            created = True
            sc.require(allowed(response.geturl()), "download", f"{path.name} was served off GitHub's release hosts")
            hasher, written = hashlib.sha256(), 0
            while block := response.read1(BLOCK):
                written += len(block)
                sc.require(written <= size, "download", f"{path.name} is larger than its release says")
                sc.require(time.monotonic() < deadline, "deadline", f"{path.name} was not fetched by the deadline")
                hasher.update(block)
                target.write(block)
        sc.require((written, hasher.hexdigest()) == (size, digest), "download",
                   f"{path.name} differs from the digest its release signed or GitHub reports")
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise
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


def preflight(root, here, emulation, loader=None):
    """What this machine lacks to run here's released Host and plugins, refused by name before any download: on
    Linux, the commands the lock requires (web-fetch runs curl) and, under emulation, the arm64 guest's loader and
    its glibc at the lock's minimum (the released Telegram needs 2.39); natively, the host's own glibc. Returns
    the guest's glibc, or None."""
    if here != "linux":
        return None
    from compat_matrix import GUEST_LOADERS, check_runtime, guest_runtime, load
    lock = load(root)
    missing = [command for command in lock["linux_runtime"]["required_commands"] if shutil.which(command) is None]
    sc.require(not missing, "runtime", f"the released Linux plugins run {', '.join(missing)}, not on PATH here")
    command = loader or [GUEST_LOADERS[TARGET["linux"][1]]]
    try:
        if emulation is None:
            check_runtime(lock)
            return None
        sc.require(shutil.which(command[0]) is not None or Path(command[0]).is_file(), "runtime",
                   f"the {'-'.join(TARGET['linux'])} guest loader {command[0]} is missing")
        return guest_runtime(lock, TARGET["linux"], [], command)
    except ValueError as error:
        if isinstance(error, sc.Refused):
            raise
        raise sc.Refused("runtime", str(error)) from None


def acquire(root, folder, deadline, here=HERE, loader=None):
    """Fetch into folder by deadline (a time.monotonic() value) the released 1.4 Host for here and every released
    plugin pending there, each verified first. Returns {platform, host: {path, sha256, target, emulation, package},
    plugins: {tag: {path, sha256, asset}}}."""
    emulation = runner(here)  # before any download: a Linux host that cannot run arm64 fails here
    preflight(root, here, emulation, loader)
    index = sc.records(root)  # every committed record, each release's SHA256SUMS signed by its pinned key
    lock = sc.build_lock(root)
    signed = sc.verify_signature(root / sc.COMPAT / sc.tag(sc.LATEST), sc.LATEST)
    release = index["core"]["releases"][sc.tag(sc.LATEST)]
    sc.require(signed[MAIN] == release["assets"][MAIN]["sha256"] == lock["stable"]["packages"][MAIN]["sha256"],
               "signature", f"{MAIN} is not the package 1.4's signed SHA256SUMS names")
    package = download(url(sc.CORE, sc.tag(sc.LATEST), MAIN), folder / MAIN, release["assets"][MAIN]["size"],
                       signed[MAIN], deadline)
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
                        assets["SHA256SUMS"]["size"], assets["SHA256SUMS"]["sha256"], deadline)
        sc.require(sc.sums(sums.read_bytes()).get(asset) == assets[asset]["sha256"], "download",
                   f"{name}'s SHA256SUMS does not name {asset} by the digest GitHub reports")
        path = download(url(sc.EXTENSIONS, name, asset), folder / asset, assets[asset]["size"],
                        assets[asset]["sha256"], deadline)
        plugins[name] = {"path": str(path), "sha256": assets[asset]["sha256"], "asset": asset}
    package = {"name": MAIN, "sha256": signed[MAIN], "signer_sha256": sc.SIGNERS[sc.LATEST]}
    return {"platform": here, "host": {"path": str(host), "sha256": want, "target": "-".join(TARGET[here]),
                                       "emulation": emulation, "package": package},
            "plugins": plugins}


def staging():
    """A new folder for the released bytes, made in the controlled TMPDIR by name: mkdtemp() left to itself
    falls back to a system folder outside the controlled roots when TMPDIR is unset."""
    parent = os.environ.get("TMPDIR")
    sc.require(bool(parent) and Path(parent).is_dir(), "tmpdir",
               "no controlled TMPDIR to fetch the released bytes into")
    return Path(tempfile.mkdtemp(prefix="released-host-", dir=parent))


def remove(folder, report):
    """Remove folder and all it holds. True when that failed, the reason handed to report."""
    try:
        rmtree(folder)
    except OSError as error:
        report(f"{folder} was not removed: {type(error).__name__}: {error}")
        return True
    return False


@contextmanager
def fetched(root, deadline, report, here=HERE):
    """acquire() into a new folder of the controlled TMPDIR. Yields the path of an inputs.json naming what the
    folder holds, and those inputs. The folder goes when the block ends, however it ends; a removal that fails
    goes to report, and fails a block that had not failed already."""
    folder = staging()
    try:
        inputs = acquire(root, folder, deadline, here)
        named = folder / "inputs.json"
        named.write_text(json.dumps(inputs), encoding="utf-8")
        yield named, inputs
    finally:
        left = remove(folder, report)
    sc.require(not left, "cleanup", f"{folder.name} and the released bytes in it were not removed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("acquire")
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--seconds", type=float, default=SECONDS, help="the whole fetch's deadline")
    args = parser.parse_args(argv)
    out = args.out.resolve()
    deadline = time.monotonic() + args.seconds
    out.mkdir(parents=True, exist_ok=False)
    try:
        inputs = acquire(ROOT, out, deadline)
    except BaseException:
        remove(out, lambda text: print(text, file=sys.stderr))
        raise
    print(json.dumps(inputs, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
