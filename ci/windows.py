"""Run a card or the whole suite on the SSH test host, inside its controlled roots.

python ci/windows.py CORE-NNN --out OUT          # Windows, one card
python ci/windows.py suite --out OUT             # Windows, every registered card
python ci/windows.py suite --linux --out OUT     # Linux, in the host's WSL CI distribution on D:
python ci/windows.py EXT-NNN --repo CHECKOUT --out OUT   # another repository's card, either platform

Another repository's snapshot is its own checkout, with this runner under .yuki-runner/ and the
yuki-core files its ci/v4/core-tools.lock.json pins under .yuki-core-tools/, read from the pinned
commit's git objects here and checked against the lock. Its card runs in the same slot and K16 stage.

Every remote path comes from ci/v4/roots.json. The hashed source snapshot travels through the
host's transfer directory, never C:\\Users, under a fresh UUID. On the host the driver takes the
single build slot before it creates, unpacks or measures anything; keeps every cache, temporary
and target directory in the controlled root (CARGO_TARGET_DIR is shared between runs); measures
the whole host before, during and after the stage; and removes its snapshot and run directory.
It leaves two evidence files and reports their digests. They are deleted from the host only once
both are fetched here and match.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

from source import digest, source_identity

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ci/v4"))
import budget  # noqa: E402

HOST_CANDIDATES = {"CORE-026", "CORE-013", "CORE-015", "CORE-014", "CORE-032", "CORE-033", "CORE-034", "CORE-038",
                   "CORE-050", "CORE-036", "CORE-035", "CORE-051", "CORE-048", "CORE-058", "CORE-037", "CORE-055",
                   "CORE-057"}
# The repositories whose cards this runner carries, by card prefix: the name their slot takes, the
# wrapper a card runs from the root of their unpacked checkout, and the manifest status that passes.
# Another repository's manifest also names its card and the snapshot it ran from, in its own shape.
# Each manifest also declares its evidence files and their SHA-256, under "declares".
REPOS = {"CORE": {"slot": "core", "wrapper": "ci/check.py", "passes": "verified", "binds": None,
                  "declares": "artifacts"},
         "EXT": {"slot": "extensions", "wrapper": "ci/check.py", "passes": "PASS", "declares": "files",
                 "binds": lambda card, snapshot, m: m.get("task") == card and m.get("phase") == "acceptance"
                 and m.get("source_snapshot_sha256") == snapshot},
         "DESK": {"slot": "desktop", "wrapper": "build-tools/check-v41.mjs", "passes": "verified",
                  "declares": "artifacts",
                  "binds": lambda card, snapshot, m: m.get("card") == card
                  and (m.get("source") or {}).get("snapshot_sha256") == snapshot}}
CORE = ROOT  # the yuki-core checkout whose git objects hold the files another repository's lock pins
RUNNER, TOOLS = ".yuki-runner/", ".yuki-core-tools"  # where another repository's snapshot carries them
RESERVED = (RUNNER.rstrip("/"), TOOLS, ".yuki-source.json")  # never a name of that repository's own


def plain(name):
    """A name as Windows unpacks it, for comparison: trailing dots and spaces dropped, case folded."""
    return name.rstrip(" .").casefold()


def reserved(name):
    """Whether a snapshot path unpacks on Windows into a name the runner adds: its first component,
    with "\\" a separator there, compared as Windows unpacks it."""
    return plain(re.split(r"[\\/]", name)[0]) in RESERVED


def undelivered(out, declared):
    """The evidence files a manifest declares that are not in out, a regular file inside it, with the
    SHA-256 it states. A manifest that declares none has delivered no evidence."""
    if not isinstance(declared, dict) or not declared:
        return ["its evidence list"]
    return [name for name, expected in declared.items()
            if not (out / name).resolve().is_relative_to(out.resolve()) or (out / name).is_symlink()
            or not (out / name).is_file() or digest((out / name).read_bytes()) != expected]


def prefetches(spec):
    """The Cargo.lock files, by path in the checkout, whose crates the runner fetches before a card's run builds
    offline: the root lock for a Rust card, and the lock a card names in "prefetch" for what its case builds, as
    CORE-074's probes build the SDK crates from sdk/rust/Cargo.lock. Any other card fetches nothing."""
    return (["Cargo.lock"] if spec.get("rust") else []) + ([spec["prefetch"]] if spec.get("prefetch") else [])


RUNNER_FILES = ("ci/windows.py", "ci/source.py", "ci/v4/budget.py", "ci/v4/inventory.py")  # drive()'s imports
MARK = "YUKI-V4-RUN "  # prefixes the driver's last line: its result and evidence digests
# wsl.exe matches its options and values on the raw command line, so they go unquoted: a quoted
# "--distribution" is not an option, and wsl.exe runs the whole line in the default distribution.
UNQUOTED = re.compile(r"[A-Za-z0-9._/:+-]+")

# Runs on the host with its own Python. It takes the slot before anything is unpacked, so the
# driver itself is imported from the verified snapshot, and it uses exactly the roots and policy the
# launcher used, checked against their digests. SETTINGS is filled in per run.
DRIVER = r'''
import hashlib, json, sys
S = json.loads(SETTINGS)


def sent(path, expected):
    with open(path, "rb") as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != expected:
        raise SystemExit(path + " is not what the launcher sent")
    return data


sent(S["snapshot"], S["zip_sha256"])
roots, policy = (json.loads(sent(S[name + "_path"], S[name + "_sha256"])) for name in ("roots", "policy"))
sys.path[:0] = [S["snapshot"] + "/" + S["runner"] + "ci/v4", S["snapshot"] + "/" + S["runner"] + "ci"]
import windows
sys.exit(windows.drive(S, roots, policy))
'''


def repository(card):
    """The REPOS entry a card belongs to by its prefix, or None; the suite is yuki-core's."""
    return REPOS["CORE"] if card == "suite" else REPOS.get(card.split("-", 1)[0])


def card_command(card, out):
    """How another repository's card runs from the root of its unpacked checkout."""
    wrapper = REPOS[card.split("-", 1)[0]]["wrapper"]
    return [sys.executable if wrapper.endswith(".py") else "node", wrapper, card, "--out", str(out)]


def core_tools(repo):
    """{path: bytes} of every yuki-core file repo's lock pins, read from the pinned commit's git objects
    in CORE, never from its working tree, each checked against the SHA-256 the lock states."""
    lock = json.loads((repo / "ci/v4/core-tools.lock.json").read_bytes())
    if not re.fullmatch(r"[0-9a-f]{40}", str(lock.get("commit"))) or not lock.get("files"):
        raise ValueError("the lock does not pin a full yuki-core commit and its files")
    kind = subprocess.run(["git", "--no-optional-locks", "-C", str(CORE), "cat-file", "-t", lock["commit"]],
                          capture_output=True, text=True)
    if kind.returncode or kind.stdout.strip() != "commit":
        raise ValueError(f"yuki-core holds no commit {lock['commit']}")
    files = {}
    for path, expected in sorted(lock["files"].items()):
        if not re.fullmatch(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*", path) or ".." in path.split("/"):
            raise ValueError("the lock names a path outside yuki-core: " + path)
        blob = subprocess.run(["git", "--no-optional-locks", "-C", str(CORE), "cat-file", "blob",
                               lock["commit"] + ":" + path], capture_output=True)
        if blob.returncode or digest(blob.stdout) != expected:
            raise ValueError(f"yuki-core {lock['commit']} holds no {path} with the SHA-256 the lock pins")
        files[path] = blob.stdout
    return files


def drive(S, roots, policy, measure=None):
    """The host side of one run: take the slot, then measure, unpack and run in one K16 stage, with
    the roots and policy the launcher sent; the run's own processes read the same files. Prints MARK
    and its result as the last line. Exits 0 only when the card or suite and the K16 stage both pass."""
    snapshot = Path(S["snapshot"])
    entry = roots["hosts"][S["host"]]
    cfg = budget.host(roots, S["host"])
    spec = entry["platforms"][budget.platform_key(entry)]
    root = cfg["controlled_root"]
    env_root = cfg["env_root"]
    transfer = cfg["platforms"][budget.platform_key(entry)]["transfer"]
    evidence = {"out": transfer / (S["run_id"] + "-out.zip"), "k16": transfer / (S["run_id"] + "-k16.json")}
    kind = repository(S["card"])
    lease = budget.Lease(cfg["lock"], kind["slot"] + ":" + S["card"], policy, cfg)
    result = {}
    try:
        lease.acquire(timeout=S.get("wait_seconds", 6 * 3600))
        controlled = budget.controlled_env(policy, root, env_root)
        run = root / "runs" / lease.token  # named by its holder: reclaim keeps only the current one
        out = run / "out"

        def stage():
            budget.make_real_dir(run)
            with zipfile.ZipFile(snapshot) as bundle:
                for member in bundle.infolist():
                    if not (run / member.filename).resolve().is_relative_to(run.resolve()):
                        raise ValueError("snapshot path escapes the run directory")
                bundle.extractall(run)
            source_identity(run)
            env = dict(os.environ, **controlled, **budget.toolchain_env(cfg))
            env.update(YUKI_V4_HOST=S["host"], YUKI_V4_LEASE=lease.token, YUKI_V4_ROOTS_PATH=S["roots_path"],
                       YUKI_V4_POLICY_PATH=S["policy_path"])
            if kind is not REPOS["CORE"]:  # the carried yuki-core files, checked again by the card's own loader
                env.update(YUKI_CORE_TOOLS_DIR=str(run / TOOLS), YUKI_SOURCE_SNAPSHOT_SHA256=S["zip_sha256"],
                           YUKI_V4_PYTHON=sys.executable)
            prepend = list(spec.get("path_prepend", []))
            if spec.get("tooling_profile"):
                # The host's read-only Rust and MinGW installation; caches and targets stay in the controlled root.
                profile = json.loads(budget.expand(spec["tooling_profile"]).read_text(encoding="utf-8"))
                env.update(RUSTUP_HOME=profile["rustup_home"], YUKI_MINGW_BIN=profile["mingw_bin"])
                prepend += [str(Path(profile["cargo_home"]) / "bin"), profile["mingw_bin"]]
            env["PATH"] = os.pathsep.join(prepend + [env.get("PATH", "")])
            problems = budget.check_env(env, policy, root, env_root)
            if problems:
                raise RuntimeError("; ".join(problems))
            # The switch may have emptied this platform's cargo downloads while another one built: what
            # the offline cache cannot give is fetched before the run, which then builds offline.
            cards = json.loads((run / "ci/checks.json").read_bytes())["cards"] if kind is REPOS["CORE"] else {}
            for lock in ["Cargo.lock"] if S["mode"] == "suite" else prefetches(cards.get(S["card"], {})):
                budget.fetch_crates(run / Path(lock).parent, env)  # cargo there takes the manifest beside the lock
            if S["mode"] == "suite":
                command = [sys.executable, "ci/suite.py", "--out", str(out)]
            elif kind is not REPOS["CORE"]:
                command = card_command(S["card"], out)
            else:
                command = [sys.executable, "ci/check.py", S["card"], "--out", str(out)]
                command += ["--fault", S["fault"]] if S["fault"] else []
            result["exit_code"] = budget.execute(command, cwd=run, env=env).returncode
            if result["exit_code"]:
                raise RuntimeError(f"{S['card']} exited {result['exit_code']}")
            if S["host_candidate"]:
                pack = [sys.executable, "ci/host_candidate.py", "--manifest", str(out / "manifest.json"),
                        "--out", str(out / "handoff")]
                budget.execute(pack + (["--development"] if S["dirty"] else []), cwd=run, env=env, check=True)
            if S["release_candidate"]:
                budget.execute([sys.executable, "ci/candidate_job.py", "native", "--manifest", str(out / "manifest.json"),
                                "--out", str(out / "release-host")], cwd=run, env=env, check=True)

        def unreadable(error):
            raise error

        def pack():  # the run's own files only: a link is never followed, into a folder or to a file
            with zipfile.ZipFile(evidence["out"], "w", zipfile.ZIP_DEFLATED) as bundle:
                if not out.is_dir() or out.is_symlink() or os.path.isjunction(out):
                    return  # an output folder that is a link names files elsewhere: nothing is packed
                # A folder that cannot be read stops the packing, and with it the cleanup, so the run
                # keeps the only copy; a link or junction is pruned before the walk goes below it.
                for folder, folders, files in os.walk(out, followlinks=False, onerror=unreadable):
                    folders[:] = sorted(f for f in folders if not os.path.islink(os.path.join(folder, f))
                                        and not os.path.isjunction(os.path.join(folder, f)))
                    for name in sorted(files):
                        file = Path(folder) / name
                        if not file.is_symlink() and file.is_file():
                            bundle.write(file, file.relative_to(out))

        def cleanup():
            if (out / "suite.json").is_file():  # the run directory goes; the record still names it
                result["suite_sha256"] = digest((out / "suite.json").read_bytes())
            pack()
            if run.exists():
                budget.inventory_remove(run)
            snapshot.unlink(missing_ok=True)
            budget.empty(env_root / policy["controlled_env"]["TMPDIR"])

        def save(record):  # also when Ctrl-C ends the stage
            if not evidence["out"].exists():
                pack()  # the stage ran no cleanup: its slot was lost, so it deletes nothing
            summary = out / "suite.json"  # binds the record to this run for the merge gate
            record.update(recovery=lease.recovery, exit_code=result.get("exit_code"),
                          suite_sha256=digest(summary.read_bytes()) if summary.is_file() else result.get("suite_sha256"),
                          policy_sha256=S["policy_sha256"], roots_sha256=S["roots_sha256"],
                          validation=budget.validate(record, policy))
            evidence["k16"].write_bytes(json.dumps(record, indent=2).encode())

        record = budget.stage(S["platform"] + ":" + S["card"], stage, measure or (lambda: budget.observe_host(cfg)),
                              policy, reclaim=lease.reclaim, cleanup=cleanup, lease=lease, save=save,
                              switch=lease.reclaim_inactive)
    finally:
        lease.release()
    passed = (record["exit_code"] == 0 and record["status"] == "pass" and not record["validation"]
              and (S["mode"] != "suite" or bool(record.get("suite_sha256"))))
    print(MARK + json.dumps({"run_id": S["run_id"], "exit_code": record["exit_code"], "k16": record["status"],
                             "peak_observed": record["peak_observed"], "post_cleanup": record["post_cleanup"],
                             "evidence": {k: digest(p.read_bytes()) for k, p in evidence.items() if p.exists()}}),
          flush=True)
    return 0 if passed else 1


def cmd(*arguments):
    """One cmd.exe command line (the Windows OpenSSH shell) with every argument double-quoted."""
    for argument in arguments:
        if any(c in argument for c in '"%^&|<>\r\n'):
            raise ValueError("an argument cmd.exe cannot carry: " + argument)
    return " ".join('"' + argument + '"' for argument in arguments)


def windows_path(path):
    return str(path).replace("/", "\\")


def ssh(host, command, capture=False):
    # A Windows tool may print in the console's code page; the result line itself is ASCII JSON.
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, command],
                          capture_output=capture, text=True, encoding="utf-8", errors="replace")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("card", help="a registered card, or 'suite' for every card")
    parser.add_argument("--host", default="hjw")
    parser.add_argument("--linux", action="store_true", help="run in the host's WSL CI distribution")
    parser.add_argument("--host-candidate", action="store_true", help="also package the exact verified host or personal candidate")
    parser.add_argument("--release-candidate", action="store_true", help="package a clean verified CORE-039 release on HJW")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fault", choices=["swap", "empty"])
    parser.add_argument("--repo", type=Path, help="another repository's checkout, whose own card this is")
    args = parser.parse_args()
    out = args.out.resolve()
    kind = repository(args.card)
    foreign = kind is not None and kind is not REPOS["CORE"]
    if kind is None or foreign != (args.repo is not None):
        parser.exit(2, "a yuki-core card runs from this checkout, another repository's card from its --repo\n")
    repo = args.repo.resolve() if foreign else ROOT
    if foreign and (args.fault or args.host_candidate or args.release_candidate
                    or not re.fullmatch(r"[A-Z]+-[0-9]{3}", args.card) or not (repo / kind["wrapper"]).is_file()):
        parser.exit(2, "not a card of " + str(repo) + ": " + args.card + "\n")
    if not foreign and args.card != "suite" and args.card not in json.loads((ROOT / "ci/checks.json").read_bytes())["cards"]:
        parser.exit(2, "not a registered card: " + args.card + "\n")
    if args.release_candidate and (args.card != "CORE-039" or args.host_candidate):
        parser.error("release packaging requires CORE-039")
    if args.host_candidate and args.card not in HOST_CANDIDATES:
        parser.exit(2, "host candidate requires one of " + ", ".join(sorted(HOST_CANDIDATES)) + "\n")
    if out.exists():
        parser.exit(2, "output exists; choose a new attempt\n")
    # Exactly these bytes go to the driver, which checks them against their digests and uses them.
    sent = {"roots": budget.roots_path().read_bytes(), "policy": budget.policy_path().read_bytes()}
    roots, policy = json.loads(sent["roots"]), json.loads(sent["policy"])
    platforms = roots["hosts"][args.host]["platforms"]  # remote paths stay text, never this machine's paths
    platform = "linux" if args.linux else "windows"
    spec = platforms[platform]
    shared = platforms["windows"]["transfer"]  # the transfer directory as SSH on Windows sees it
    here = spec["transfer"]  # and as the driver on the run's platform sees it
    if args.linux and not all(UNQUOTED.fullmatch(value) for value in (spec["wsl_distribution"], here)):
        parser.exit(2, "the WSL distribution and transfer path must be plain text wsl.exe takes unquoted\n")
    try:
        carried = core_tools(repo) if foreign else {}  # before any file: a lock that does not hold refuses here
    except (OSError, ValueError) as error:
        parser.exit(2, f"the yuki-core files {repo} pins cannot be had: {error}\n")
    local = budget.host(roots, "mac")["controlled_root"] / "transfer"
    local.mkdir(parents=True, exist_ok=True)
    if foreign and os.path.lexists(repo / RESERVED[2]):  # another repository is read by git, never by its own record
        parser.exit(2, f"{repo} carries a source record of its own; run from a plain checkout\n")
    source = source_identity(repo)
    taken = [name for name in source["files"] if foreign and reserved(name)]
    if taken:
        parser.exit(2, f"{repo} uses the names the runner adds to its snapshot: {', '.join(taken)}\n")
    run_id = uuid.uuid4().hex
    launch = run_id + "-launch.sh"
    inputs = [run_id + ".zip", run_id + "-driver.py", run_id + "-roots.json", run_id + "-policy.json"]
    inputs += [launch] if args.linux else []
    outputs = [run_id + "-out.zip", run_id + "-k16.json"]
    report = None
    verified = published = False
    try:
        for name in sent:
            (local / f"{run_id}-{name}.json").write_bytes(sent[name])
        with zipfile.ZipFile(local / inputs[0], "w", zipfile.ZIP_DEFLATED) as bundle:
            for name in source["files"]:
                bundle.write(repo / name, name)
            bundle.writestr(".yuki-source.json", json.dumps(source, ensure_ascii=False))
            for name in RUNNER_FILES if foreign else ():
                bundle.write(ROOT / name, RUNNER + name)
            for name, data in carried.items():
                bundle.writestr(TOOLS + "/" + name, data)
        values = {"run_id": run_id, "zip_sha256": digest((local / inputs[0]).read_bytes()), "host": args.host,
                  "platform": platform, "snapshot": here + "/" + inputs[0], "mode": "suite" if args.card == "suite" else "card",
                  "card": args.card, "fault": args.fault, "host_candidate": args.host_candidate,
                  "release_candidate": args.release_candidate, "dirty": source["dirty"],
                  "runner": RUNNER if foreign else "",
                  **{f"{name}_path": f"{here}/{run_id}-{name}.json" for name in sent},
                  **{f"{name}_sha256": digest(data) for name, data in sent.items()}}
        (local / inputs[1]).write_text("SETTINGS = " + repr(json.dumps(values)) + "\n" + DRIVER, encoding="utf-8")
        if args.linux:
            # systemd needs a moment after the distribution boots, and systemd-run --wait --pipe needs
            # systemd itself on the system bus, which comes up after systemd answers on its private
            # socket; without it nothing is dispatched. Thirty probes of at most two seconds, two
            # seconds apart, bound the wait to two minutes without reading a clock WSL may step. The
            # driver runs as the CI user under a memory
            # ceiling so the shared WSL VM keeps room for the other distributions, and is the kernel's
            # first victim should the VM itself run short. An OOM kill ends only its victim: under the
            # default OOMPolicy=stop it ended the driver too, which then left no evidence and never
            # released the slot.
            (local / launch).write_text(
                "ready=; for i in $(seq 30); do busctl --system --timeout=2 call org.freedesktop.systemd1 "
                "/org/freedesktop/systemd1 org.freedesktop.DBus.Peer Ping >/dev/null 2>&1 && ready=1 && break; "
                "sleep 2; done\n"
                '[ -n "$ready" ] || { echo "systemd never answered on the system bus" >&2; exit 75; }\n'
                f"exec systemd-run --quiet --wait --collect --pipe -p MemoryMax={shlex.quote(spec['memory_max'])} "
                "-p OOMPolicy=continue -p OOMScoreAdjust=1000 "
                f"-p User={shlex.quote(spec['wsl_user'])} python3.12 {shlex.quote(here + '/' + inputs[1])}\n",
                encoding="utf-8", newline="\n")
        ssh(args.host, "if not exist " + cmd(windows_path(shared)) + " mkdir " + cmd(windows_path(shared)))
        subprocess.run(["scp", "-q", *[str(local / name) for name in inputs], args.host + ":" + shared + "/"], check=True)
        if args.linux:
            command = " ".join([cmd(spec["wsl_exe"]), "--distribution", spec["wsl_distribution"], "--user", "root",
                                "--exec", "/bin/sh", here + "/" + launch])
        else:
            command = cmd("python", windows_path(shared + "/" + inputs[1]))
        ran = ssh(args.host, command, capture=True)
        print(ran.stdout or "", end="", flush=True)
        print(ran.stderr or "", end="", file=sys.stderr, flush=True)
        marked = [line for line in (ran.stdout or "").splitlines() if line.startswith(MARK)]
        report = json.loads(marked[-1][len(MARK):]) if marked else None
        report = report if isinstance(report, dict) and report.get("run_id") == run_id else None
        subprocess.run(["scp", "-q", *[args.host + ":" + shared + "/" + name for name in outputs], str(local) + "/"],
                       check=False)
        fetched = {"out": local / outputs[0], "k16": local / outputs[1]}
        verified = report is not None and all(
            path.is_file() and digest(path.read_bytes()) == report["evidence"].get(name) for name, path in fetched.items())
        remote = [shared + "/" + name for name in outputs]
        if not verified:
            print(json.dumps({"status": "failed", "failure": "evidence not fetched and verified; kept on the host",
                              "remote_evidence": remote}))
            return 1
        # The output appears whole or not at all, and only then does the host's copy go.
        partial = out.parent / f".{out.name}.{run_id}.partial"
        try:
            partial.mkdir(parents=True)
            with zipfile.ZipFile(fetched["out"]) as bundle:
                for member in bundle.infolist():
                    if not (partial / member.filename).resolve().is_relative_to(partial.resolve()):
                        raise ValueError("artifact path escapes output")
                bundle.extractall(partial)
            (partial / "k16-stage.json").write_bytes(fetched["k16"].read_bytes())
            os.rename(partial, out)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            if partial.exists():
                shutil.rmtree(partial, ignore_errors=True)
            print(json.dumps({"status": "failed", "failure": "verified evidence could not be published: " + str(error),
                              "local_evidence": [str(p) for p in fetched.values()], "remote_evidence": remote}))
            return 1
        published = True
        record = json.loads(fetched["k16"].read_bytes())
        ssh(args.host, "del /q " + cmd(*[windows_path(name) for name in remote]))
    finally:
        ssh(args.host, "del /q " + cmd(*[windows_path(shared + "/" + name) for name in inputs]) + " 2>nul & exit 0")
        # A verified archive that could not be published here stays, as its remote copy does.
        for name in inputs + (outputs if published or not verified else []):
            (local / name).unlink(missing_ok=True)
    summary = out / ("suite.json" if args.card == "suite" else "manifest.json")
    summary = json.loads(summary.read_text(encoding="utf-8")) if summary.exists() else {}
    status = ("verified" if summary.get("verified") else "failed") if args.card == "suite" else summary.get("status", "failed")
    problems = budget.validate(record, policy)
    if record.get("stage") != platform + ":" + args.card:
        problems.append(f"the K16 record is of stage {record.get('stage')}, not {platform}:{args.card}")
    if kind["binds"] and not kind["binds"](args.card, values["zip_sha256"], summary):
        status = "not this run's: " + str(status)  # another card's, another phase's or another snapshot's
    missing = undelivered(out, summary.get(kind["declares"])) if args.card != "suite" else []
    if missing:
        status = "evidence it declares did not arrive whole: " + ", ".join(missing)
    passed = (status == ("verified" if args.card == "suite" else kind["passes"]) and record["status"] == "pass"
              and not problems and report.get("exit_code") == 0)
    print(json.dumps({"out": str(out), "platform": platform, "status": status if passed else "failed",
                      "card_status": status, "k16": record["status"], "k16_problems": record["problems"] + problems,
                      "peak_observed": record["peak_observed"], "source_commit": source["commit"],
                      "source_tree": source["tree_sha256"]}))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
