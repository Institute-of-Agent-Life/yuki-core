"""Build the core image from a regular-file-only context, without copying host filesystem xattrs.

The image's build stage compiles a release target inside Docker's builder, whose bytes count toward
the host's H (K16) like any other build. The build runs in the host's build slot, in a K16 stage
whose every observation is the host's total plus the bytes this build has Docker hold: its builder
cache and the images it starts from or makes, as integers from the Docker Engine API's /system/df.
The daemon is resolved once, as the docker CLI resolves it, and the build runs on that daemon with its
default builder, by the docker program the build's PATH holds. It is refused before it compiles when
the API cannot be read at the version this script pins, when a size is not a whole number of bytes,
when BUILDX_BUILDER names another builder, or when the total is over H."""

import argparse
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time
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
                   "protocol/plugin/", "protocol/admin/", "protocol/baseline-v4/")
# The Engine API version every request names. Docker 25 and later serve it, and at it /system/df answers
# with the Images and BuildCache lists docker_bytes() reads; API 1.52 replaced them with summaries. A
# daemon that cannot serve it answers 400, and the build is refused.
API = "1.44"


def program(environment):
    """The docker program the build's PATH holds, by its full path, which every docker command of the
    build runs. Windows' CreateProcess would search this process's own directory and PATH for an .exe
    instead, so there the name is found on the build's PATH and PATHEXT (budget.on_path)."""
    import budget
    if os.name == "nt":
        return budget.on_path(["docker"], environment)[0]
    found = shutil.which("docker", path=environment.get("PATH", ""))
    if not found:
        raise FileNotFoundError("docker is not on the PATH the build is given")
    return found


def daemon(docker, environment):
    """The daemon and builder the docker CLI would use in environment, resolved once in its order:
    DOCKER_CONTEXT's context, else DOCKER_HOST, else the current context. Returns that daemon's
    endpoint, the context's name, and the environment every docker command of the build runs in: the
    endpoint in DOCKER_HOST, no DOCKER_CONTEXT, and BUILDX_BUILDER naming the default builder, so the
    build runs on the daemon measured, with the builder whose cache /system/df reports. Raises when no
    endpoint is found, or when BUILDX_BUILDER names a builder other than that daemon's default."""
    context = environment.get("DOCKER_CONTEXT") or None
    if context is None and environment.get("DOCKER_HOST"):
        name, endpoint = "default", environment["DOCKER_HOST"]
    else:
        done = subprocess.run([docker, "context", "inspect", *([context] if context else [])], env=environment,
                              capture_output=True, timeout=60)
        try:
            found = json.loads(done.stdout)[0]
            name, endpoint = found["Name"], found["Endpoints"]["docker"]["Host"]
        except (ValueError, LookupError, TypeError):
            name = endpoint = None
        if done.returncode or not endpoint:
            raise OSError("the Docker Engine API cannot be found: " + done.stderr.decode("utf-8", errors="replace")[:300])
    builder = environment.get("BUILDX_BUILDER") or "default"
    if builder not in ("default", name):
        raise OSError(f"BUILDX_BUILDER names the builder {builder}, not the default builder of the daemon measured "
                      f"(context {name}): /system/df would not count its cache")
    child = {key: value for key, value in environment.items()
             if key.upper() not in ("DOCKER_CONTEXT", "DOCKER_HOST", "BUILDX_BUILDER")}
    child.update(DOCKER_HOST=endpoint, BUILDX_BUILDER="default")
    return endpoint, name, child


def windows_api():
    import _winapi
    return _winapi


def finish(api, overlapped, error, timeout):
    """How many bytes an overlapped read or write on a pipe moved, once it completes within timeout
    seconds; else it is cancelled and waited out, and TimeoutError raised."""
    if error == api.ERROR_IO_PENDING:
        if api.WaitForMultipleObjects([overlapped.event], False, int(timeout * 1000)) != api.WAIT_OBJECT_0:
            overlapped.cancel()
            with contextlib.suppress(OSError):
                overlapped.GetOverlappedResult(True)
            raise TimeoutError(f"the Docker Engine API's named pipe did not answer within {timeout} s")
    return overlapped.GetOverlappedResult(True)[0]


def pipe_exchange(name, request, timeout):
    """Send request over the Windows named pipe name and return all it answers until the daemon closes
    it. Opening it, each write and each read give up after timeout seconds, as a socket's do: the I/O
    is overlapped, and a pending operation is cancelled before the pipe is closed."""
    api = windows_api()
    deadline = time.monotonic() + timeout
    while True:
        try:
            handle = api.CreateFile(name, api.GENERIC_READ | api.GENERIC_WRITE, 0, api.NULL, api.OPEN_EXISTING,
                                    api.FILE_FLAG_OVERLAPPED, api.NULL)
            break
        except OSError as error:
            left = deadline - time.monotonic()
            if getattr(error, "winerror", None) != api.ERROR_PIPE_BUSY or left <= 0:
                raise
            api.WaitNamedPipe(name, max(1, int(left * 1000)))
    chunks = []
    try:
        while request:
            overlapped, error = api.WriteFile(handle, request, overlapped=True)
            request = request[finish(api, overlapped, error, timeout):]
        while True:
            try:
                overlapped, error = api.ReadFile(handle, 65536, overlapped=True)
                finish(api, overlapped, error, timeout)
            except BrokenPipeError:  # the engine closed the pipe after its answer
                break
            chunk = bytes(overlapped.getbuffer())
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        api.CloseHandle(handle)
    return b"".join(chunks)


def engine_get(address, path, timeout=300):
    """GET path from the Docker Engine API at address (tcp://, unix:// or npipe://) over HTTP/1.0, and
    return the JSON body. Every step gives up after timeout seconds. Raises when the API cannot be
    reached or does not answer 200."""
    url = urllib.parse.urlsplit(address)
    request = f"GET {path} HTTP/1.0\r\nHost: docker\r\nAccept: application/json\r\n\r\n".encode()
    chunks = []
    if url.scheme == "npipe":
        pipe = "\\\\" + (url.netloc + url.path).lstrip("/").replace("/", "\\")  # npipe:////./pipe/docker_engine
        chunks.append(pipe_exchange(pipe, request, timeout))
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
        said = body[:300].decode("utf-8", errors="replace")
        raise OSError(f"the Docker Engine API answered {path} with {status!r}: {said}")
    return json.loads(body)


def pinned_images(dockerfile):
    """The image digests the Dockerfile's FROM lines pin."""
    return [line.split("@", 1)[1].split()[0] for line in dockerfile.splitlines()
            if line.split()[:1] == ["FROM"] and "@" in line.split()[1]]


def docker_bytes(endpoint, tag, counted=None):
    """The bytes this build has the daemon at endpoint hold, from the Engine API's integers at API: every
    builder cache record no image shares, as `docker system df` totals them, and each image the
    Dockerfile pins or this build tags, whole. Nothing else of the daemon counts. Raises when the API
    cannot be read, or when any image or cache record's size is not a whole number of bytes, so the
    observation fails; it is never read as zero. counted, when given, receives the breakdown.

    Two things it counts may be more than this build holds, never less, so they can only refuse a
    build, never let one over H through: a cache record another project's build left and no image
    shares, since /system/df cannot tell which project a BuildKit cache record serves; and a layer two
    of the images counted share, counted with each."""
    usage = engine_get(endpoint, f"/v{API}/system/df?type=image&type=build-cache")
    pins = pinned_images((ROOT / DOCKERFILE).read_text(encoding="utf-8"))
    images, cache = usage.get("Images"), usage.get("BuildCache")
    if not isinstance(images, list) or not isinstance(cache, list):
        raise OSError("the Docker Engine API's /system/df gave no image or builder cache list")
    if not all(isinstance(entry, dict) and type(entry.get("Size")) is int and entry["Size"] >= 0
               for entry in [*images, *cache]):
        raise OSError("the Docker Engine API gave a size that is not a whole number of bytes")
    ours = {image["Id"]: image["Size"] for image in images
            if tag in (image.get("RepoTags") or [])
            or any(repo.rsplit("@", 1)[-1] in pins for repo in image.get("RepoDigests") or [])}
    builder = sum(record["Size"] for record in cache if not record.get("Shared"))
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
        try:  # once, before the stage: the stage's observations and the build use the same daemon and builder
            docker = program(dict(os.environ))
            endpoint, context, environment = daemon(docker, dict(os.environ))
            manifest["docker"] = {"program": budget.portable(docker), "endpoint": budget.portable(endpoint),
                                  "context": context, "builder": "default", "api": API}
            unresolved = None
        except OSError as error:  # refused at the stage's first observation, before anything compiles
            unresolved = error

        def measure():
            if unresolved:
                raise unresolved
            return budget.observe_host(cfg) + docker_bytes(endpoint, tag, counted)

        def build():
            done = budget.execute([docker, "build", "--file", DOCKERFILE, "--tag", tag, "-"],
                                  input=archive.read_bytes(), env=environment, capture_output=True, timeout=7200)
            (args.out / "build.log").write_bytes(done.stdout + done.stderr)
            built["exit_code"] = done.returncode
            if done.returncode:
                raise RuntimeError("docker build failed; see build.log")

        def save(record):
            record["problems"] = [budget.portable(p) for p in record["problems"]]
            record["validation"] = budget.validate(record, policy)
            (args.out / "k16-stage.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        record = budget.stage(cfg["name"] + ":docker-build", build, measure, policy,
                              reclaim=lease.reclaim, lease=lease, save=save,
                              switch=lease.reclaim_inactive if guard else None)
        manifest.update(build_slot=slot, k16={k: record[k] for k in ("status", "pre_stage", "peak_observed",
                                                                     "problems", "validation")},
                        docker_usage=dict(counted, source="Docker Engine API /system/df"))
        if built.get("exit_code") == 0 and record["status"] == "pass" and not record["validation"]:
            manifest["exit_code"] = 0
            manifest["image_id"] = budget.execute([docker, "image", "inspect", tag, "--format", "{{.Id}}"],
                                                  env=environment, capture_output=True, check=True,
                                                  timeout=300).stdout.decode().strip()
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in manifest.items() if key != "source"}))
    return manifest["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
