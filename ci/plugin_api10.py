"""Run the two pinned API 10 SDK consumers apart from the released Base 1.4 peers."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

FIXTURE = "tests/fixtures/CORE-074/plugin-api-10"
SOURCES = "0c2feabb52593d710fa4fd022cd600ee4bf4328dd8bb5f54b19ca517ae9fae39"
WHEEL_BYTES = 16 << 20
CARRIED = "wheels"  # beside the release archives the snapshot carries
REQUIREMENTS = "334a3cebbd4bb51905912f0765798d8fb7af7e56a4ded340b7a555b0edfcdb36"


def checked(path, sha256):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("API 10 SDK input changed: " + path.name)
    return data


def verify_sources(root):
    fixture = root / FIXTURE
    lock = json.loads(checked(fixture / "sources.lock.json", SOURCES))
    for name, item in lock["files"].items():
        data = checked(root / name, item["sha256"])
        blob = b"blob %d\0" % len(data) + data
        if item["path"] != "src/yuki/plugin_host/loader.py" and hashlib.sha1(blob).hexdigest() != item["blob"]:
            raise ValueError("wrong upstream SDK blob: " + name)
    checked(fixture / "requirements-linux-amd64.txt", REQUIREMENTS)
    return lock


def wheel(line):
    requirement, sha256 = line.split(" --hash=sha256:")
    index = Request(f"https://pypi.org/simple/{requirement.split('==')[0]}/",
                    headers={"Accept": "application/vnd.pypi.simple.v1+json"})
    with urlopen(index, timeout=30) as response:
        found = [item for item in json.load(response)["files"] if item["hashes"].get("sha256") == sha256]
    if len(found) != 1 or Path(found[0]["filename"]).name != found[0]["filename"]:
        raise ValueError("locked wheel is not on the index: " + requirement)
    address = urlsplit(found[0]["url"])
    if (address.scheme, address.netloc) != ("https", "files.pythonhosted.org"):
        raise ValueError("locked wheel is served elsewhere: " + requirement)
    with urlopen(found[0]["url"], timeout=30) as response:
        data = response.read(WHEEL_BYTES + 1)
    if len(data) > WHEEL_BYTES or hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("locked wheel changed: " + requirement)
    return found[0]["filename"], data


def wheels(root):
    """The locked wheels, read on the SSH client: the build container has no network. Each is the one file
    whose digest requirements-linux-amd64.txt pins, whatever the index says its name is."""
    pins = checked(root / FIXTURE / "requirements-linux-amd64.txt", REQUIREMENTS).decode().split("\n")
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(wheel, filter(None, pins)))


def run(root, out, environment, deadline):
    import budget

    lock = verify_sources(root)
    fixture = root / FIXTURE
    requirements = fixture / "requirements-linux-amd64.txt"
    with tempfile.TemporaryDirectory(prefix="api10-", dir=environment["TMPDIR"]) as target:
        command = [sys.executable, "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                   "--no-cache-dir", "install", "--target", target, "--no-deps", "--no-compile",
                   "--only-binary=:all:", "--require-hashes", "-r", str(requirements)]
        carried = budget.host(budget.load_roots())["env_root"] / budget.COMPAT_CACHE / CARRIED
        sources = ([["--no-index", "--find-links", str(carried)]] if carried.is_dir() else
                   [["--index-url", index] for index in
                    ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple")])
        for source in sources:
            process = budget.execute([*command, *source], cwd=root, env=environment,
                                     capture_output=True, timeout=deadline - time.monotonic())
            if not process.returncode:
                break
        if process.returncode:
            (out / "api10-dependencies.txt").write_bytes(process.stderr)
            raise RuntimeError("failed to install locked Python API 10 wheels")
        env = dict(environment, PYTHONPATH=os.pathsep.join((str(root / "sdk/plugin-api-10"), target)))
        process = budget.execute([sys.executable, "-B", "-S", str(fixture / "check.py")], cwd=root,
                                 env=env, capture_output=True, timeout=deadline - time.monotonic())
        (out / "api10-consumer-tests.txt").write_bytes(process.stderr)
        if process.returncode:
            raise RuntimeError("API 10 SDK consumer tests failed")
        result = json.loads(process.stdout)
        if (result["api_version"] != "10.0" or not result["tests"] or result["failure_count"]
                or result["skipped_count"]):
            raise RuntimeError("incomplete API 10 SDK consumer tests")
        report = dict(result, scope="isolated SDK tests with FakePluginContext",
                      upstream=lock["upstream"], sources_sha256=SOURCES,
                      requirements_sha256=REQUIREMENTS, host_delivery="pending")
        (out / "api10-sdk-consumers.json").write_text(json.dumps(report, indent=2) + "\n")
