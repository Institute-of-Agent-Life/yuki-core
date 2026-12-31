"""Run the complete yuki-core CI suite on the Linux Docker engine behind ssh win."""
import argparse
import inspect
import io
import json
import os
from pathlib import Path
import platform
import re
from decimal import Decimal
import shlex
import shutil
import subprocess
import sys
import tarfile

from local_matrix import PLATFORM, RECIPE, STAGE, runner
from source import digest, source_identity
from win_budget import Journal, MOUNT, SLOT_BYTES, TOTAL_BYTES, admission, guest, project_outputs, storage_record

ROOT = Path(__file__).resolve().parents[1]
DOCKER = "/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe"
HISTORY = Path.home() / ".yuki-v41" / "yuki-rust-usage.jsonl"


def cache_reserve(images):
    """Refuse leftover CI containers. Bound unattributed builder cache without touching it."""
    filters = [arg for iid in images for arg in ("--filter", "ancestor=" + iid)]
    if remote("ps", "-aq", *filters, stdout=subprocess.PIPE, check=True).stdout.strip():
        raise ValueError("a Yuki CI container still holds the slot")
    report = remote("system", "df", "--format", "{{.Type}} {{.Size}}",
                    stdout=subprocess.PIPE, check=True).stdout.decode().splitlines()
    rows = [line for line in report if line.startswith("Build Cache ")]
    match = re.fullmatch(r"Build Cache ([0-9]+(?:[.][0-9]+)?)([kMGT]?)B", rows[0]) if len(rows) == 1 else None
    if not match:
        raise ValueError("unknown build cache usage")
    # Docker prints rounded decimal units. Reserve an extra display unit.
    return int((Decimal(match[1]) + 1) * 1000 ** (" kMGT".index(match[2]) if match[2] else 0))


def image_bytes(selected):
    """The CI toolchain only. Docker counts inherited layers in each image's full size."""
    def query(*args):
        return remote(*args, stdout=subprocess.PIPE, check=True).stdout.decode().splitlines()

    ids = sorted(set(query("image", "ls", "--quiet", "--no-trunc", "--filter",
                           "reference=yuki-core/ci-win:*", "--filter", "label=io.yuki.ci.recipe")))
    if selected not in ids:
        raise ValueError("missing CI image")
    reserve = cache_reserve(ids)
    images = {}
    for row in query("image", "inspect", "--format", "{{.Id}} {{.Size}} {{json .RootFS.Layers}}", *ids):
        iid, size, layers = row.split(" ", 2)
        images[iid] = (int(size), json.loads(layers))
    if set(ids) != images.keys():
        raise ValueError("incomplete CI image inventory")
    # The older toolchain is a prefix of the image with the compatibility fixtures.
    size, longest = max(images.values(), key=lambda pair: len(pair[1]))
    if all(layers == longest[:len(layers)] and 0 < count <= size for count, layers in images.values()):
        return size + reserve
    unique = {}
    for iid, (count, layers) in images.items():
        sizes = [int(n) for n in query("image", "history", "--no-trunc", "--human=false",
                                      "--format", "{{.Size}}", iid) if n != "0"]
        if len(sizes) != len(layers) or sum(sizes) != count:
            raise ValueError("unknown image layer usage")
        for i, length in enumerate(reversed(sizes)):
            if unique.setdefault(tuple(layers[:i+1]), length) != length:
                raise ValueError("inconsistent layer size")
    return sum(unique.values()) + reserve


def container_runner():
    """Read the image ID passed to docker run and check the actual guest before taking the slot."""
    if (platform.system(), platform.machine()) != ("Linux", "x86_64") or not Path("/.dockerenv").is_file():
        raise ValueError("the win suite requires Linux x86-64 in Docker")
    return runner(os.environ.get("YUKI_WIN_IMAGE"), digest((ROOT / RECIPE).read_bytes()))


def remote(*args, **kwargs):
    command = shlex.join([DOCKER, "--context", "desktop-linux", *args])
    return subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes",
                           "-o", "ConnectTimeout=60", "-o", "ServerAliveInterval=25",
                           "-o", "ServerAliveCountMax=12", "win", command], **kwargs)


def build_image(recipe):
    # Docker Desktop may evict the build cache while retaining the finished image. Resolve
    # the label and the recipe-specific tag together, then run only by immutable ID.
    lock = (ROOT / "ci/compat-lock.json").read_bytes()
    fingerprint = digest(recipe + b"\0" + lock)
    label = "io.yuki.ci.recipe=" + fingerprint
    tag = "yuki-core/ci-win:" + fingerprint[:16]
    cached = remote("image", "ls", "--quiet", "--no-trunc", "--filter", "label=" + label,
                    tag, stdout=subprocess.PIPE, check=True).stdout.decode().strip()
    if cached:
        return runner(cached, digest(recipe))
    # The shared Desktop builder cannot bound a cold pull or build. Never allocate it silently.
    raise ValueError("pinned CI image unavailable on win, refusing an unbounded image build")


def snapshot(root, stream, *, focused=False):
    """Send only regular Git source files, never local untracked files, caches or .git."""
    if (root / ".yuki-source.json").exists():
        raise ValueError("run from a Git checkout")
    source = source_identity(root)
    tracked = set(subprocess.check_output(["git", "-C", str(root), "ls-files", "--cached", "-z"])
                  .decode().split("\0"))
    if source["files"].keys() - tracked:
        print("Untracked files excluded. Stage any new CI inputs before running.", file=sys.stderr)
        source["dirty"] = True
        source["files"] = {k: v for k, v in source["files"].items() if k in tracked}
        source["tree_sha256"] = digest(json.dumps(source["files"], sort_keys=True).encode())
    if focused:
        # Targeted checks carry the executable inputs, never a full-suite identity.
        source["focused"] = True
        source["dirty"] = True
        source["files"] = {
            name: sha for name, sha in source["files"].items()
            if not name.startswith(("artifacts/", "docs/")) or (
                name.startswith("docs/taskbook/v4.1/") and name.endswith(".md"))
        }
        source["tree_sha256"] = digest(json.dumps(source["files"], sort_keys=True).encode())
    if not {RECIPE, "ci/win_docker.py"} <= source["files"].keys():
        raise ValueError("the runner and Dockerfile must be in the Git index")
    with tarfile.open(fileobj=stream, mode="w:gz", compresslevel=3) as archive:
        def put(name, body):
            item = tarfile.TarInfo(name)
            # The compatibility tests repackage these files in ZIP. Its clock starts
            # in 1980, while TarInfo defaults to 1970. Fix the date in every timezone.
            item.mtime = 946684800  # 2000-01-01 UTC
            item.size = len(body)
            archive.addfile(item, io.BytesIO(body))

        for name, expected in source["files"].items():
            data = (root / name).read_bytes()
            if digest(data) != expected:
                raise ValueError("changed while packing: " + name)
            put(name, data)
        put(".yuki-source.json", json.dumps(source).encode())
        if not focused and "ci/released_host.py" in source["files"]:
            import plugin_api10
            from released_host import linux_inputs
            if any(n.split("/")[0] == ".yuki-releases" for n in source["files"]):
                raise ValueError("reserved release input path")
            # The VM cannot reach GitHub's release-asset host. Carry the original archives
            # along with the snapshot, outside the checkout used by the suite.
            for name, data in linux_inputs(root):
                put(".yuki-releases/" + name, data)
            for name, data in plugin_api10.wheels(root):
                put(f".yuki-releases/{plugin_api10.CARRIED}/{name}", data)
    stream.seek(0)
    return source


# The container name serializes runs on this engine. Its source, target, cache and output
# live under the single measured root. Only the evidence archive travels back over stdout.
RUN = """set -eu
mkdir -p /tmp/yuki/work/src /tmp/yuki/home
cd /tmp/yuki/work/src
tar -xzf -
python3 -B -c 'import sys; sys.path.insert(0, "ci"); from source import source_identity; source_identity(".")'
echo "Snapshot verified; starting CI" >&2
# The compatibility verifier rechecks these bytes against the snapshot's lock before use.
mkdir -p /tmp/yuki/cache
if test -d .yuki-releases; then mv .yuki-releases /tmp/yuki/cache/compat; fi
mkdir -p /tmp/yuki/cache/compat
cp -R /opt/yuki-compat/. /tmp/yuki/cache/compat/
# Only this container's K16 cargo home uses the mirror. Cargo still checks Cargo.lock.
mkdir -p /tmp/yuki/cargo-home
cat > /tmp/yuki/cargo-home/config.toml <<'TOML'
[source.crates-io]
replace-with = "rsproxy-sparse"
[source.rsproxy-sparse]
registry = "sparse+https://rsproxy.cn/index/"
TOML
code=0
python3 -B ci/suite.py --k16 win --out /tmp/yuki/out >&2 || code=$?
cd /tmp/yuki
mkdir -p out
if test -f out-k16-stage.json; then mv out-k16-stage.json out/k16-stage.json; fi
exit "$code"
"""


def receive(stream, out, retained=0):
    # A checkout under test cannot return links, write outside the attempt or make the SSH receipt.
    stream.seek(0)
    block = os.statvfs(out).f_frsize
    with tarfile.open(fileobj=stream, mode="r:gz") as archive:
        for member in archive:
            name = Path(member.name)
            if (not (member.isfile() or member.isdir()) or name.is_absolute() or ".." in name.parts
                    or name == Path("win-docker.json")):
                raise ValueError("invalid evidence member")
            if member.isfile():
                path = out / name
                # Reserve allocated blocks before extraction, including newly created parents.
                extra = sum(block for parent in path.parents if parent != out and not parent.exists())
                retained = admission(retained, extra + max(1, (member.size + block - 1) // block) * block)
                path.parent.mkdir(exist_ok=True, parents=True)
                with path.open("xb") as target:
                    shutil.copyfileobj(archive.extractfile(member), target)


def run(image, out, packed, history, command=RUN, stage_name=STAGE):
    """Every Rust entry point uses this one non-root container, controlled root and project log."""
    history.outputs.update(project_outputs(ROOT))
    before = image_bytes(image["image_id"]) + history.retained()
    upper = admission(before, SLOT_BYTES)
    print(f"Yuki Rust: {before} retained + {SLOT_BYTES} reserved / {TOTAL_BYTES}", flush=True)
    out.mkdir(parents=True)
    prior = history.peak
    history.outputs.add(out)
    history.finish(stage_name, before, "start", output=str(out), reserved_bytes=SLOT_BYTES)
    supervisor = inspect.getsource(guest) + "\nguest()"
    observed = upper
    measurements = {"peak_kind": "reservation_bound"}
    reason = "interrupted"
    try:
        # Never mount an unbounded scratch volume alongside the measured slot.
        # Reap orphaned stage children so a dead holder cannot keep the K16 slot busy.
        result = remote("run", "--rm", "-i", "--name", "yuki-core-win-ci", "--init", "--pull=never",
                        "--platform", "linux/amd64", "--cpus=32", "--cpu-shares=512", "--memory=32g", "--pids-limit=1024",
                        "--read-only", "--ipc=none", "--tmpfs", MOUNT, "--log-driver=none",
                        "--user", "1000:1000", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                        "-e", "TMPDIR=/tmp/yuki/tmp", "-e", "HOME=/tmp/yuki/home", "-e", "YUKI_WIN_IMAGE=" + image["image_id"],
                        "-e", "CARGO_HOME=/tmp/yuki/cargo-home", "-e", "CARGO_TARGET_DIR=/tmp/yuki/cargo-target",
                        image["image_id"], "python3", "-B", "-c", supervisor, str(SLOT_BYTES), command,
                        input=packed.getvalue(), stdout=subprocess.PIPE)
        if result.stdout:
            # The bounded guest has stopped. Extract only after accounting for other retained copies.
            retained = image_bytes(image["image_id"]) + history.retained()
            receive(io.BytesIO(result.stdout), out, retained)
        if not (out / "rust-usage.json").is_file():
            raise ValueError("missing remote storage monitor")
        trace = json.loads((out / "rust-usage.json").read_bytes())
        path = out / "k16-stage.json"
        record = json.loads(path.read_bytes()) if path.is_file() else {}
        after = image_bytes(image["image_id"]) + history.retained()
        observed = max(observed, after)
        storage = storage_record(before, after, record.get("peak_observed", 0), trace, prior)
        observed = storage["peak_bytes"]
        measurements = dict(peak_kind="observed", reserved_bytes=SLOT_BYTES, before_bytes=before,
                            after_bytes=after, **{key: storage[key] for key in
                            ("started_ns", "ended_ns", "sample_peak_ns", "sample_count", "trace_sha256")})
        print(f"Yuki Rust peak {observed} bytes, project peak {storage['task_peak_bytes']} bytes", flush=True)
        if result.returncode:
            reason = f"exit {result.returncode}"
            return result.returncode
        if stage_name == STAGE:
            suite = (out / "suite.json").read_bytes()
            if record.get("runner") != image or record.get("suite_sha256") != digest(suite):
                raise ValueError("container or suite changed in transit")
            body = json.dumps(dict(image, storage=storage, k16_sha256=digest(path.read_bytes()),
                                   suite_sha256=digest(suite)), indent=2).encode()
            admission(after, max(os.statvfs(out).f_frsize, len(body)))
            with (out / "win-docker.json").open("xb") as receipt:
                receipt.write(body)
        reason = "ok"
        return 0
    except Exception as error:
        reason = type(error).__name__ + ": " + str(error)[:150] if isinstance(error, ValueError) else type(error).__name__
        raise
    finally:
        history.finish(stage_name, observed, reason, output=str(out), **measurements)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--out", type=Path, help="fresh directory for suite evidence")
    modes.add_argument("--image-only", action="store_true", help="verify the installed toolchain without sending source")
    args = parser.parse_args()
    if args.out and args.out.exists():
        parser.error("output exists; choose a fresh directory")
    with Journal(HISTORY) as history:
        image = build_image((ROOT / RECIPE).read_bytes())
        print("ssh win Docker", image["image_id"], flush=True)
        if args.image_only:
            history.outputs.update(project_outputs(ROOT))
            size = image_bytes(image["image_id"]) + history.retained()
            admission(size, SLOT_BYTES)
            history.finish("image", size, "ok")
            print(f"Yuki Rust retained {size} bytes / {TOTAL_BYTES}")
            return 0
        with io.BytesIO() as packed:
            source = snapshot(ROOT, packed)
            if source["files"][RECIPE] != image["recipe_sha256"]:
                raise ValueError("Dockerfile changed while preparing the run")
            print(f"Sending {len(source['files'])} tracked files to ssh win", flush=True)
            return run(image, args.out.resolve(), packed, history)


if __name__ == "__main__":
    sys.exit(main())
