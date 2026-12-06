"""Four real immutable consumer/Host combinations, including isolated negative peers."""

import copy
import sys
import tempfile
from pathlib import Path

from tests.peers.base.consumer_matrix import replay
from tests.harness.cargo_target import cargo_binary


def handler(directory, name, *lines):
    """A binfmt_misc entry as the kernel lists it."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory


def targets(ctx, lock, consumer_target):
    """The published platform each host runs the original consumers on: its own when the lock
    publishes it, else on Linux a published Linux one a registered emulator runs, else none."""
    enabled = ["enabled", "interpreter /usr/libexec/qemu-binfmt/aarch64-binfmt-P", "flags: POF"]
    none = ctx.working / "binfmt-none"
    none.mkdir()
    qemu = handler(ctx.working / "binfmt-qemu", "qemu-aarch64", *enabled)
    for native in (("darwin", "arm64"), ("windows", "x86_64"), ("linux", "arm64")):
        ctx.equal(
            "-".join(native) + " runs its own published consumers",
            consumer_target(lock, native, none),
            (native, None),
        )
    ctx.equal(
        "linux-x86_64 runs the published linux-arm64 consumers through an enabled emulator",
        consumer_target(lock, ("linux", "x86_64"), qemu),
        (("linux", "arm64"), {"host": "linux-x86_64", "emulator": "qemu-aarch64"}),
    )
    refused = {
        "without an emulator": (("linux", "x86_64"), none),
        "with a disabled emulator": (
            ("linux", "x86_64"),
            handler(ctx.working / "binfmt-off", "qemu-aarch64", "disabled", *enabled[1:]),
        ),
        "with an emulator the kernel did not open at registration": (
            ("linux", "x86_64"),
            handler(ctx.working / "binfmt-path", "qemu-aarch64", *enabled[:2], "flags: PO"),
        ),
        "on another system": (("darwin", "x86_64"), qemu),
    }
    for case, (native, handlers) in refused.items():
        ctx.rejects(
            "-".join(native) + " has no published consumer " + case,
            ValueError,
            lambda native=native, handlers=handlers: consumer_target(lock, native, handlers),
        )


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

    targets(ctx, load(ctx.root), getattr(compat_matrix, "consumer_target", None))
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
                },
                "consumer": {
                    "source": lock[consumer_version + "_commit"],
                    "version": lock[consumer_version + "_version"],
                    "sdk": lock[consumer_version + "_sdk"],
                    "asset": consumer["asset"],
                    "binary_sha256": sha(consumer["binary"]),
                },
                "cases": results,
            }
    return {
        "status": "PASS",
        "previous_stable": lock["previous_stable"],
        "cells": cells,
        "minimum_protocol_version": lock["minimum_protocol_version"],
        "lock_sha256": sha(ctx.root / "ci/compat-lock.json"),
        "runtime": check_runtime(lock),
        "consumer_target": target,
        "published_stable_consumer": lock["stable_commit"],
        "candidate_published": False,
        "paid_calls": 0,
    }
