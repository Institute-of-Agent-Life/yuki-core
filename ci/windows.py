"""Run a card or the whole suite on the SSH test host, inside its D: controlled roots.

python ci/windows.py CORE-NNN --out OUT          # Windows, one card
python ci/windows.py suite --out OUT             # Windows, every registered card
python ci/windows.py suite --linux --out OUT     # Linux, in the host's WSL CI distribution on D:

The hashed source snapshot travels through the host's transfer directory, never C:\\Users.
On the host the run takes the single build slot, keeps every cache, temporary and target
directory in the controlled root (CARGO_TARGET_DIR is shared between runs), measures the
host before, during and after the stage, and deletes its snapshot, run directory and zips
as soon as the evidence is fetched.
"""

import argparse
import json
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

from source import digest, source_identity

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ci/v4"))
import budget  # noqa: E402

WSL = r"C:\Program Files\WSL\wsl.exe"
HOST_CANDIDATES = {"CORE-026", "CORE-013", "CORE-015", "CORE-014", "CORE-032", "CORE-033", "CORE-034", "CORE-038",
                   "CORE-050", "CORE-036", "CORE-035", "CORE-051", "CORE-048", "CORE-058", "CORE-037", "CORE-055",
                   "CORE-057"}

# Runs on the host with its own Python. SETTINGS is filled in per run.
DRIVER = r'''
import hashlib, json, os, shutil, subprocess, sys, time, zipfile
from pathlib import Path
S = json.loads(SETTINGS)
transfer = Path(S["transfer"])
root = Path(S["controlled_root"])
run = root / "runs" / S["run_id"]
incoming = transfer / (S["run_id"] + ".zip")
with open(incoming, "rb") as handle:
    assert hashlib.file_digest(handle, "sha256").hexdigest() == S["zip_sha256"], "snapshot digest"
run.mkdir(parents=True, exist_ok=False)
with zipfile.ZipFile(incoming) as bundle:
    for member in bundle.infolist():
        assert (run / member.filename).resolve().is_relative_to(run.resolve()), "snapshot path escapes"
    bundle.extractall(run)
sys.path.insert(0, str(run / "ci"))
sys.path.insert(0, str(run / "ci/v4"))
from source import source_identity
source_identity(run)
import budget, inventory
policy = budget.load_policy(run / "ci/v4/budget-policy.json")
env = dict(os.environ)
env.update(budget.controlled_env(policy, root), YUKI_V4_HOST="hjw")
prepend = list(S["path_prepend"])
env.update(S["toolchain_env"])
if S["platform"] == "windows":
    # The host's read-only Rust and MinGW installation; caches and targets stay in the controlled root.
    profile = json.loads((Path.home() / "yuki-core-tooling/environment.json").read_text(encoding="utf-8"))
    env.update(RUSTUP_HOME=profile["rustup_home"], YUKI_MINGW_BIN=profile["mingw_bin"])
    prepend += [str(Path(profile["cargo_home"]) / "bin"), profile["mingw_bin"]]
env["PATH"] = os.pathsep.join(prepend + [env.get("PATH", "")])
problems = budget.check_env(env, policy, root)
assert not problems, problems
observed = Path(S["lock"]) / ("observed-" + S["platform"] + ".json")
other = Path(S["lock"]) / ("observed-" + S["other_platform"] + ".json")

def measure():
    m = inventory.measure([root, transfer])
    if m["unreadable"]:
        raise OSError("controlled root not fully readable")
    elsewhere = json.loads(other.read_text(encoding="utf-8"))["post_cleanup"] if other.exists() else 0
    return max(m["logical"], m["allocated"]) + elsewhere

def reclaim():
    for stale in (root / "runs").iterdir():
        if stale != run:
            budget.inventory_remove(stale)

out = run / "out"
result = {}

def stage():
    if S["mode"] == "suite" and not (Path(env["CARGO_HOME"]) / "registry").exists():
        fetch = dict(env)
        fetch.pop("CARGO_NET_OFFLINE", None)
        subprocess.run(["cargo", "fetch", "--locked"], cwd=run, env=fetch, check=True)
    if S["mode"] == "suite":
        command = [sys.executable, "ci/suite.py", "--out", str(out)]
    else:
        command = [sys.executable, "ci/check.py", S["card"], "--out", str(out)]
        if S["fault"]:
            command += ["--fault", S["fault"]]
    result["exit_code"] = subprocess.run(command, cwd=run, env=env).returncode
    if result["exit_code"] == 0 and S["host_candidate"]:
        pack = [sys.executable, "ci/host_candidate.py", "--manifest", str(out / "manifest.json"),
                "--out", str(out / "handoff")]
        if S["dirty"]:
            pack.append("--development")
        subprocess.run(pack, cwd=run, env=env, check=True)
    if result["exit_code"] == 0 and S["release_candidate"]:
        subprocess.run([sys.executable, "ci/candidate_job.py", "native", "--manifest", str(out / "manifest.json"),
                        "--out", str(out / "release-host")], cwd=run, env=env, check=True)

def cleanup():
    with zipfile.ZipFile(transfer / (S["run_id"] + "-out.zip"), "w", zipfile.ZIP_DEFLATED) as bundle:
        for file in sorted(out.rglob("*")) if out.exists() else []:
            if file.is_file():
                bundle.write(file, file.relative_to(out))
    budget.inventory_remove(run)
    incoming.unlink()
    for leftover in (root / "tmp").iterdir():
        budget.inventory_remove(leftover)

lease = budget.Lease(S["lock"], "core:" + S["card"], policy, [root / "tmp"])
try:
    recovery = lease.acquire(timeout=6 * 3600)
    record = budget.stage(S["platform"] + ":" + S["card"], stage, measure, policy, reclaim=reclaim,
                          cleanup=cleanup, lease=lease)
finally:
    lease.release()
record["recovery"] = recovery
record["exit_code"] = result.get("exit_code")
observed.write_text(json.dumps({"post_cleanup": record["post_cleanup"], "at": record["finished"]}), encoding="utf-8")
(transfer / (S["run_id"] + "-k16.json")).write_text(json.dumps(record, indent=2), encoding="utf-8")
print(json.dumps({"run_id": S["run_id"], "exit_code": record["exit_code"], "k16": record["status"],
                  "peak_observed": record["peak_observed"], "post_cleanup": record["post_cleanup"]}))
'''


def ssh(host, *command, capture=False):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, *command],
                          check=True, capture_output=capture, text=True)


def settings(args, cfg, run_id, archive_sha, source):
    platform = "linux" if args.linux else "windows"
    spec = cfg["platforms"][platform]
    if platform == "windows":
        toolchain_env, path_prepend = {}, []  # read from the host's own tooling profile
        lock = "D:/yuki-v41/lock"
    else:
        toolchain_env = {"RUSTUP_HOME": "/opt/yuki-v41/rustup"}
        path_prepend = ["/opt/yuki-v41/cargo/bin"]
        lock = "/mnt/d/yuki-v41/lock"
    return {"run_id": run_id, "zip_sha256": archive_sha, "platform": platform,
            "other_platform": "windows" if platform == "linux" else "linux",
            "controlled_root": str(spec["controlled_root"]), "transfer": str(spec["transfer"]), "lock": lock,
            "toolchain_env": toolchain_env, "path_prepend": path_prepend,
            "mode": "suite" if args.card == "suite" else "card", "card": args.card, "fault": args.fault,
            "host_candidate": args.host_candidate, "release_candidate": args.release_candidate,
            "dirty": source["dirty"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("card", help="a registered card, or 'suite' for every card")
    parser.add_argument("--host", default="hjw")
    parser.add_argument("--linux", action="store_true", help="run in the host's WSL CI distribution")
    parser.add_argument("--host-candidate", action="store_true", help="also package the exact verified host or personal candidate")
    parser.add_argument("--release-candidate", action="store_true", help="package a clean verified CORE-039 release on HJW")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fault", choices=["swap", "empty"])
    args = parser.parse_args()
    out = args.out.resolve()
    if args.release_candidate and (args.card != "CORE-039" or args.host_candidate):
        parser.error("release packaging requires CORE-039")
    if args.host_candidate and args.card not in HOST_CANDIDATES:
        parser.exit(2, "host candidate requires one of " + ", ".join(sorted(HOST_CANDIDATES)) + "\n")
    if out.exists():
        parser.exit(2, "output exists; choose a new attempt\n")
    roots = budget.load_roots()
    cfg = budget.host(roots, args.host)
    local = budget.host(roots, "mac")["controlled_root"] / "transfer"
    local.mkdir(parents=True, exist_ok=True)
    source = source_identity(ROOT)
    run_id = args.card + "-" + source["tree_sha256"][:12] + "-" + uuid.uuid4().hex[:8]
    archive = local / (run_id + ".zip")
    driver = local / (run_id + "-driver.py")
    launcher = local / (run_id + "-launch.sh")
    fetched = local / (run_id + "-out.zip")
    try:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for name in source["files"]:
                bundle.write(ROOT / name, name)
            bundle.writestr(".yuki-source.json", json.dumps(source, ensure_ascii=False))
        values = settings(args, cfg, run_id, digest(archive.read_bytes()), source)
        driver.write_text("SETTINGS = " + repr(json.dumps(values)) + "\n" + DRIVER, encoding="utf-8")
        files = [archive, driver]
        if args.linux:
            spec = cfg["platforms"]["linux"]
            # systemd needs a moment after the distribution boots; the driver runs as the CI user
            # under a memory ceiling so the shared WSL VM keeps room for the other distributions.
            launcher.write_text(
                "for i in $(seq 60); do systemctl show-environment >/dev/null 2>&1 && break; sleep 1; done\n"
                f"exec systemd-run --quiet --wait --collect --pipe -p MemoryMax={spec['memory_max']} "
                f"-p User={spec['wsl_user']} python3.12 /mnt/d/yuki-v41/transfer/{run_id}-driver.py\n",
                encoding="utf-8", newline="\n")
            files.append(launcher)
        remote = "D:/yuki-v41/transfer/"
        ssh(args.host, "if not exist D:\\yuki-v41\\transfer mkdir D:\\yuki-v41\\transfer")
        subprocess.run(["scp", "-q", *map(str, files), args.host + ":" + remote], check=True)
        if args.linux:
            command = [f'"{WSL}"', "--distribution", spec["wsl_distribution"], "--user", "root", "--exec",
                       "/bin/sh", f"/mnt/d/yuki-v41/transfer/{run_id}-launch.sh"]
        else:
            command = ["python", f"D:/yuki-v41/transfer/{run_id}-driver.py"]
        try:
            ssh(args.host, *command)
        finally:
            subprocess.run(["scp", "-q", args.host + ":" + remote + run_id + "-out.zip",
                            args.host + ":" + remote + run_id + "-k16.json", str(local) + "/"], check=False)
            ssh(args.host, "del /q " + " ".join(f"D:\\yuki-v41\\transfer\\{run_id}{suffix}" for suffix in
                                                (".zip", "-driver.py", "-launch.sh", "-out.zip", "-k16.json"))
                + " 2>nul & exit 0")
        out.mkdir(parents=True, exist_ok=False)
        with zipfile.ZipFile(fetched) as bundle:
            for member in bundle.infolist():
                if not (out / member.filename).resolve().is_relative_to(out):
                    raise ValueError("artifact path escapes output")
            bundle.extractall(out)
        k16 = local / (run_id + "-k16.json")
        (out / "k16-stage.json").write_bytes(k16.read_bytes())
        record = json.loads(k16.read_bytes())
    finally:
        for leftover in (archive, driver, launcher, fetched, local / (run_id + "-k16.json")):
            leftover.unlink(missing_ok=True)
    summary = json.loads((out / ("suite.json" if args.card == "suite" else "manifest.json")).read_text(encoding="utf-8"))
    status = ("verified" if summary.get("verified") else "failed") if args.card == "suite" else summary["status"]
    print(json.dumps({"out": str(out), "platform": "linux" if args.linux else "windows", "status": status,
                      "k16": record["status"], "peak_observed": record["peak_observed"],
                      "source_commit": source["commit"], "source_tree": source["tree_sha256"]}))
    return record["exit_code"] or 0


if __name__ == "__main__":
    sys.exit(main())
