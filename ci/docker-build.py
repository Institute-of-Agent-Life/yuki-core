"""Build the core image from a regular-file-only context, without copying host filesystem xattrs.

The image's build stage compiles a release target inside Docker's builder, whose bytes count toward
the host's H (K16) like any other build. The build runs in the host's build slot, in a K16 stage
whose every observation is the host's total plus Docker's own usage as `docker system df` reports it,
and is refused before it compiles when that usage cannot be read or the total is over H."""

import argparse
import io
import json
import math
import os
import re
import sys
import tarfile
from pathlib import Path

sys.dont_write_bytecode = True
from source import digest, source_identity


ROOT = Path(__file__).resolve().parents[1]
UNITS = {"B": 1, "kB": 10 ** 3, "KB": 10 ** 3, "MB": 10 ** 6, "GB": 10 ** 9, "TB": 10 ** 12, "PB": 10 ** 15}


def docker_bytes(environment):
    """Docker's own usage: its images, containers, local volumes and build cache as `docker system df`
    reports them, in Docker's decimal units, summed and rounded up. Raises when it cannot be read, so
    the observation fails; it is never read as zero."""
    import budget
    done = budget.execute(["docker", "system", "df", "--format", "{{json .}}"], env=environment,
                          capture_output=True, timeout=300)
    if done.returncode:
        raise OSError("docker system df failed: " + done.stderr.decode("utf-8", errors="replace").strip()[:300])
    total, kinds = 0, set()
    for line in done.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        size = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([kKMGTP]?B)\s*", str(row.get("Size", "")))
        if not size:
            raise OSError(f"docker system df gives no readable size for {row.get('Type')}: {row.get('Size')!r}")
        total += math.ceil(float(size.group(1)) * UNITS[size.group(2)])
        kinds.add(row.get("Type"))
    if not {"Images", "Build Cache"} <= kinds:
        raise OSError("docker system df did not report its images and build cache")
    return total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    source = source_identity(ROOT)
    tag = "yuki-core:core-005-" + source["tree_sha256"][:12]
    archive = args.out / "build-context.tar"
    explicit = {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "build.rs", "LICENSE",
                "NOTICE", "deploy/core.Dockerfile", ".dockerignore", "character/SOUL.md",
                "config/qq_face_map.json"}
    paths = [Path(name) for name in source["files"]
             if name in explicit or name.startswith(("src/", "migrations/", "build/", "native/opencc/", "sdk/rust/", "protocol/plugin/gateway/"))]
    with tarfile.open(archive, "w") as bundle:
        for name in sorted(paths):
            payload = (ROOT / name).read_bytes()
            item = tarfile.TarInfo(name.as_posix())
            item.size = len(payload)
            item.mode = 0o644
            bundle.addfile(item, io.BytesIO(payload))
    sys.path.insert(0, str(ROOT / "ci/v4"))
    import budget
    from check import build_slot, slot_lease

    manifest = {"source": source, "tag": tag, "context_sha256": digest(archive.read_bytes()),
                "exit_code": 1, "published": False}
    built = {}
    with build_slot("docker-build") as (slot, guard):
        cfg, policy = budget.host(budget.load_roots()), budget.load_policy()
        lease = slot_lease(guard)
        environment = dict(os.environ)

        def build():
            done = budget.execute(["docker", "build", "--file", "deploy/core.Dockerfile", "--tag", tag, "-"],
                                  input=archive.read_bytes(), env=environment, capture_output=True, timeout=7200)
            (args.out / "build.log").write_bytes(done.stdout + done.stderr)
            built["exit_code"] = done.returncode
            if done.returncode:
                raise RuntimeError("docker build failed; see build.log")

        def save(record):
            record["problems"] = [budget.portable(p) for p in record["problems"]]
            record["validation"] = budget.validate(record, policy)
            (args.out / "k16-stage.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        record = budget.stage(cfg["name"] + ":docker-build", build,
                              lambda: budget.observe_host(cfg) + docker_bytes(environment), policy,
                              reclaim=lease.reclaim, lease=lease, save=save,
                              switch=lease.reclaim_inactive if guard else None)
        manifest.update(build_slot=slot, k16={k: record[k] for k in ("status", "pre_stage", "peak_observed",
                                                                     "problems", "validation")})
        if built.get("exit_code") == 0 and record["status"] == "pass" and not record["validation"]:
            manifest["exit_code"] = 0
            manifest["image_id"] = budget.execute(["docker", "image", "inspect", tag, "--format", "{{.Id}}"],
                                                  env=environment, capture_output=True, check=True,
                                                  timeout=300).stdout.decode().strip()
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in manifest.items() if key != "source"}))
    return manifest["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
