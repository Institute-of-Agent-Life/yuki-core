"""Acquire and verify the immutable public inputs for the native consumer matrix."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from urllib.parse import urlsplit
from urllib.request import urlopen
import zipfile

from verify_dist import native_target
from verify_base import verify_base

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ci/v4"))
import budget  # noqa: E402


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load(root):
    lock = json.loads((root / "ci/compat-lock.json").read_bytes())
    if lock["format"] != 1 or lock["minimum_protocol_version"] != "1.0":
        raise ValueError("unsupported compatibility lock")
    return lock


def older(version, required):
    return tuple(map(int, version.split("."))) < tuple(map(int, required.split(".")))


def check_runtime(lock, emulation=None):
    """The host's runtime for the original Linux packages. Under emulation the packages run on
    the guest's glibc, which guest_runtime() checks once they are unpacked; the host's says nothing."""
    target = "-".join(native_target())
    if not target.startswith("linux-"):
        return {"target": target}
    version = None
    if emulation is None:
        name, version = platform.libc_ver()
        required = lock["linux_runtime"]["minimum_glibc"]
        if name != "glibc" or older(version, required):
            raise ValueError(
                f"original Telegram Linux packages require glibc {required}; found {name} {version}"
            )
    elif emulation.get("emulator") == "docker-desktop":
        guest_runtime(lock, ("linux", "arm64"), [])
    curl = shutil.which("curl")
    if curl is None:
        raise ValueError("original Telegram Linux packages require curl on PATH")
    return {"target": target, "glibc": version, "curl": curl}


GUEST_LOADERS = {"arm64": "/lib/ld-linux-aarch64.so.1"}


def guest_runtime(lock, target, binaries, loader=None):
    """Under emulation, ask the guest's own loader, through the emulator, for its glibc, and have it
    resolve every verified binary: the glibc must reach the lock's minimum and no library may be
    missing. Returns the guest's glibc version."""
    command = loader or [GUEST_LOADERS[target[1]]]
    required = lock["linux_runtime"]["minimum_glibc"]
    try:
        answer = subprocess.run([*command, "--version"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"the {'-'.join(target)} guest loader did not run: {error}") from None
    found = re.search(r"release version (\d+(?:\.\d+)+)", answer.stdout)
    if answer.returncode or not found:
        raise ValueError(f"the {'-'.join(target)} guest loader did not report its glibc")
    if older(found.group(1), required):
        raise ValueError(f"original packages require glibc {required}; the guest has {found.group(1)}")
    for binary in binaries:
        listed = subprocess.run([*command, "--list", str(binary)], capture_output=True, text=True,
                                timeout=120)
        if listed.returncode or "not found" in listed.stdout + listed.stderr:
            raise ValueError(f"the {'-'.join(target)} guest cannot resolve {Path(binary).name}")
    return found.group(1)


def asset_path(asset, *, cache=None):
    """Where a public input is kept: in the cache of this host's controlled environment, beside uv's and
    pip's, where K16 measures it and where a run whose checkout is read-only, as in a container, can still
    write. prepare_asset() downloads into it and original_assets() reads from it."""
    if not re.fullmatch(r"[a-f0-9]{64}", asset["sha256"]):
        raise ValueError("invalid asset digest")
    if Path(asset["name"]).name != asset["name"]:
        raise ValueError("invalid asset name")
    if cache is None:
        cache = budget.host(budget.load_roots())["env_root"] / budget.COMPAT_CACHE
    return cache / asset["sha256"] / asset["name"]


def verify_asset(path, asset):
    if path.stat().st_size != asset["size"] or sha(path) != asset["sha256"]:
        raise ValueError("immutable input differs: " + asset["name"])
    return path


def prepare_asset(asset, *, cache=None):
    path = asset_path(asset, cache=cache)
    if path.exists():
        return verify_asset(path, asset)
    url = urlsplit(asset["url"])
    fixed_release = (
        url.hostname == "github.com"
        and url.path.startswith("/Institute-of-Agent-Life/")
        and "/releases/download/" in url.path
    )
    fixed_commit = url.hostname == "raw.githubusercontent.com" and re.fullmatch(
        r"/Institute-of-Agent-Life/yuki-extensions/[a-f0-9]{40}/artifacts/EXT-004/original-activity-17/(macos|linux|windows)\.zip",
        url.path,
    )
    if (
        url.scheme != "https"
        or url.username
        or url.password
        or url.query
        or url.fragment
        or not (fixed_release or fixed_commit)
        or not 0 < asset["size"] <= 100_000_000
    ):
        raise ValueError("input must identify a fixed public asset")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="download-", dir=path.parent) as temporary:
        staged = Path(temporary) / asset["name"]
        with urlopen(asset["url"], timeout=45) as response, staged.open("xb") as target:
            remaining = asset["size"] + 1
            while remaining:
                block = response.read(min(1024 * 1024, remaining))
                if not block:
                    break
                target.write(block)
                remaining -= len(block)
        verify_asset(staged, asset)
        staged.replace(path)
    return path


BINFMT = Path("/proc/sys/fs/binfmt_misc")
QEMU = {"arm64": "aarch64"}  # published arch name -> qemu's


def globally_enabled(handlers):
    """binfmt_misc runs no handler at all while its global status is disabled."""
    try:
        return (Path(handlers) / "status").read_text(encoding="utf-8").split() == ["enabled"]
    except OSError:
        return False


def consumer_target(lock, native=None, handlers=BINFMT):
    """The published (system, arch) whose original consumers this host runs, and how: (target,
    None) when the lock publishes the host's own target. Otherwise, on Linux only, a published Linux
    target whose qemu binfmt handler is registered, enabled and fixed (F) while binfmt_misc itself is
    enabled, so the kernel opened the emulator at registration and runs it in every mount namespace;
    the second value then names it.
    Plugin Base 1.0.0 and Telegram 0.1.0 were published for linux-arm64, not linux-x86_64."""
    system, arch = native or native_target()
    if f"{system}-{arch}" in lock["platforms"]:
        return (system, arch), None
    for name in sorted(lock["platforms"]) if system == "linux" else ():
        published, other = name.split("-", 1)
        entry = Path(handlers) / ("qemu-" + QEMU.get(other, other))
        try:
            lines = entry.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        flags = [line.split(":", 1)[1] for line in lines if line.startswith("flags:")]
        if (published == system and lines[:1] == ["enabled"] and len(flags) == 1 and "F" in flags[0]
                and globally_enabled(handlers)):
            return (published, other), {"host": f"{system}-{arch}", "emulator": entry.name}
    # Docker Desktop can run ARM binaries without exposing its VM's binfmt_misc registry.
    # Selection only has the platform list. Preflight uses the full runtime lock.
    # original_assets() also resolves every verified guest binary with this loader.
    if (native is None and handlers == BINFMT and (system, arch) == ("linux", "x86_64")
            and "linux-arm64" in lock["platforms"] and os.environ.get("YUKI_V4_HOST") == "win"
            and Path("/.dockerenv").is_file() and not (BINFMT / "status").exists()):
        with Path(GUEST_LOADERS["arm64"]).open("rb") as handle:
            elf = handle.read(20)
        if elf[:6] != b"\x7fELF\x02\x01" or elf[18:20] != b"\xb7\x00":
            raise ValueError("expected the AArch64 guest loader")
        return ("linux", "arm64"), {"host": "linux-x86_64", "emulator": "docker-desktop"}
    raise ValueError(f"no published consumer for {system}-{arch}, and no enabled fixed emulator "
                     f"for a published {system} target")


def prepare(root=ROOT):
    lock = load(root)
    target, emulation = consumer_target(lock)
    check_runtime(lock, emulation)
    selected = lock["platforms"]["-".join(target)]
    assets = [
        lock["signer"],
        selected["base"],
        selected["stable"],
        selected["candidate"],
    ]
    return {asset["name"]: str(prepare_asset(asset)) for asset in assets}


def original_assets(root, work):
    lock = load(root)
    target, emulation = consumer_target(lock)
    check_runtime(lock, emulation)
    platform = "-".join(target)
    selected = lock["platforms"][platform]
    key = verify_asset(asset_path(lock["signer"]), lock["signer"])
    base = verify_asset(asset_path(selected["base"]), selected["base"])
    manifest = verify_base(base, key, selected["base"]["sha256"], lock["base_commit"], target)
    host = work / Path(manifest["binary"]).name
    with zipfile.ZipFile(base) as archive:
        host.write_bytes(archive.read(manifest["binary"]))
    host.chmod(0o755)
    packages = {}
    for variant in ("stable", "candidate"):
        asset = selected[variant]
        archive = verify_asset(asset_path(asset), asset)
        destination = work / variant
        destination.mkdir()
        prefix = "evidence/native/packages/" if variant == "candidate" else ""
        with zipfile.ZipFile(archive) as bundle:
            package = json.loads(bundle.read(prefix + "package-manifest.json"))
            if package["version"] != lock[variant + "_version"]:
                raise ValueError("unexpected consumer version")
            if not package["commands"] or any(
                c["exit_code"] for c in package["commands"]
            ):
                raise ValueError("consumer has failing build checks")
            for name, expected in package["artifacts"].items():
                if Path(name).name != name:
                    raise ValueError("invalid consumer member")
                data = bundle.read(prefix + name)
                if hashlib.sha256(data).hexdigest() != expected:
                    raise ValueError("consumer member differs: " + name)
                (destination / name).write_bytes(data)
            dependencies = tomllib.loads(
                (destination / "Cargo.lock").read_text(encoding="utf-8")
            )["package"]
            sdk = [p for p in dependencies if p["name"] == "yuki-plugin-sdk"]
            if (
                len(sdk) != 1
                or sdk[0]["version"] != lock[variant + "_sdk"]
                or sdk[0]["checksum"] != lock[variant + "_sdk_sha256"]
            ):
                raise ValueError("consumer SDK differs from the original lock")
            binary = destination / (
                "yuki-telegram.exe"
                if platform.startswith("windows")
                else "yuki-telegram"
            )
            binary.chmod(0o755)
        packages[variant] = {"binary": binary, "manifest": package, "asset": asset}
    guest = None
    if emulation is not None:
        guest = guest_runtime(lock, target, [host, *(p["binary"] for p in packages.values())])
    return lock, selected, host, packages, {"target": platform, "emulation": emulation, "guest_glibc": guest}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare"])
    parser.parse_args()
    print(json.dumps(prepare(), indent=2))
