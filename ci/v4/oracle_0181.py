"""CORE-062 source-only oracle. This command never fetches or updates the 0171 baseline."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

UPSTREAM = "9abc77ad5269ed2bb5a2bb41790bd749acef9252"
TREE = "0b09280ad1f396aee3a6dc55f46de2d8abc3b207"
BASE = "b4d04bf937150fa0b4e724acd1dfb365338e1faf"
DESKTOP = "ddf318b85a46d6caf36fae669eafbc30b3fe4514"
LOCK = Path(__file__).resolve().parents[2] / "baseline/v4/upstream-0181.lock.json"
REVIEWED = "2731257227435f5fd506d33d4a28176afb62039e6f4df14979f01d78362315e6"
MIGRATIONS = "migrations/versions/"
WORK_CASES = "tests/unit/test_work_history_scans.py"
PLUGIN = "src/yuki_plugin_sdk/api.py"
CLIENT = "src/yuki/client_api/version.py"
CONNECTOR = "packages/yuki-agent-connector/src/yuki_agent_connector/__init__.py"
COUNTS = dict(added=727, deleted=521, modified=904, base_entries=2903, target_entries=3109, rename_detection=False)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def object_id(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}".encode() + b"\0" + data).hexdigest()


def literal(data, key):
    values = [node.value for node in ast.parse(data).body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and any(isinstance(target, ast.Name) and target.id == key
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    require(len(values) == 1, f"expected one {key} declaration")
    return ast.literal_eval(values[0])


def revisions(data):
    rev, parent = (literal(data, name) for name in ("revision", "down_revision"))
    require(isinstance(rev, str) and (parent is None or isinstance(parent, str)), "unsupported merge revision")
    return rev, parent


def lineage(chain):
    require(len(chain) == 131, "expected the entire release chain")
    successors = {}
    for revision, row in chain.items():
        parent = row["parent"]
        require(parent is None or parent in chain, "unknown revision")
        require(parent not in successors, "additional branch or base")
        successors[parent] = revision
    path, current = [], None
    while current in successors:
        current = successors[current]
        require(current not in path, "cycle")
        path.append(current)
    require(len(path) == len(chain) and path[0] == "0048" and path[-1] == "0181", "wrong lineage or heads")
    return path


def tree_hash(rows):
    # Construct Git trees from the recursive listing. A folder sorts as its name plus "/".
    root = {}
    for name, row in rows.items():
        parts, node = name.split("/"), root
        for folder in parts[:-1]:
            node = node.setdefault(folder, {})
        node[parts[-1]] = row["mode"], row["sha"]

    def encode(node):
        members = []
        for name, entry in node.items():
            directory = isinstance(entry, dict)
            mode, oid = ("40000", encode(entry)) if directory else entry
            members.append((name.encode() + (b"/" if directory else b""),
                            f"{mode} {name}".encode() + b"\0" + bytes.fromhex(oid)))
        return object_id("tree", b"".join(data for _, data in sorted(members)))

    return encode(root)


def read(path):
    return json.loads(path.read_bytes())


def git(repo, *args):
    return subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args],
                          capture_output=True, check=True).stdout


def sources(reference, repo, audit):
    tree = read(reference / "tree.json")
    require(tree["sha"] == UPSTREAM and tree["truncated"] is False, "partial tree or wrong upstream")
    rows = {row["path"]: row for row in tree["tree"] if row["type"] == "blob"}
    require(tree_hash(rows) == TREE, "Git tree differs from the release")
    before = {}
    for entry in git(repo, "ls-tree", "-rz", BASE).split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            before[path.decode()] = meta.decode().split()[2]
    changes = dict(added=len(rows.keys() - before.keys()), deleted=len(before.keys() - rows.keys()),
                   modified=sum(rows[p]["sha"] != before[p] for p in rows.keys() & before.keys()),
                   base_entries=len(before), target_entries=len(rows), rename_detection=False)
    require(changes == COUNTS == read(audit / "upstream-sources.json")["path_changes"], "incomplete comparison")
    scripts, seen = {}, set()
    with tarfile.open(reference / "yuki-9abc77ad.tar.gz", mode="r|gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            prefix, _, name = member.name.partition("/")
            require(prefix == f"Yuki-{UPSTREAM}" and member.isfile() and name in rows and name not in seen,
                    "unexpected source archive member")
            body = archive.extractfile(member).read()
            require(object_id("blob", body) == rows[name]["sha"], f"changed upstream file {name}")
            seen.add(name)
            if name.startswith(MIGRATIONS) or name in (CLIENT, PLUGIN, CONNECTOR, WORK_CASES):
                scripts[name] = body
    require(seen == rows.keys(), "missing archive member")
    return changes, scripts


def history(reference, audit):
    commits = {}
    for number in (1, 2, 3):
        page = read(reference / f"compare{number}.json")
        require(page["base_commit"]["sha"] == BASE and page["total_commits"] == 278, "wrong history")
        for row in page["commits"]:
            require(row["sha"] not in commits, "overlapping compare pages")
            commits[row["sha"]] = row
    groups = read(audit / "commit-dispositions.json")
    target = [oid for group in groups for oid in group["commits"]]
    require(len(groups) == len({g["pr"] for g in groups}) == 74 and len(target) == len(commits) == 278
            and set(target) == commits.keys(), "partial commit coverage")
    previous = BASE
    for group in groups:
        head = commits[group["commit"]]
        require(group["commit"] in group["commits"] and head["parents"][0]["sha"] == previous
                and f"#{group['pr']}" in head["commit"]["message"].splitlines()[0], "wrong PR history")
        previous = head["sha"]
    require(previous == UPSTREAM and commits[UPSTREAM]["commit"]["tree"]["sha"] == TREE, "wrong release endpoint")
    return [{key: row[key] for key in ("pr", "commit", "commits")} for row in groups]


def migrations(scripts, audit):
    mapped = read(audit / "source-map.json")["alembic"]
    chain = {}
    for name, data in scripts.items():
        if not name.startswith(MIGRATIONS):
            continue
        rev, parent = revisions(data)
        require(rev not in chain and rev in mapped and mapped[rev]["down_revision"] == parent
                and mapped[rev]["source"].split("#")[0] == name, f"revision mismatch at {name}")
        chain[rev] = dict(parent=parent, path=name, blob=object_id("blob", data), sha256=hashlib.sha256(data).hexdigest())
    order = lineage(chain)
    delta = read(audit / "migration-map.json")
    require([row["version"] for row in delta] == order[order.index("0156") + 1:] and len(delta) == 25,
            "incomplete migration map")
    for row in delta:
        require(chain[row["version"]] == dict(parent=row["down_revision"], path=row["path"],
                                               blob=row["blob_sha"], sha256=row["sha256"]), "migration bytes drifted")
    return chain, delta

def effects(scripts):
    """Read the frozen predicate and the original verdicts without importing upstream code."""
    migration = next(v for k, v in scripts.items() if k.startswith(MIGRATIONS + "0174_"))
    predicate = literal(migration, "_UNRESOLVED")
    data = scripts[WORK_CASES]
    settled = literal(data, "_SETTLED")
    fixtures = next(node.value for node in ast.parse(data).body if isinstance(node, ast.Assign)
                    and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "EFFECT_CASES")

    def decode(node):
        if isinstance(node, ast.Name) and node.id == "_SETTLED":
            return settled
        if isinstance(node, ast.Tuple):
            return [decode(v) for v in node.elts]
        if isinstance(node, ast.Dict):
            result = {}
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None:
                    result.update(decode(value))
                else:
                    result[ast.literal_eval(key)] = decode(value)
            return result
        return ast.literal_eval(node)

    return dict(predicate=predicate, cases=decode(fixtures), test_source=WORK_CASES,
                test_blob=object_id("blob", data))


def features(scripts, desktop, audit):
    api = read(audit / "api-operations.json")
    source = json.loads(git(desktop, "show", DESKTOP + ":contracts/source.json"))
    require(api["reference_commit"] == DESKTOP and source["commit"] == source["admin"]["commit"] == UPSTREAM,
            "wrong Desktop reference")
    for role, item in (("client", source), ("admin", source["admin"])):
        data = git(desktop, "show", DESKTOP + ":contracts/" + item["file"])
        require(hashlib.sha256(data).hexdigest() == item["sha256"] == api["reference_sha256"][role],
                "wrong Desktop contract")
    connector = json.loads(git(desktop, "show", DESKTOP + ":contracts/connector.json"))
    ssh = json.loads(git(desktop, "show", DESKTOP + ":contracts/ssh-server.json"))
    delta = read(audit / "tool-contract-delta.json")
    revision = literal(scripts[CLIENT], "CLIENT_API_REVISION")
    protocol = literal(scripts[CONNECTOR], "PROTOCOL_VERSION")
    version = literal(scripts[CONNECTOR], "__version__")
    require(revision == source["apiRevision"] == ssh["apiRevision"] and protocol == ssh["connectorProtocol"]
            and version == connector["version"] == ssh["connectorVersion"] and ssh["revision"] == UPSTREAM
            and ssh["schema"] == "0181" and delta["reference"] == UPSTREAM, "mixed upstream contracts")
    return dict(desktop=DESKTOP, client_revision=revision, openapi=api["reference_sha256"],
                plugin_api=literal(scripts[PLUGIN], "PLUGIN_API_VERSION"),
                connector_version=version, connector_protocol=protocol, tool_contract=delta["contract"],
                tool_names=[r["name"] for r in delta["tools"]], tools_sha256=digest(delta["tools"]),
                provider_recordings="pending", candidate_acceptance="pending")


def collect(reference, repo, desktop, audit):
    changes, scripts = sources(reference, repo, audit)
    chain, delta = migrations(scripts, audit)
    return dict(upstream=UPSTREAM, tree=TREE, base=BASE, status="source_only", chain=chain, migrations=delta,
                effects=effects(scripts),
                features=features(scripts, desktop, audit), coverage=dict(path_changes=changes, verified_blobs=3109,
                                                                       groups=history(reference, audit)))


def check(lock):
    f = lock["features"]
    require((lock["upstream"], lock["tree"], lock["base"]) == (UPSTREAM, TREE, BASE), "incorrect source")
    lineage(lock["chain"])
    require((f["client_revision"], f["plugin_api"], f["connector_version"], f["connector_protocol"],
             f["tool_contract"]) == (19, "9.0", "0.10.11", 5, 41), "obsolete API or protocol")
    require(len(set(f["tool_names"])) == 27 and "execute_code" not in f["tool_names"], "wrong tool surface")
    require(lock["coverage"]["path_changes"] == COUNTS, "incomplete source comparison")
    require(lock["status"] == "source_only" and f["provider_recordings"] == f["candidate_acceptance"] == "pending",
            "static reference cannot attest to a live call")
    require(digest(lock) == REVIEWED, "reference content changed")
    return lock


def read_lock():
    return check(read(LOCK))


def evidence(lock):
    check(lock)
    return {"delta-oracle-index.json": dict(status=lock["status"], upstream=UPSTREAM, tree=TREE,
                                            lock_sha256=REVIEWED, chain=lock["chain"]),
            "migration-semantic-map.json": lock["migrations"], "feature-parity-baseline.json": lock["features"],
            "source-coverage.json": lock["coverage"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("reference", "repo", "desktop", "audit", "out"):
        parser.add_argument("--" + option, type=Path, required=True)
    args = parser.parse_args()
    actual = collect(args.reference, args.repo, args.desktop, args.audit)
    require(actual == read_lock(), "source evidence differs from 0181 lock")
    args.out.mkdir(parents=True, exist_ok=False)
    for name, record in evidence(actual).items():
        (args.out / name).write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("0181 source only: 3109 blobs, 278 commits, 74 PRs, 131 migrations, 25 delta entries")
