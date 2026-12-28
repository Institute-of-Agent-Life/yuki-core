"""Run only in the isolated Docker slot, using tracked migrations and hash-locked packages."""
from pathlib import Path
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path.cwd()
AUDIT = ROOT / "audit"
SOURCE = ROOT / "upstream"
OUT = Path("/tmp/yuki/out")


def install():
    wanted = {"alembic", "sqlalchemy", "greenlet", "mako", "markupsafe", "typing-extensions", "opencc"}
    packages = tomllib.loads((SOURCE / "uv.lock").read_text())["package"]
    requirements = []
    for pkg in packages:
        name = pkg["name"]
        if name not in wanted:
            continue
        hashes = [w["hash"] for w in pkg["wheels"] if w["url"].endswith("none-any.whl") or
                  ("cp312" in w["url"] and "manylinux" in w["url"] and "x86_64" in w["url"])]
        if not hashes:
            raise ValueError("missing locked wheel: " + name)
        requirements.append(name + "==" + pkg["version"] + "".join(" --hash=" + h for h in hashes))
        wanted.remove(name)
    if wanted:
        raise ValueError("incomplete wheel set")
    req = OUT / "migration-wheels.txt"
    req.write_text("\n".join(requirements)+"\n")
    for url in ("https://pypi.tuna.tsinghua.edu.cn/simple", "https://pypi.org/simple"):
        done = subprocess.run([sys.executable, "-B", "-m", "pip", "install", "--no-deps", "--no-compile",
                               "--disable-pip-version-check", "--no-cache-dir", "--only-binary=:all:",
                               "--require-hashes", "--target", str(ROOT / "deps"), "--index-url", url, "-r", str(req)])
        if not done.returncode:
            return
    done.check_returncode()


def main():
    if (platform.system(), platform.machine()) != ("Linux", "x86_64") or not Path("/.dockerenv").is_file():
        raise ValueError("expected the win Docker slot")
    manifest = Path("inputs.json").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != sys.argv[1]:
        raise ValueError("wrong snapshot")
    for n, h in json.loads(manifest).items():
        if hashlib.sha256(Path(n).read_bytes()).hexdigest() != h:
            raise ValueError("wrong bytes: " + n)
    (OUT / "inputs.json").write_bytes(manifest)
    install()
    sys.path.insert(0, str(ROOT / "deps"))
    import migration_replay
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as tmp:
        result = migration_replay.run(SOURCE, AUDIT, Path(tmp))
        def emit(name, data):
            body = json.dumps(data, sort_keys=True).encode()
            (OUT / name).write_bytes(body)
            return hashlib.sha256(body).hexdigest()

        replay = emit("migration-replay.json", result)
        source = json.loads((AUDIT / "upstream-sources.json").read_bytes())
        tests = json.loads((AUDIT / "upstream-tests.json").read_bytes())["rows"]
        rows = [r for r in tests if r["owner"] == "CORE-062"]
        versions = json.loads((AUDIT / "migration-map.json").read_bytes())
        coverage = emit("source-coverage.json", dict(scope="source definitions only", definitions=rows))
        semantics = emit("migration-semantic-map.json", versions)
        schema = emit("feature-parity-baseline.json", dict(scope="upstream SQLite replay",
                      schema=result["empty"]["schema"], indexes=result["empty"]["indexes"],
                      retained=result["transitions"]["0187"]["after"]["data"]))
        emit("delta-oracle-index.json", dict(upstream=source["commit"], source_snapshot=sys.argv[1],
             versions=result["revisions"], replay=replay, semantics=semantics, schema=schema, coverage=coverage))


if __name__ == "__main__":
    main()
