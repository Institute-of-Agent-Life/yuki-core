"""Build the core image from a regular-file-only context, without copying host filesystem xattrs.

The image's build stage compiles a release target inside Docker's builder, whose bytes count toward
the host's H (K16) like any other build. The build runs in the host's build slot, in a K16 stage
whose every observation is the host's total plus the bytes this build has Docker hold: its builder
cache and the images it starts from or makes, as integers from the Docker Engine API's /system/df.
It is refused before it compiles when the API cannot be read or the total is over H."""

import argparse
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import urllib.parse
from pathlib import Path

sys.dont_write_bytecode = True
from source import digest, source_identity


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = "deploy/core.Dockerfile"
# What the image's build reads, beside the Dockerfile's own COPY lines: build.rs compiles native/opencc
# and native/vec1, so both go into the context, the Dockerfile copies both, and .dockerignore lets both in.
CONTEXT_FILES = {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "build.rs", "LICENSE", "NOTICE", DOCKERFILE,
                 ".dockerignore", "character/SOUL.md", "config/qq_face_map.json"}
CONTEXT_FOLDERS = ("src/", "migrations/", "build/", "native/opencc/", "native/vec1/", "sdk/rust/",
                   "protocol/plugin/gateway/")


def endpoint(environment):
    """The Docker Engine API the docker CLI would talk to: DOCKER_HOST when set, else the current
    context's endpoint. Raises when neither names one."""
    if environment.get("DOCKER_HOST"):
        return environment["DOCKER_HOST"]
    done = subprocess.run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                          env=environment, capture_output=True, timeout=60)
    found = done.stdout.decode("utf-8", errors="replace").strip()
    if done.returncode or not found:
        raise OSError("the Docker Engine API cannot be found: " + done.stderr.decode("utf-8", errors="replace")[:300])
    return found


def engine_get(address, path, timeout=300):
    """GET path from the Docker Engine API at address (tcp://, unix:// or npipe://) over HTTP/1.0, and
    return the JSON body. Raises when the API cannot be reached or does not answer 200."""
    url = urllib.parse.urlsplit(address)
    request = f"GET {path} HTTP/1.0\r\nHost: docker\r\nAccept: application/json\r\n\r\n".encode()
    chunks = []
    if url.scheme == "npipe":
        pipe = "\\\\" + (url.netloc + url.path).lstrip("/").replace("/", "\\")  # npipe:////./pipe/docker_engine
        with open(pipe, "r+b", buffering=0) as stream:
            stream.write(request)
            try:
                while chunk := stream.read(65536):
                    chunks.append(chunk)
            except BrokenPipeError:  # the engine closed the pipe after its answer
                pass
    else:
        if url.scheme == "unix":
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            target = url.path
        elif url.scheme in ("tcp", "http"):
            sock = socket.socket(socket.AF_INET6 if ":" in (url.hostname or "") else socket.AF_INET)
            target = (url.hostname, url.port or 2375)
        else:
            raise OSError(f"the Docker Engine API at {address} is not one this script reads (tcp, unix, npipe)")
        with sock:
            sock.settimeout(timeout)
            sock.connect(target)
            sock.sendall(request)
            while chunk := sock.recv(65536):
                chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode("latin-1")
    if status.split()[1:2] != ["200"]:
        raise OSError(f"the Docker Engine API answered {path} with {status!r}")
    return json.loads(body)


def pinned_images(dockerfile):
    """The image digests the Dockerfile's FROM lines pin."""
    return [line.split("@", 1)[1].split()[0] for line in dockerfile.splitlines()
            if line.split()[:1] == ["FROM"] and "@" in line.split()[1]]


def docker_bytes(environment, tag, counted=None):
    """The bytes this build has Docker hold, from the Engine API's integers: every builder cache record
    no image shares, as `docker system df` totals them, and each image the Dockerfile pins or this
    build tags, whole. Nothing else of the daemon counts. Raises when the API cannot be read, so the
    observation fails; it is never read as zero. counted, when given, receives the breakdown."""
    usage = engine_get(endpoint(environment), "/system/df?type=image&type=build-cache")
    pins = pinned_images((ROOT / DOCKERFILE).read_text(encoding="utf-8"))
    images, cache = usage.get("Images"), usage.get("BuildCache")
    if not isinstance(images, list) or not isinstance(cache, list):
        raise OSError("the Docker Engine API's /system/df gave no image or builder cache list")
    ours = {image["Id"]: image["Size"] for image in images
            if tag in (image.get("RepoTags") or [])
            or any(repo.rsplit("@", 1)[-1] in pins for repo in image.get("RepoDigests") or [])}
    builder = sum(record["Size"] for record in cache if not record.get("Shared"))
    if not all(type(size) is int and size >= 0 for size in [*ours.values(), builder]):
        raise OSError("the Docker Engine API gave a size that is not a whole number of bytes")
    if counted is not None:
        counted.update(build_cache=builder, images=ours)
    return builder + sum(ours.values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    source = source_identity(ROOT)
    tag = "yuki-core:core-005-" + source["tree_sha256"][:12]
    archive = args.out / "build-context.tar"
    paths = [Path(name) for name in source["files"] if name in CONTEXT_FILES or name.startswith(CONTEXT_FOLDERS)]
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
    built, counted = {}, {}
    with build_slot("docker-build") as (slot, guard):
        cfg, policy = budget.host(budget.load_roots()), budget.load_policy()
        lease = slot_lease(guard)
        environment = dict(os.environ)

        def build():
            done = budget.execute(["docker", "build", "--file", DOCKERFILE, "--tag", tag, "-"],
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
                              lambda: budget.observe_host(cfg) + docker_bytes(environment, tag, counted), policy,
                              reclaim=lease.reclaim, lease=lease, save=save,
                              switch=lease.reclaim_inactive if guard else None)
        manifest.update(build_slot=slot, k16={k: record[k] for k in ("status", "pre_stage", "peak_observed",
                                                                     "problems", "validation")},
                        docker_usage=dict(counted, source="Docker Engine API /system/df"))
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
