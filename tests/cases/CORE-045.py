"""Four real immutable consumer/Host combinations, including isolated negative peers."""

import copy
import sys
import tempfile
from pathlib import Path
from unittest import mock

from tests.peers.base.consumer_matrix import replay
from tests.harness.cargo_target import cargo_binary


def handler(directory, name, *lines, status="enabled"):
    """A binfmt_misc directory as the kernel lists it: its global status and one entry."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "status").write_text(status + "\n", encoding="utf-8")
    if name:
        (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory


GUEST = """import sys
version, missing = sys.argv[1], sys.argv[2]
if sys.argv[3] == "--version":
    if version == "fail":
        sys.exit(1)
    print(f"ld.so (Ubuntu GLIBC {version}-0ubuntu8.12) stable release version {version}.")
else:
    print("\\tlibc.so.6 => /lib/aarch64-linux-gnu/libc.so.6")
    if missing != "-":
        print(f"\\t{missing} => not found")
"""


def targets(ctx, consumer_target, check_runtime, guest_runtime):
    """The published platform each host runs the original consumers on: its own when the lock
    publishes it, else on Linux a published Linux one an enabled, fixed emulator runs; and under
    emulation the guest's own loader, never the host's glibc, decides whether they can run."""
    three = {"platforms": dict.fromkeys(["darwin-arm64", "linux-arm64", "windows-x86_64"], {}),
             "linux_runtime": {"minimum_glibc": "2.39"}}
    four = {**three, "platforms": {**three["platforms"], "linux-x86_64": {}}}
    enabled = ["enabled", "interpreter /usr/libexec/qemu-binfmt/aarch64-binfmt-P", "flags: POF"]
    none = handler(ctx.working / "binfmt-none", None)
    qemu = handler(ctx.working / "binfmt-qemu", "qemu-aarch64", *enabled)
    for native in (("darwin", "arm64"), ("windows", "x86_64"), ("linux", "arm64")):
        ctx.equal(
            "-".join(native) + " runs its own published consumers",
            consumer_target(three, native, none),
            (native, None),
        )
    ctx.equal(
        "a host whose own target is published runs it natively even with an emulator",
        consumer_target(four, ("linux", "x86_64"), qemu),
        (("linux", "x86_64"), None),
    )
    ctx.equal(
        "linux-x86_64 runs the published linux-arm64 consumers through an enabled emulator",
        consumer_target(three, ("linux", "x86_64"), qemu),
        (("linux", "arm64"), {"host": "linux-x86_64", "emulator": "qemu-aarch64"}),
    )
    refused = {
        "without an emulator": none,
        "with a disabled emulator": handler(
            ctx.working / "binfmt-off", "qemu-aarch64", "disabled", *enabled[1:]),
        "with binfmt_misc disabled for every format": handler(
            ctx.working / "binfmt-global", "qemu-aarch64", *enabled, status="disabled"),
        "with an emulator the kernel did not open at registration": handler(
            ctx.working / "binfmt-path", "qemu-aarch64", *enabled[:2], "flags: PO"),
    }
    for case, handlers in refused.items():
        ctx.rejects(
            "linux-x86_64 has no published consumer " + case,
            ValueError,
            lambda handlers=handlers: consumer_target(three, ("linux", "x86_64"), handlers),
        )
    ctx.rejects(
        "darwin-x86_64 has no published consumer on another system, emulator or not",
        ValueError,
        lambda: consumer_target(three, ("darwin", "x86_64"), qemu),
    )
    loader = ctx.working / "guest-loader.py"
    loader.write_text(GUEST, encoding="utf-8")
    binaries = [ctx.working / "yuki-base", ctx.working / "yuki-telegram"]

    def guest(version, missing="-"):
        return guest_runtime(three, ("linux", "arm64"), binaries,
                             [sys.executable, str(loader), version, missing])

    ctx.equal("the guest loader reports the guest's glibc and resolves every binary",
              guest("2.39"), "2.39")
    for case, call in {
        "a guest glibc older than the lock's minimum": lambda: guest("2.36"),
        "a library the guest cannot resolve": lambda: guest("2.39", "libstdc++.so.6"),
        "a guest loader that does not answer": lambda: guest("fail"),
    }.items():
        ctx.rejects("emulated consumers are refused with " + case, ValueError, call)
    with mock.patch("compat_matrix.native_target", return_value=("linux", "x86_64")), \
            mock.patch("compat_matrix.platform.libc_ver", return_value=("glibc", "2.36")), \
            mock.patch("compat_matrix.shutil.which", return_value="/usr/bin/curl"):
        emulation = {"host": "linux-x86_64", "emulator": "qemu-aarch64"}
        ctx.equal("under emulation the host's own glibc does not decide",
                  check_runtime(three, emulation)["glibc"], None)
        ctx.rejects("natively the host's glibc still decides", ValueError,
                    lambda: check_runtime(three))


def run(ctx):
    sys.path.insert(0, str(ctx.root / "ci"))
    import compat_matrix
    from compat_matrix import (
        asset_path,
        check_runtime,
        load,
        original_assets,
        sha,
        verify_asset,
    )
    from source import source_identity

    targets(ctx, *(getattr(compat_matrix, name, None)
                   for name in ("consumer_target", "check_runtime", "guest_runtime")))
    lock, selected, stable_host, consumers, target = original_assets(ctx.root, ctx.working)
    changed = copy.deepcopy(selected["stable"])
    changed["sha256"] = "0" * 64
    ctx.rejects(
        "changed published bytes are rejected",
        ValueError,
        lambda: verify_asset(asset_path(ctx.root, selected["stable"]), changed),
    )
    candidate = (
        cargo_binary(ctx.root, profile="release")
    )
    current = source_identity(ctx.root)
    native = check_runtime(lock, target["emulation"])["target"]
    cells = {}
    for host_version, host in [("stable", stable_host), ("candidate", candidate)]:
        for consumer_version, consumer in consumers.items():
            label = host_version + "-host_" + consumer_version + "-plugin"
            results = {}
            for scenario in ("confirmed", "lost-second"):
                with tempfile.TemporaryDirectory(prefix="yuki-compat-") as temporary:
                    result = replay(
                        host,
                        consumer["binary"],
                        ctx.output / (label + "_" + scenario),
                        Path(temporary),
                        scenario,
                    )
                ctx.equal(
                    label + " " + scenario + " preserves the original effect",
                    result["status"],
                    "PASS",
                )
                ctx.equal(
                    label + " " + scenario + " has zero restart effects",
                    result["post_restart_effects"],
                    0,
                )
                ctx.check(
                    label + " rejects only incompatible installations",
                    len(result["isolated_rejections"]) == 2,
                )
                if host_version == "candidate":
                    ctx.write("sqlite-build.json", result["database_info"])
                results[scenario] = result
            cells[label] = {
                "status": "supported",
                "wire_profile": "plugin-base-1.0",
                "host": {
                    "source": (
                        lock["base_commit"]
                        if host_version == "stable"
                        else current["commit"]
                    ),
                    "sha256": sha(host),
                    "target": target["target"] if host_version == "stable" else native,
                    "emulated": host_version == "stable" and target["emulation"] is not None,
                },
                "consumer": {
                    "source": lock[consumer_version + "_commit"],
                    "version": lock[consumer_version + "_version"],
                    "sdk": lock[consumer_version + "_sdk"],
                    "asset": consumer["asset"],
                    "binary_sha256": sha(consumer["binary"]),
                    "target": target["target"],
                    "emulated": target["emulation"] is not None,
                },
                "cases": results,
            }
    return {
        "status": "PASS",
        "previous_stable": lock["previous_stable"],
        "cells": cells,
        "minimum_protocol_version": lock["minimum_protocol_version"],
        "lock_sha256": sha(ctx.root / "ci/compat-lock.json"),
        "runtime": check_runtime(lock, target["emulation"]),
        "consumer_target": target,
        "published_stable_consumer": lock["stable_commit"],
        "candidate_published": False,
        "paid_calls": 0,
    }
