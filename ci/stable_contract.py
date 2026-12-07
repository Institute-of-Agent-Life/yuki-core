"""Plugin Base 1.0-1.4 as released, locked, and the incremental Host/SDK handoff a candidate makes over it.

The stable set is what the released manifests say: chained by digest from the 1.0 base to 1.4, each bound
to the digest GitHub reports for its asset. protocol/plugin/method-index.json is the initialize-only
handshake preview (so is the method-index.json inside the 1.4 support kit), and main's SDK versions are
development alphas: neither is ever read as the stable set or the stable package.

  python ci/stable_contract.py fetch      re-read the release records and the pinned extension locks (gh, read only)
  python ci/stable_contract.py lock       rewrite release/compat/stable-1.4-contract-lock.json from them
  python ci/stable_contract.py check      recompute the lock and the generated SDKs offline; nonzero on any difference
  python ci/stable_contract.py handoff --selection FILE --out DIR
                                          generate both SDKs for a candidate over 1.4 and write its handoff record
"""

import argparse
import base64
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from source import source_identity  # noqa: E402
from surface import additive, canonical, encoded, project, sha  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
COMPAT = "release/compat"
INDEX = COMPAT + "/releases.json"
LOCK = COMPAT + "/stable-1.4-contract-lock.json"
HANDOFF_SCHEMA = COMPAT + "/capability-handoff-schema.json"
CORE = "Institute-of-Agent-Life/yuki-core"
EXTENSIONS = "Institute-of-Agent-Life/yuki-extensions"
# The extensions main the v4.1 taskbook pins (上游差異與重構裁決表 §1); its locks are read there, never at a moving head.
EXTENSIONS_PIN = "9388cc1599ff4d96cdb09950fc861b73fe4a8e2c"
TASKBOOK_PINS = "docs/taskbook/v4.1/DELIVERY-MANIFEST.json"
# The operator's rule for fetch: no release asset over 50 MB is downloaded into release/compat. The 128 MB 1.4 main
# package, which holds the Hosts, is fetched only by ci/released_host.py, into a check run's TMPDIR, never kept.
LARGEST_DOWNLOAD = 50 << 20
STABLE = ("1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0")
LATEST = STABLE[-1]
SUPPORT = f"yuki-plugin-base-{LATEST}-support.zip"
# Each release's signing key, by the SHA-256 of its signer.pub. The receipts and the extensions' source locks
# name the same keys; a key found here and nowhere else in the records would still be refused.
SIGNERS = {"1.0.0": "b94f861a2d7a4a53ae689cea4990cbff6387ae9f019bba1780a1f832fadb8541",
           "1.1.0": "650033c53aebcabfd7e5050a6d7557e0df9db092d942869b7953472ed8930647",
           "1.2.0": "7c68fbe206dfc8b1d654a68c056f1bab0194023c0e16c5747ef1c564eb391f8e",
           "1.3.0": "8cb4ca9aaa667ecd97a5a455ec6dcc43ecd969897a289a72da1d3dd4e48945cc",
           "1.4.0": "42939591ee4ed58535a0e25a9128e3c8e34b0b94a2eff70f20163794d94b58ba"}
PRINCIPAL, NAMESPACE = "yuki-plugin-base", "yuki-plugin-base-release"
SIGNATURE = ("SHA256SUMS", "SHA256SUMS.sig", "signer.pub")
# What fetch downloads per release, every one under LARGEST_DOWNLOAD: 1.0 has no manifest, only its base record.
DOWNLOADS = {
    "plugin-base-v1.0.0": ("base-release.json", *SIGNATURE),
    **{f"plugin-base-v{v}": ("manifest.json", "release-receipt.json", *SIGNATURE) for v in STABLE[1:-1]},
    f"plugin-base-v{LATEST}": ("manifest.json", "release-receipt.json", *SIGNATURE, SUPPORT),
}
# Documents that look like a method list but are previews; each is refused as the stable set.
PREVIEWS = ("protocol/plugin/method-index.json",
            "docs/taskbook/v4.1/audit/source/yuki-core-current/protocol-method-index.json")
EXTENSION_PREVIEW = "docs/taskbook/v4.1/audit/source/yuki-extensions-current/contracts.lock"
PLATFORMS = ("linux", "macos", "windows")
# Released-package runs on the released 1.4 Host the extensions recorded at the pin, by plugin release.
RECEIPTS = {"plugin/participation/v0.2.0": "artifacts/EXT-026/01/self-tick-diff.json"}
# The SDK files protocol/plugin/generate.py writes, as each released package holds them.
GENERATED = {
    "sdk/rust/src/generated.rs": ("rust", "src/generated.rs"),
    "sdk/rust/src/host-preview.json": ("rust", "src/host-preview.json"),
    "sdk/python/yuki_plugin_sdk/generated.py": ("python", "yuki_plugin_sdk/generated.py"),
    "sdk/python/yuki_plugin_sdk/host-preview.json": ("python", "yuki_plugin_sdk/host-preview.json"),
    "sdk/python/yuki_plugin_sdk/handshake.schema.json": ("python", "yuki_plugin_sdk/handshake.schema.json"),
}
HANDWRITTEN = {
    "sdk/rust/src/lib.rs": ("rust", "src/lib.rs"),
    "sdk/rust/src/host.rs": ("rust", "src/host.rs"),
    "sdk/rust/src/bin/yuki-plugin-peer.rs": ("rust", "src/bin/yuki-plugin-peer.rs"),
    "sdk/python/yuki_plugin_sdk/__init__.py": ("python", "yuki_plugin_sdk/__init__.py"),
    "sdk/python/yuki_plugin_sdk/connection.py": ("python", "yuki_plugin_sdk/connection.py"),
    "sdk/python/yuki_plugin_sdk/host.py": ("python", "yuki_plugin_sdk/host.py"),
    "sdk/python/yuki_plugin_sdk/peer.py": ("python", "yuki_plugin_sdk/peer.py"),
}


class Refused(ValueError):
    """A record, index or candidate the contract will not take, with the rule it breaks."""

    def __init__(self, rule, detail):
        super().__init__(f"{rule}: {detail}")
        self.rule = rule


def require(condition, rule, detail):
    if not condition:
        raise Refused(rule, detail)


def read(path):
    return json.loads(Path(path).read_bytes())


def tag(version):
    return "plugin-base-v" + version


def blob(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True).stdout


# -- fetch: the only part that reaches the network, through gh, reading only ---------------------------------

def tagged_commit(repository, name):
    ref = json.loads(gh("api", f"repos/{repository}/git/ref/tags/{name}"))["object"]
    while ref["type"] == "tag":  # an annotated tag names its commit one object further
        ref = json.loads(gh("api", f"repos/{repository}/git/tags/{ref['sha']}"))["object"]
    return ref["sha"]


def fetch(root):
    """Write release/compat/ from GitHub: each repository's release list with every asset's digest, the
    small assets DOWNLOADS names, and the pinned extension source locks and released plugin manifests."""
    out = root / COMPAT
    index = {"format": 1,
             "rule": f"read only, through gh; no release asset over {LARGEST_DOWNLOAD} bytes is downloaded",
             "core": {"repository": CORE, "releases": {}},
             "extensions": {"repository": EXTENSIONS, "pin": EXTENSIONS_PIN, "releases": {}, "files": {}}}
    for side, repository in (("core", CORE), ("extensions", EXTENSIONS)):
        for item in json.loads(gh("release", "list", "--repo", repository, "--limit", "100", "--json", "tagName")):
            name = item["tagName"]
            view = json.loads(gh("release", "view", name, "--repo", repository, "--json",
                                 "targetCommitish,publishedAt,isPrerelease,isDraft,assets"))
            commit = tagged_commit(repository, name)
            require(commit == view["targetCommitish"], "tag", f"{repository} {name} points at {commit}, "
                    f"its release at {view['targetCommitish']}")
            index[side]["releases"][name] = {
                "commit": commit, "published_at": view["publishedAt"], "prerelease": view["isPrerelease"],
                "draft": view["isDraft"],
                "assets": {a["name"]: {"size": a["size"], "sha256": a["digest"].removeprefix("sha256:")}
                           for a in view["assets"]}}
    for name, assets in DOWNLOADS.items():
        folder = out / name
        folder.mkdir(parents=True, exist_ok=True)
        for asset in assets:
            entry = index["core"]["releases"][name]["assets"][asset]
            require(entry["size"] <= LARGEST_DOWNLOAD, "download", f"{name}/{asset} is {entry['size']} bytes")
            gh("release", "download", name, "--repo", CORE, "--pattern", asset, "--dir", str(folder), "--clobber")
            require(sha((folder / asset).read_bytes()) == entry["sha256"], "download",
                    f"{name}/{asset} differs from the digest GitHub reports")
    for path in extension_paths(index):
        meta = json.loads(gh("api", f"repos/{EXTENSIONS}/contents/{path}?ref={EXTENSIONS_PIN}"))
        data = base64.b64decode(meta["content"])
        require(blob(data) == meta["sha"], "download", f"extensions {path} differs from its git blob")
        target = out / "extensions" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        index["extensions"]["files"][path] = {"blob": meta["sha"], "sha256": sha(data)}
    (out / "releases.json").write_bytes(encoded(index))
    return index


def extension_paths(index):
    """Every extensions file the records rest on, at the pin: each stable's source lock, each released plugin's
    plugin.toml and each receipt of a released-package run."""
    plugins = [name.split("/") for name in index["extensions"]["releases"] if name.startswith("plugin/")]
    paths = [f"compat/stable-{v.rsplit('.', 1)[0]}/source.lock.json" for v in STABLE]
    paths += [f"releases/{plugin}/{version.removeprefix('v')}/plugin.toml" for _, plugin, version in plugins]
    return sorted(paths + list(RECEIPTS.values()))


# -- the released records, offline ----------------------------------------------------------------------------

def sums(data):
    found = {}
    for line in data.decode("utf-8").splitlines():
        digest, _, name = line.partition("  ")
        found[name] = digest
    return found


def verify_signature(folder, version):
    """The lines of folder's SHA256SUMS, once its signer.pub is the key pinned for version and SHA256SUMS.sig is
    that key's good signature of it."""
    key = (folder / "signer.pub").read_bytes()
    require(sha(key) == SIGNERS[version], "signer", f"{folder.name}/signer.pub is not the key pinned for {version}")
    kind, body = key.decode("ascii").split()[:2]
    data = (folder / "SHA256SUMS").read_bytes()
    environment = dict(os.environ)
    # An sshd session can hand its descriptor table to children on Windows; ssh-keygen must read this stdin.
    environment.pop("C28FC6F98A2C44ABBBD89D6A3037D0D9_POSIX_FD_STATE", None)
    with tempfile.TemporaryDirectory() as temporary:
        allowed = Path(temporary) / "allowed_signers"
        allowed.write_text(f"{PRINCIPAL} {kind} {body}\n", encoding="ascii")
        verified = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", PRINCIPAL, "-n", NAMESPACE,
                                   "-s", str(folder / "SHA256SUMS.sig")], input=data, capture_output=True, env=environment,
                                  timeout=30)
    require(verified.returncode == 0, "signature", f"{folder.name}/SHA256SUMS has no good signature by its pinned key")
    return sums(data)


def receipt_digests(version, receipt):
    """The asset digests a release's own record names, by asset name, its host packages among them, and the
    signing key it names. 1.0's base record names its three platform archives; later receipts their one package."""
    if version == "1.0.0":
        named = {entry["archive"]: entry["sha256"] for entry in receipt["platforms"].values()}
        named.update({"base-1.0.0-consumer-replay.zip": receipt["consumer_replay_archive_sha256"],
                      "yuki-plugin-base-1.0.0-support.zip": receipt["support_archive_sha256"]})
        return named, sorted(entry["archive"] for entry in receipt["platforms"].values()), receipt["signer_pub_sha256"]
    named = {name: asset_digest(entry) for name, entry in receipt["assets"].items()}
    return named, [f"yuki-plugin-base-{version}.zip"], receipt["signer"]["pubkey_sha256"]


def records(root):
    """The fetched release index, after every local copy is found to be the bytes GitHub published and each
    release's own signed word: each file its asset's digest, each extension file its blob at the pinned commit,
    each release's SHA256SUMS signed by the key pinned for it and listing every asset GitHub serves, and each
    release's receipt naming the digests it signed."""
    index = read(root / INDEX)
    require(index.get("format") == 1, "index", "release/compat/releases.json is not format 1")
    taskbook = read(root / TASKBOOK_PINS)["pinned_sources"]["extensions"]["commit"]
    require(index["extensions"]["pin"] == EXTENSIONS_PIN == taskbook, "pin",
            f"the extension files are read at {index['extensions']['pin']}, not the commit the taskbook pins")
    for version in STABLE:
        name = tag(version)
        release = index["core"]["releases"].get(name)
        require(release and not release["draft"] and not release["prerelease"], "release",
                f"{name} is not a published stable release")
        for asset in DOWNLOADS[name]:
            path = root / COMPAT / name / asset
            require(path.is_file(), "release-bytes", f"{name}/{asset} is missing")
            require(sha(path.read_bytes()) == release["assets"][asset]["sha256"], "release-bytes",
                    f"{name}/{asset} differs from the asset GitHub published")
        signed = verify_signature(root / COMPAT / name, version)
        served = {asset: entry["sha256"] for asset, entry in release["assets"].items()
                  if asset not in ("SHA256SUMS", "SHA256SUMS.sig")}
        require(signed == served, "signature", f"{name}/SHA256SUMS does not sign exactly the assets GitHub serves")
        record = read(root / COMPAT / name / ("base-release.json" if version == "1.0.0" else "release-receipt.json"))
        named, packages, signer = receipt_digests(version, record)
        require(set(packages) <= named.keys() and all(signed.get(asset) == digest for asset, digest in named.items())
                and signer == SIGNERS[version], "receipt",
                f"{name}'s receipt names a package or key its signed SHA256SUMS does not")
    # The whole set, not just what the index lists: a file read without an indexed digest is read unchecked.
    require(sorted(index["extensions"]["files"]) == extension_paths(index), "extensions-index",
            "the release index does not hold the digest of every extensions file the records rest on")
    for path, entry in index["extensions"]["files"].items():
        data = (root / COMPAT / "extensions" / path).read_bytes()
        require(sha(data) == entry["sha256"] and blob(data) == entry["blob"], "release-bytes",
                f"extensions {path} differs from its blob at the pin")
    return index


def stable_set(document, name):
    """The methods a released manifest makes stable. A method index, a preview, an SDK's projection or any
    other document is refused: none of them is a release."""
    surface = document.get("surface") if isinstance(document, dict) else None
    require(isinstance(surface, dict) and isinstance(surface.get("methods"), dict)
            and surface.get("status") == "witnessed-base"
            and re.fullmatch(r"1\.(0|[1-9][0-9]*)\.0", str(document.get("version"))), "preview-index",
            f"{name} is no released manifest: a method index such as protocol/plugin/method-index.json is the "
            "initialize-only handshake preview, never the stable set")
    return surface["methods"]


def stable_version(version, name):
    """A stable package version: 1.n.0, never a development prerelease such as main's 1.0.0-alpha.37."""
    require(isinstance(version, str) and re.fullmatch(r"1\.(0|[1-9][0-9]*)\.0", version), "development-sdk",
            f"{name} is {version}, a development version; the stable package is the one a release names")
    return version


def support(root):
    """The members of the released 1.4 support kit, the zip release/compat holds (its digest checked by records())."""
    with zipfile.ZipFile(root / COMPAT / tag(LATEST) / SUPPORT) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def base_1_0(root, index, first, first_receipt):
    """The 1.0 base as the release registry recorded it: the committed 1.0 profile with the consumers,
    publication and source the 1.1 records name for it. Its digest is the parent 1.1 extends."""
    base_release = read(root / COMPAT / tag("1.0.0") / "base-release.json")
    release = index["core"]["releases"][tag("1.0.0")]
    parent = first_receipt["parent"]
    require(parent["release"] == tag("1.0.0")
            and parent["release_receipt_sha256"] == release["assets"]["base-release.json"]["sha256"]
            and base_release["source_commit"] == release["commit"], "chain",
            "the 1.1 receipt does not name the published 1.0 base record")
    base = read(root / "protocol/plugin/stable/1.0/profile.json")
    require(sorted(base_release["methods"]) == sorted(["initialize", *base["surface"]["methods"]]), "chain",
            "the committed 1.0 profile is not the method set 1.0 released")
    base.update(consumers=sorted(set(first["consumers"]) - set(first["new_consumers"])), published=True,
                original_release_sha256=parent["release_receipt_sha256"],
                original_publication_sha256=parent["publication_receipt_sha256"],
                original_source=base_release["source_commit"])
    return base, base_release


def asset_digest(entry):
    return entry["sha256"] if isinstance(entry, dict) else entry


def chain(root, index):
    """The stable chain from the 1.0 base to 1.4, as [{version, manifest, receipt, digest}]: each release's
    manifest extends the one before it by digest, names its tag's commit, and only adds to its surface."""
    first = read(root / COMPAT / tag("1.1.0") / "manifest.json")
    first_receipt = read(root / COMPAT / tag("1.1.0") / "release-receipt.json")
    base, base_release = base_1_0(root, index, first, first_receipt)
    links = [{"version": "1.0.0", "manifest": base, "receipt": base_release, "digest": sha(encoded(base))}]
    for version in STABLE[1:]:
        folder = root / COMPAT / tag(version)
        raw = (folder / "manifest.json").read_bytes()
        manifest = json.loads(raw)
        methods = stable_set(manifest, f"{tag(version)}/manifest.json")
        receipt = read(folder / "release-receipt.json")
        release = index["core"]["releases"][tag(version)]
        previous = links[-1]
        require(manifest["version"] == version and manifest["parent_stable_digest"] == previous["digest"], "chain",
                f"{version} does not extend {previous['version']} by digest")
        require(manifest["candidate_source"] == receipt["source_commit"] == release["commit"], "chain",
                f"{version}'s manifest, receipt and tag name different commits")
        require(receipt["release"] == tag(version)
                and asset_digest(receipt["assets"]["manifest.json"]) == sha(raw)
                and receipt["surface_sha256"] == manifest["surface_sha256"] == sha(encoded(manifest["surface"]))
                and receipt["handshake_sha256"] == manifest["handshake_sha256"] == previous["manifest"]["handshake_sha256"]
                and sorted(receipt["methods"]) == sorted(["initialize", *methods]), "chain",
                f"{version}'s receipt and manifest disagree, or a minor changed the initialize contract")
        for kind in ("rust", "python"):
            stable_version(receipt["sdk_versions"][kind], f"{version}'s {kind} SDK")
        try:
            project(previous["manifest"]["surface"], manifest["surface"], {})
        except ValueError as error:
            raise Refused("chain", f"{version} is not additive over {previous['version']}: {error}") from error
        links.append({"version": version, "manifest": manifest, "receipt": receipt, "digest": sha(raw)})
    return links


def schema_sha256(spec, side):
    return sha(encoded(spec[side])) if side in spec else None


def method_row(name, spec):
    return {"name": name, "direction": spec["direction"], "grant": spec["grant"], "revision": spec["revision"],
            "params_sha256": schema_sha256(spec, "params"), "result_sha256": schema_sha256(spec, "result")}


def added_fields(old, new, path):
    """The property paths new adds to old, through existing properties and array items."""
    found = []
    for name, spec in (new.get("properties") or {}).items():
        step = [*path, "properties", name]
        if name not in (old.get("properties") or {}):
            found.append(step)
        else:
            found += added_fields(old["properties"][name], spec, step)
    if isinstance(new.get("items"), dict) and isinstance(old.get("items"), dict):
        found += added_fields(old["items"], new["items"], [*path, "items"])
    return found


def increment(old, new):
    """What new adds to old: its methods with direction, grant, revision and schema digests, the optional
    fields of methods both have, and the grants no old method used."""
    before, after = old["methods"], new["methods"]
    return {
        "methods": [method_row(name, spec) for name, spec in sorted(after.items()) if name not in before],
        "fields": [{"method": name, "path": path} for name in sorted(before) if name in after
                   for side in ("params", "result") if side in after[name]
                   for path in added_fields(before[name].get(side, {}), after[name][side], [side])],
        "grants": sorted({m["grant"] for m in after.values()} - {m["grant"] for m in before.values()}),
    }


def declared(selection):
    return {"methods": sorted(n for n, c in selection.items() if c == {"new_method": True}),
            "fields": sorted([n, p] for n, c in selection.items() for p in c.get("fields", []))}


def platform_of(asset):
    for platform, marks in (("macos", ("darwin", "macos")), ("linux", ("linux",)), ("windows", ("windows",))):
        if asset.endswith(".zip") and any(mark in asset for mark in marks):
            return platform
    return None


def released_plugins(root, index, links, kit, grants, packages):
    """Each released extension plugin: the grants its manifest declares, the 1.4 methods they open, and for
    each platform the record that ran its released bytes on the released 1.4 Host, that platform's Host by
    digest: the 1.4 qualification, the 1.4 kit's replay, or a receipt at the extensions pin. A cell no
    record ran stays pending, and CORE-074's check fails until a run on that platform supplies it."""
    latest = links[-1]["manifest"]
    prior = json.loads(kit["prior-participation.json"])
    stables = sorted((index["core"]["releases"][tag(v)]["published_at"], v) for v in STABLE)
    plugins = []
    for name, release in sorted(index["extensions"]["releases"].items()):
        if not name.startswith("plugin/") or release["draft"] or release["prerelease"]:
            continue
        _, plugin, version = name.split("/")
        version = version.removeprefix("v")
        declared_grants = tomllib.loads((root / COMPAT / "extensions/releases" / plugin / version
                                         / "plugin.toml").read_text(encoding="utf-8")).get("grants", [])
        receipt = released_receipt(root, index, name, release, packages, latest)
        on_latest = {}
        for asset, entry in sorted(release["assets"].items()):
            platform = platform_of(asset)
            if not platform:
                continue
            host = packages["host-" + platform]["sha256"]
            cell = {"package_sha256": entry["sha256"], "host_sha256": host}
            matrix = latest["compatibility_matrix"].get(platform, {}).get(plugin, {})
            replay = kit_replay(kit, prior, platform) if plugin == "participation" else {}
            ran = receipt.get(platform, {})
            if (matrix.get("consumer_sha256"), matrix.get("host_sha256"), matrix.get("status")) == (
                    entry["sha256"], host, "verified"):
                on_latest[platform] = {"status": "qualified", **cell,
                                       "evidence": f"{tag(LATEST)} manifest.json compatibility_matrix: "
                                                   + ", ".join(matrix["cases"]) + " on the released Host"}
            elif (replay.get("plugin_archive_sha256"), replay.get("host_sha256")) == (entry["sha256"], host):
                on_latest[platform] = {"status": "replayed", **cell,
                                       "evidence": f"{SUPPORT} {replay['path']}; its recorded wire replays "
                                                   "through the released 1.4 SDKs in CORE-074's check"}
            elif (ran.get("package_sha256"), ran.get("host_binary_sha256")) == (entry["sha256"], host):
                on_latest[platform] = {"status": "receipt", **cell,
                                       "evidence": f"{EXTENSIONS} {EXTENSIONS_PIN[:12]} {RECEIPTS[name]}: PASS"}
            else:
                on_latest[platform] = {
                    "status": "pending", **cell,
                    "reason": f"no record ran these bytes on the released {LATEST} Host for {platform}; the "
                              f"{LATEST} qualification ran another build of {plugin} ("
                              + str(matrix.get("consumer_source")) + "); a run on that platform supplies it"}
        plugins.append({
            "id": plugin, "version": version, "tag": name, "commit": release["commit"],
            "published_at": release["published_at"],
            "stable_at_publication": max(v for at, v in stables if at <= release["published_at"]),
            "grants": sorted(declared_grants), "outside_stable": sorted(set(declared_grants) - grants),
            "methods": sorted(m for m, spec in latest["surface"]["methods"].items() if spec["grant"] in declared_grants),
            "on_latest": on_latest})
    return plugins


def kit_replay(kit, prior, platform):
    """The 1.4 kit's record of replaying the released participation 0.1.0 on platform's released Host, with
    its path, once its digest and the wires it names are the ones the kit's own index holds."""
    entry = prior.get(platform, {}).get("original_replay")
    if not entry or sha(kit[entry["path"]]) != entry["sha256"]:
        return {}
    replay = json.loads(kit[entry["path"]])
    wires = {name: prior[platform][name]["sha256"] for name in ("rule-wire.jsonl", "review-wire.jsonl")}
    return {**replay, "path": entry["path"]} if replay.get("wire_sha256") == wires else {}


def released_receipt(root, index, name, release, packages, latest):
    """The platforms a receipt at the extensions pin records name's released bytes passing on the released
    1.4 Host, each {package_sha256, host_binary_sha256}; {} when the receipt names another plugin release,
    another Host, main package or SDK, or did not pass."""
    if name not in RECEIPTS:
        return {}
    value = read(root / COMPAT / "extensions" / RECEIPTS[name])
    plugin, host, core = value.get("plugin", {}), value.get("host", {}), index["core"]["releases"][tag(LATEST)]
    bound = (value.get("status") == "PASS" and value.get("published") is True
             and (plugin.get("tag"), plugin.get("source_commit"), plugin.get("release_receipt_sha256"))
             == (name, release["commit"], release["assets"].get("release-receipt.json", {}).get("sha256"))
             and (host.get("tag"), host.get("source_commit"), host.get("archive_sha256"), host.get("surface_sha256"))
             == (tag(LATEST), core["commit"], packages[f"yuki-plugin-base-{LATEST}.zip"]["sha256"],
                 latest["surface_sha256"])
             and value.get("sdk", {}).get("sha256") in {packages["rust-sdk"]["sha256"], packages["python-sdk"]["sha256"]})
    return value.get("platforms", {}) if bound else {}


def source_locks(root, index, links):
    """The extension repository's lock of each stable at the pin, checked against the core records: the tag,
    commit and SDKs, and every asset, package and signing key it names by digest."""
    found = {}
    for link in links:
        version = link["version"]
        path = f"compat/stable-{version.rsplit('.', 1)[0]}/source.lock.json"
        lock = read(root / COMPAT / "extensions" / path)
        release = index["core"]["releases"][tag(version)]
        manifest = link["manifest"]
        sdk = link["receipt"]["sdk_versions"]
        if version == "1.0.0":
            named = {name: entry["digest"].removeprefix("sha256:") for name, entry in lock["assets"].items()}
            named.update({f"yuki-plugin-base-1.0.0-{key}.zip": entry["sha256"] for key, entry in lock["platforms"].items()})
            packages = [f"yuki-plugin-base-1.0.0-{key}.zip" for key in lock["platforms"]]
            roles = {}
        else:
            named = dict(lock["asset_sha256"])
            packages = [f"yuki-plugin-base-{version}.zip"]
            roles = {role: entry["sha256"] for role, entry in lock["assets"].items()}
        if "release_receipt_sha256" in lock:
            named["release-receipt.json"] = lock["release_receipt_sha256"]
        signers = {lock.get("signer_sha256"), (lock.get("signer") or {}).get("pubkey_sha256"), named.get("signer.pub")} - {None}
        agree = (lock["tag"] == tag(version) and lock["source_commit"] == release["commit"] and lock["sdk"] == sdk
                 and lock.get("surface_sha256", manifest.get("surface_sha256")) == manifest.get("surface_sha256")
                 and (version == "1.0.0" or lock["rust_crate_sha256"] == manifest["assets"]["rust-sdk"]["sha256"])
                 and set(packages) <= named.keys()
                 and all(release["assets"].get(name, {}).get("sha256") == digest for name, digest in named.items())
                 and signers == {SIGNERS[version]}
                 and all(manifest["assets"][role]["sha256"] == digest for role, digest in roles.items()))
        require(agree, "source-lock", f"extensions {path} disagrees with the {version} release records")
        found[f"stable-{version}"] = {"path": path, "sha256": index["extensions"]["files"][path]["sha256"],
                                      "tag": lock["tag"], "source_commit": lock["source_commit"], "sdk": lock["sdk"]}
    return found


def released(root):
    """(index, chain, support kit) once every record is verified."""
    index = records(root)
    links = chain(root, index)
    return index, links, support(root)


def build_lock(root):
    """The stable 1.4 contract lock: the released 1.4 surface method by method, the chain and the increment
    of every minor, the packages and the consumers, all derived from the verified release records."""
    index, links, kit = released(root)
    latest, receipt = links[-1]["manifest"], links[-1]["receipt"]
    release = index["core"]["releases"][tag(LATEST)]
    handshake = json.loads(kit["sdk/handshake.schema.json"])
    meta = handshake["x-yuki"]
    require(sha(encoded(bare(handshake))) == latest["handshake_sha256"], "support",
            "the 1.4 kit's initialize schema is not the released one")
    require(sha(kit["sdk/host-schema.json"]) == latest["surface_sha256"], "support",
            "the 1.4 kit's host schema is not the released surface")
    kit_manifest = json.loads(kit["sdk/support-manifest.json"])
    packages = {}
    for role, name in (("rust-sdk", kit_manifest["rust_sdk"]), ("python-sdk", kit_manifest["python_sdk"])):
        require(sha(kit["sdk/" + name]) == latest["assets"][role]["sha256"] == kit_manifest["files"][name], "support",
                f"the 1.4 kit's {name} is not the released {role}")
        packages[role] = {"name": name, "sha256": latest["assets"][role]["sha256"]}
    for kind in ("rust", "python"):
        packages[kind + "-sdk"]["version"] = stable_version(receipt["sdk_versions"][kind], f"1.4's {kind} SDK")
    require(sorted(kit_manifest["methods"]) == sorted(receipt["methods"]), "support",
            "the 1.4 kit names another method set")
    for platform in PLATFORMS:
        packages["host-" + platform] = {"sha256": latest["assets"]["host-" + platform]["sha256"]}
    for name in (f"yuki-plugin-base-{LATEST}.zip", SUPPORT):
        packages[name] = {"size": release["assets"][name]["size"], "sha256": release["assets"][name]["sha256"]}
    since, fields_since = {}, {}
    steps = []
    for previous, link in zip(links, links[1:]):
        step = increment(previous["manifest"]["surface"], link["manifest"]["surface"])
        selection = declared(link["manifest"]["selection"])
        require([m["name"] for m in step["methods"]] == selection["methods"]
                and sorted([f["method"], f["path"]] for f in step["fields"]) == selection["fields"], "chain",
                f"{link['version']}'s surface does not add exactly the selection it declares")
        for row in step["methods"]:
            since[row["name"]] = link["version"]
        for field in step["fields"]:
            fields_since.setdefault(field["method"], {})[".".join(field["path"])] = link["version"]
        # No minor adds a feature: chain() holds each to its parent's initialize contract by digest.
        steps.append({"from": previous["version"], "to": link["version"], **step, "features": [],
                      "consumers": link["manifest"]["new_consumers"],
                      "sdk": link["receipt"]["sdk_versions"]})
    methods = {}
    for name, spec in sorted(latest["surface"]["methods"].items()):
        row = method_row(name, spec)
        row.pop("name")
        methods[name] = {**row, "since": since.get(name, "1.0.0"), "fields_since": fields_since.get(name, {})}
    grants = {spec["grant"] for spec in latest["surface"]["methods"].values()}
    previews = [{"source": path, "role": "initialize-only handshake preview; never the stable set"}
                for path in PREVIEWS]
    preview_release = next(n for n in index["core"]["releases"] if n.startswith("handshake-preview-"))
    previews += [
        {"source": f"{SUPPORT}: sdk/method-index.json", "sha256": sha(kit["sdk/method-index.json"]),
         "status": json.loads(kit["sdk/method-index.json"])["status"],
         "methods": sorted(json.loads(kit["sdk/method-index.json"])["methods"]),
         "role": "the 1.4 kit's own index lists initialize alone; the stable set is the manifest's surface"},
        {"source": EXTENSION_PREVIEW, "sha256": sha((root / EXTENSION_PREVIEW).read_bytes()),
         "capabilities": read(root / EXTENSION_PREVIEW)["capabilities"],
         "role": "the extensions' lock of the handshake preview prerelease; never the stable set"},
        {"source": f"{CORE} release {preview_release}", "commit": index["core"]["releases"][preview_release]["commit"],
         "prerelease": index["core"]["releases"][preview_release]["prerelease"],
         "role": "the handshake preview prerelease; initialize only"}]
    return {
        "format": 1,
        "kind": "plugin-base-stable-contract-lock",
        "about": "The released Plugin Base 1.4 as its manifests give it, chained by digest from the 1.0 base and "
                 "bound to the digests GitHub reports. Derived by ci/stable_contract.py lock; check recomputes it.",
        "stable": {
            "version": LATEST, "tag": tag(LATEST), "source_commit": release["commit"],
            "published_at": release["published_at"], "manifest_sha256": links[-1]["digest"],
            "surface_sha256": latest["surface_sha256"], "handshake_sha256": latest["handshake_sha256"],
            "min_reader": latest["min_reader"], "database_reader": receipt["database_reader"],
            "schema_revision": latest["surface"]["schema_revision"],
            "handshake_schema_revision": latest["surface"]["handshake_schema_revision"],
            "wire": latest["surface"]["wire"], "features": meta["features"],
            "extension_points": meta["extension_points"], "versions": meta["versions"],
            "packages": packages, "grants": sorted(grants), "methods": methods},
        "chain": [{"version": link["version"], "tag": tag(link["version"]),
                   "commit": index["core"]["releases"][tag(link["version"])]["commit"],
                   "published_at": index["core"]["releases"][tag(link["version"])]["published_at"],
                   "stable_digest": link["digest"],
                   "parent_stable_digest": link["manifest"].get("parent_stable_digest"),
                   "sdk": link["receipt"]["sdk_versions"], "database_reader": link["receipt"]["database_reader"],
                   "methods": len(link["manifest"]["surface"]["methods"]),
                   "signer_sha256": SIGNERS[link["version"]],
                   "sha256sums": index["core"]["releases"][tag(link["version"])]["assets"]["SHA256SUMS"]["sha256"],
                   "signed": sums((root / COMPAT / tag(link["version"]) / "SHA256SUMS").read_bytes())}
                  for link in links],
        "increments": steps,
        "previews": previews,
        "consumers": {"source_locks": source_locks(root, index, links),
                      "released_plugins": released_plugins(root, index, links, kit, grants, packages)},
    }


# -- the checkout against the lock ----------------------------------------------------------------------------

def generator(root):
    spec = importlib.util.spec_from_file_location("yuki_wire_generator", root / "protocol/plugin/generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generated_diff(root):
    """Each file protocol/plugin/generate.py makes from the checkout's IDL, against the checkout's copy."""
    rows = []
    for path, data in sorted(generator(root).generate(root).items()):
        relative = path.relative_to(root).as_posix()
        committed = path.read_bytes() if path.is_file() else None
        rows.append({"path": relative, "sdk": relative.split("/")[1] if relative.startswith("sdk/") else None,
                     "generated_sha256": sha(data), "committed_sha256": committed and sha(committed),
                     "equal": committed == data})
    return rows


def bare(handshake):
    """An initialize schema as a release's handshake_sha256 covers it: without its status and SDK versions."""
    value = copy.deepcopy(handshake)
    for name in ("status", "sdk_versions"):
        value["x-yuki"].pop(name, None)
    return value


def released_contract(root):
    """The released 1.4 contract a candidate is classified against: its surface and its initialize schema."""
    _, links, kit = released(root)
    return {"surface": links[-1]["manifest"]["surface"], "handshake": bare(json.loads(kit["sdk/handshake.schema.json"]))}


def checkout_contract(root):
    """The checkout's contract: the canonical IDL and its initialize schema."""
    return {"surface": canonical(root)[0], "handshake": bare(read(root / "protocol/plugin/handshake.schema.json"))}


# What every SDK negotiates by before any method: a minor keeps each as released.
FIXED = ("wire", "schema_revision", "handshake_schema_revision")


def classify(released, candidate, retired=()):
    """A candidate contract against the released one, each {"surface", "handshake"}. Breaking: another wire or
    schema revision, a released initialize feature removed, the initialize schema changed beyond the features it
    offers, and a stable method removed, changed in kind or retired to a permanent refusal. Additive: features
    offered beyond the released ones, and stable methods extended only by optional fields. Methods no release
    made stable may be dropped freely."""
    old, new = released["surface"], candidate["surface"]
    breaking = [{"part": "surface", "name": key, "change": f"{old.get(key)!r} became {new.get(key)!r}"}
                for key in FIXED if old.get(key) != new.get(key)]
    offered = {side: set(contract["handshake"]["x-yuki"]["features"])
               for side, contract in (("released", released), ("candidate", candidate))}
    breaking += [{"part": "feature", "name": name, "change": "removed"}
                 for name in sorted(offered["released"] - offered["candidate"])]
    if without_features(released["handshake"]) != without_features(candidate["handshake"]):
        breaking.append({"part": "handshake", "name": "initialize", "change": "changed beyond the features it offers"})
    kept, extended = [], []
    for name, spec in sorted(old["methods"].items()):
        current = new["methods"].get(name)
        if current is None:
            breaking.append({"part": "method", "name": name, "change": "removed"})
        elif name in retired:
            breaking.append({"part": "method", "name": name, "change": "permanently refused"})
        else:
            try:
                additive(spec, current)
            except ValueError as error:
                breaking.append({"part": "method", "name": name, "change": str(error)})
                continue
            (kept if current == spec else extended).append(name)
    candidate_only = sorted(set(new["methods"]) - set(old["methods"]))
    return {"kept": kept, "extended": extended, "breaking": breaking, "candidate_only": candidate_only,
            "retired_candidate_only": sorted(set(retired) & set(candidate_only)),
            "features": sorted(offered["candidate"] - offered["released"]),
            "verdict": "breaking-major" if breaking else "additive-minor"}


def without_features(handshake):
    value = copy.deepcopy(handshake)
    value["x-yuki"].pop("features", None)
    return value


def development(root):
    """The checkout's SDK versions: main's development line, which no lock may take as the stable package."""
    return {"rust": tomllib.loads((root / "sdk/rust/Cargo.toml").read_text(encoding="utf-8"))["package"]["version"],
            "python": tomllib.loads((root / "sdk/python/pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]}


def check(root):
    """Every way the checkout disagrees with the released records, as (rule, detail): the committed lock is
    not what they give, a generated SDK file is stale, a released plugin needs a grant 1.4 lacks, or the IDL
    breaks a stable method."""
    try:
        index, links, _ = released(root)
        lock = build_lock(root)
    except Refused as error:
        return [(error.rule, str(error))]
    problems = []
    path = root / LOCK
    if not path.is_file() or path.read_bytes() != encoded(lock):
        problems.append(("lock", f"{LOCK} is not what the released records give; run ci/stable_contract.py lock"))
    for plugin in lock["consumers"]["released_plugins"]:
        if plugin["outside_stable"]:
            problems.append(("released-plugin", f"{plugin['tag']} declares grants 1.4 lacks: {plugin['outside_stable']}"))
    for row in generated_diff(root):
        if not row["equal"]:
            problems.append(("sdk-stale", f"{row['path']} is not what protocol/plugin/generate.py makes of the IDL"))
    for item in classify(released_contract(root), checkout_contract(root))["breaking"]:
        problems.append(("breaking", f"{item['part']} {item['name']} is stable in {LATEST} and the checkout breaks it "
                                     f"({item['change']}); that needs an explicit major or deployment profile, never a minor"))
    return problems


# -- JSON Schema, the subset the released surface and the handoff schema use ---------------------------------

def schema_errors(value, schema, document=None, path="$"):
    """Each way value breaks schema, as "<path>: <why>"; [] when it conforms. $ref resolves in document."""
    document = schema if document is None else document
    if schema is True:
        return []
    if schema is False:
        return [path + ": no value is allowed"]
    found = []
    if "$ref" in schema:
        node = document
        for part in schema["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        found += schema_errors(value, node, document, path)
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(is_type(value, kind) for kind in kinds):
            return found + [f"{path}: is not {'/'.join(kinds)}"]
    if "const" in schema and value != schema["const"]:
        found.append(f"{path}: is not {json.dumps(schema['const'])}")
    if "enum" in schema and value not in schema["enum"]:
        found.append(f"{path}: is none of {json.dumps(schema['enum'])}")
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            found.append(f"{path}: has a length out of bounds")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            found.append(f"{path}: does not match {schema['pattern']}")
    if type(value) in (int, float):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            found.append(f"{path}: is out of bounds")
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            found.append(f"{path}: has an item count out of bounds")
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            found.append(f"{path}: repeats an item")
        if "items" in schema:
            for number, item in enumerate(value):
                found += schema_errors(item, schema["items"], document, f"{path}[{number}]")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        found += [f"{path}: lacks {name}" for name in schema.get("required", []) if name not in value]
        if len(value) < schema.get("minProperties", 0):
            found.append(f"{path}: has too few properties")
        for name, item in value.items():
            if name in properties:
                found += schema_errors(item, properties[name], document, f"{path}.{name}")
            elif schema.get("additionalProperties") is False:
                found.append(f"{path}.{name}: is a field the contract does not declare")
            elif isinstance(schema.get("additionalProperties"), dict):
                found += schema_errors(item, schema["additionalProperties"], document, f"{path}.{name}")
    if "anyOf" in schema and all(schema_errors(value, s, document, path) for s in schema["anyOf"]):
        found.append(f"{path}: matches no anyOf branch")
    if "oneOf" in schema and sum(not schema_errors(value, s, document, path) for s in schema["oneOf"]) != 1:
        found.append(f"{path}: does not match exactly one oneOf branch")
    for branch in schema.get("allOf", []):
        found += schema_errors(value, branch, document, path)
    if "not" in schema and not schema_errors(value, schema["not"], document, path):
        found.append(f"{path}: matches a schema it must not")
    if "if" in schema:
        chosen = "then" if not schema_errors(value, schema["if"], document, path) else "else"
        found += schema_errors(value, schema.get(chosen, True), document, path)
    return found


def is_type(value, kind):
    if kind == "integer":
        return type(value) is int
    if kind == "number":
        return type(value) in (int, float)
    return type(value) is {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}[kind]


# -- the released plugin's wire, against the lock and through the SDKs ----------------------------------------

def wires(kit):
    """Each released participation 0.1.0 wire the 1.4 kit recorded on the released Host, by "<platform>/<name>",
    after its digest is found in the kit's own record of it."""
    prior = json.loads(kit["prior-participation.json"])
    found = {}
    for platform in PLATFORMS:
        for name in ("rule-wire.jsonl", "review-wire.jsonl"):
            entry = prior[platform][name]
            data = kit[entry["path"]]
            require(sha(data) == entry["sha256"], "support", f"{entry['path']} differs from its record")
            found[f"{platform}/{name}"] = [json.loads(line) for line in data.splitlines()]
    return found


# Which side of a plugin connection sends each kind of call.
SENDER = {"plugin_to_host": "from_plugin", "host_to_plugin": "from_host", "host_notification": "from_host"}


def frame_problems(rows, methods, handshake):
    """Each frame of a recorded wire the contract refuses, as (frame number, why): a frame outside the JSON-RPC 2.0
    envelope, a call going the other way than its method's direction, a request, notification or reply checked
    against its method's params or result in methods, initialize against handshake. A request awaits its reply
    even when the call itself is refused, so that reply is judged as the reply it is."""
    problems, pending = [], {}
    for number, row in enumerate(rows):
        frame, side = row["frame"], row["direction"]
        envelope = envelope_problem(frame)
        if envelope:
            problems.append((number, envelope))
            continue
        if "method" in frame:
            name = frame["method"]
            if name == "initialize":
                pending.clear()
            if "id" in frame:
                pending[(side, json.dumps(frame["id"]))] = name
            sender = "from_plugin" if name == "initialize" else SENDER.get(methods.get(name, {}).get("direction"))
            if name in methods or name == "initialize":
                if side != sender:
                    problems.append((number, f"{name} goes {side}, against its direction"))
                    continue
            if name == "initialize":
                errors = schema_errors(frame.get("params"), {"$ref": "#/$defs/Initialize"}, handshake)
            elif name not in methods:
                problems.append((number, f"{name} is not in the contract"))
                continue
            else:
                errors = schema_errors(frame.get("params"), methods[name]["params"])
        else:
            other = "from_plugin" if side == "from_host" else "from_host"
            name = pending.pop((other, json.dumps(frame.get("id"))), None)
            if name is None:
                problems.append((number, "a reply to no request"))
                continue
            if "error" in frame or (name != "initialize" and name not in methods):
                continue  # an error reply, or the reply to a call already refused as outside the contract
            if name == "initialize":
                errors = schema_errors(frame.get("result"), {"$ref": "#/$defs/Initialized"}, handshake)
            else:
                errors = schema_errors(frame.get("result"), methods[name].get("result", True))
        problems += [(number, f"{name}: {error}") for error in errors]
    return problems


def envelope_problem(frame):
    """Why frame is no JSON-RPC 2.0 call or reply, or None: a call names its method, a reply its id and exactly
    one of result and error."""
    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
        return "not a JSON-RPC 2.0 frame"
    if "method" in frame:
        return None if isinstance(frame["method"], str) else "a call whose method is not a string"
    if "id" not in frame or ("result" in frame) == ("error" in frame):
        return "a reply without its id, or without exactly one of result and error"
    return None


def host_refusals(rows):
    """Each error reply of the Host in a recorded wire, with the plugin call it answers: the Host's refusals,
    apart from anything an SDK refused."""
    found, calls = [], {}
    for number, row in enumerate(rows):
        frame = row["frame"]
        if row["direction"] == "from_plugin" and "method" in frame and "id" in frame:
            calls[json.dumps(frame["id"])] = (number, frame["method"])
        elif row["direction"] == "from_host" and "error" in frame:
            call, method = calls.pop(json.dumps(frame.get("id")), (None, None))
            found.append({"frame": number, "call": call, "method": method, "error": frame["error"]})
    return found


def replay_steps(rows):
    """A recorded wire as SDK steps for the plugin's side: negotiate on each initialize reply, request for
    each of the plugin's calls (expecting the recorded frame), receive for each frame from the Host."""
    steps, awaiting = [], None
    for row in rows:
        frame, side = row["frame"], row["direction"]
        if side == "from_plugin" and frame.get("method") == "initialize":
            awaiting = json.dumps(frame["id"])
        elif side == "from_host" and awaiting == json.dumps(frame.get("id")) and "method" not in frame:
            awaiting = None
            steps.append({"op": "negotiate", "initialized": frame.get("result")})
        elif side == "from_plugin" and "method" in frame:
            steps.append({"op": "request", "id": frame["id"], "method": frame["method"],
                          "params": frame["params"], "recorded": frame})
        elif side == "from_host":
            steps.append({"op": "receive", "frame": frame})
    return steps


# -- the incremental handoff ---------------------------------------------------------------------------------

def unpack_released(root, work):
    """The released 1.4 Rust crate and Python wheel from the support kit, unpacked under work: their
    directories, (crate, wheel)."""
    kit = support(root)
    kit_manifest = json.loads(kit["sdk/support-manifest.json"])
    crate_dir, wheel_dir = work / "released-rust", work / "released-python"
    with tarfile.open(fileobj=io.BytesIO(kit["sdk/" + kit_manifest["rust_sdk"]]), mode="r:gz") as archive:
        archive.extractall(crate_dir, filter="data")
    with zipfile.ZipFile(io.BytesIO(kit["sdk/" + kit_manifest["python_sdk"]])) as archive:
        for name in archive.namelist():
            require(not PurePosixPath(name).is_absolute() and ".." not in PurePosixPath(name).parts, "support",
                    "unsafe wheel member " + name)
        archive.extractall(wheel_dir)
    return crate_dir / kit_manifest["rust_sdk"].removesuffix(".crate"), wheel_dir


def emit(root, work, surface, handshake):
    """protocol/plugin/generate.py's output for surface under the initialize schema whose bytes are handshake,
    written under work. Returns the generated files' bytes by path relative to work."""
    (work / "protocol/plugin").mkdir(parents=True)
    (work / "protocol/plugin/handshake.schema.json").write_bytes(handshake)
    files = generator(root).generate(work, copy.deepcopy(surface))
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return {path.relative_to(work).as_posix(): data for path, data in files.items()}


def stage(root, work, surface):
    """A copy of the checkout's SDK sources under work, with emit()'s output for surface under the checkout's
    initialize schema: what both SDKs ship for that surface. Returns the generated files' bytes by path relative
    to work."""
    shutil.copytree(root / "sdk", work / "sdk", ignore=shutil.ignore_patterns("target", "__pycache__", "._*"))
    return emit(root, work, surface, (root / "protocol/plugin/handshake.schema.json").read_bytes())


def reproduce(root, work):
    """The released 1.4 SDKs' generated sources regenerated by this checkout's generator from 1.4's own inputs,
    the support package's initialize schema and host schema, never the checkout's, each against the released
    crate's or wheel's file; and the checkout's hand-written sources against the released ones."""
    _, _, kit = released(root)  # the records checked, the support kit theirs
    crate, wheel = unpack_released(root, work)
    generated = emit(root, work / "reproduced", json.loads(kit["sdk/host-schema.json"]), kit["sdk/handshake.schema.json"])
    places = {"rust": crate, "python": wheel}
    rows = []
    for path, (kind, member) in GENERATED.items():
        theirs = (places[kind] / member).read_bytes()
        rows.append({"path": path, "sdk": kind, "kind": "generated", "released_sha256": sha(theirs),
                     "regenerated_sha256": sha(generated[path]), "equal": theirs == generated[path]})
    for path, (kind, member) in HANDWRITTEN.items():
        theirs = (places[kind] / member).read_bytes()
        ours = (root / path).read_bytes()
        rows.append({"path": path, "sdk": kind, "kind": "hand-written", "released_sha256": sha(theirs),
                     "checkout_sha256": sha(ours), "equal": theirs == ours})
    return {"crate": crate, "wheel": wheel, "generated": generated, "rows": rows}


def projection_diff(old, new):
    """What the host projection new adds to old, as increment() reads two surfaces."""
    return increment(json.loads(old), json.loads(new))


def handoff(root, work, selection, retired=()):
    """A candidate over the released 1.4: its surface (1.4 plus selection, refused unless additive), both SDKs
    generated for it under work/candidate, and its handoff record in the shape capability-handoff-schema.json
    gives. The record is a candidate: published is false, and its producer measurement and consumer witness
    stay pending until the card that owns the capability supplies them."""
    index, links, _ = released(root)
    latest = links[-1]
    contract = checkout_contract(root)
    idl, files = canonical(root)
    try:
        # In key order, as a plan file holds it: the SDKs' projection bytes are then the surface's digest.
        surface = json.loads(encoded(project(latest["manifest"]["surface"], idl, selection)))
    except ValueError as error:
        raise Refused("selection", str(error)) from error
    verdict = classify(released_contract(root), contract, retired)
    generated = stage(root, work / "candidate", surface)
    sdks = sdk_entries(work / "candidate", generated)
    step = increment(latest["manifest"]["surface"], surface)
    pending = "pending: the card that owns this capability supplies it; this record only hands the candidate over"
    record = {
        "format": 1, "kind": "incremental-host-sdk-handoff",
        "parent": {"version": LATEST, "tag": tag(LATEST), "source_commit": index["core"]["releases"][tag(LATEST)]["commit"],
                   "manifest_sha256": latest["digest"], "surface_sha256": latest["manifest"]["surface_sha256"]},
        "candidate": {"source_commit": candidate_commit(root),
                      "next_version": next_version(LATEST, verdict["verdict"]), "selection": selection,
                      "retired": sorted(retired),
                      "idl_files": files, "surface_sha256": sha(encoded(surface)),
                      "handshake_sha256": sha(encoded(contract["handshake"]))},
        "increment": {**step, "features": verdict["features"]},
        "classification": verdict["verdict"], "breaking": verdict["breaking"],
        "sdks": sdks,
        "status": "candidate", "published": False,
        "promotion": {"producer_measurement": {"status": "pending", "reason": pending},
                      "consumer_witness": {"status": "pending", "reason": pending}},
        "consumer_pin": {"pinned": LATEST, "moves_after": "qualified"},
    }
    if verdict["breaking"]:
        record["deployment_profile"] = None
    return record, surface, generated


def candidate_commit(root):
    """The commit whose IDL root holds, or None: a dirty tree or a copy outside git is no commit's IDL."""
    try:
        identity = source_identity(root)
    except subprocess.CalledProcessError:
        return None
    return None if identity["dirty"] else identity["commit"]


def next_version(parent, verdict):
    """The version a qualified candidate would take: the next minor when additive, else the next major."""
    major, minor, _ = map(int, parent.split("."))
    return f"{major}.{minor + 1}.0" if verdict == "additive-minor" else f"{major + 1}.0.0"


# Each promotion entry and the kind of witness document it must name.
WITNESSES = {"producer_measurement": "producer-measurement", "consumer_witness": "consumer-witness"}


def handoff_problems(record, root, folder=None):
    """Each reason a handoff record is not one the released 1.4 can take, as (rule, detail): it breaks the
    schema, extends something other than the locked 1.4, was made from other IDL than this checkout's, names a
    verdict, increment or version the locked 1.4 and its candidate do not give, its SDKs carry different IDL, or
    it is qualified on witnesses folder (the record's own, else root) does not hold as it records them."""
    schema = read(root / HANDOFF_SCHEMA)
    problems = [("schema", error) for error in schema_errors(record, schema)]
    if problems:
        return problems
    stable = read(root / LOCK)["stable"]
    if record["parent"] != {key: stable[key] for key in ("version", "tag", "source_commit", "manifest_sha256",
                                                         "surface_sha256")}:
        problems.append(("parent", "the handoff does not extend the locked " + LATEST))
    candidate = record["candidate"]
    if candidate["idl_files"] != canonical(root)[1]:
        problems.append(("idl", "the handoff was made from other IDL than this checkout's; it is re-derived only there"))
    else:
        problems += rederived(record, released_contract(root), checkout_contract(root), root)
    projections = {record["sdks"][kind]["host_projection_sha256"] for kind in ("rust", "python")}
    if projections != {candidate["surface_sha256"]}:
        problems.append(("idl-hash", "the Rust and Python SDKs do not carry the candidate's one IDL"))
    if candidate["next_version"] != next_version(stable["version"], record["classification"]):
        problems.append(("next-version", "an additive candidate takes the next minor, a breaking one the next major"))
    if record["consumer_pin"]["pinned"] != stable["version"]:
        problems.append(("consumer-pin", "consumers move off the locked stable before the candidate qualifies"))
    if record["status"] == "qualified":
        problems += witness_problems(record, folder or root, schema)
    return problems


def sdk_entries(work, generated):
    """What a record names of both SDKs stage() wrote under work for a candidate: each one's host projection
    digest, the digest of every file the generator wrote for it, and the digest of every file of the Rust crate or
    the Python package, hand-written ones included, which pins the exact SDK a witness ran."""
    return {kind: {"host_projection_sha256": sha(generated[f"sdk/{kind}/{projection}"]),
                   "generated": {p: sha(d) for p, d in sorted(generated.items()) if p.startswith(f"sdk/{kind}/")},
                   "files": {path.relative_to(work).as_posix(): sha(path.read_bytes())
                             for path in sorted((work / "sdk" / kind).rglob("*")) if path.is_file()}}
            for kind, projection in (("rust", "src/host-preview.json"), ("python", "yuki_plugin_sdk/host-preview.json"))}


def rederived(record, released, contract, root):
    """Where record disagrees with what the released contract and the candidate's own contract give: its surface,
    its increment, its verdict with what it breaks (retirements included), its initialize schema, and both SDKs as
    the generator writes them for the candidate."""
    candidate, problems = record["candidate"], []
    try:
        surface = json.loads(encoded(project(released["surface"], contract["surface"], candidate["selection"])))
    except ValueError as error:
        return [("selection", str(error))]
    verdict = classify(released, contract, candidate["retired"])
    if sha(encoded(surface)) != candidate["surface_sha256"]:
        problems.append(("idl-hash", "the candidate surface is not what its selection makes of the IDL"))
    with tempfile.TemporaryDirectory() as temporary:
        sdks = sdk_entries(Path(temporary), stage(root, Path(temporary), surface))
    if record["sdks"] != sdks:
        problems.append(("sdk", "the record's SDK files are not the ones the generator writes for its candidate"))
    if record["increment"] != {**increment(released["surface"], surface), "features": verdict["features"]}:
        problems.append(("increment", "the increment is not what the locked 1.4 and the candidate give"))
    if (record["classification"], record["breaking"]) != (verdict["verdict"], verdict["breaking"]):
        problems.append(("classification", f"the locked {LATEST} and the candidate make it {verdict['verdict']}"))
    if candidate["handshake_sha256"] != sha(encoded(contract["handshake"])):
        problems.append(("handshake", "the record names another initialize schema than the candidate's"))
    return problems


def witness_problems(record, folder, schema):
    """Each reason the two witnesses a qualified record names do not hold it up: a file missing from folder or
    changed since, a document that is no passing witness of its kind for this candidate's surface, its initialize
    schema and both its SDKs' generated files, or two witnesses that name different Hosts or consumers."""
    surface, handshake = record["candidate"]["surface_sha256"], record["candidate"]["handshake_sha256"]
    found, problems = {}, []
    for role, kind in WITNESSES.items():
        entry = record["promotion"][role]
        relative = PurePosixPath(entry["path"])
        path = folder / entry["path"]
        if relative.is_absolute() or ".." in relative.parts or not path.is_file():
            problems.append(("witness", f"{role} names no file in the handoff's folder: {entry['path']}"))
            continue
        data = path.read_bytes()
        if sha(data) != entry["sha256"]:
            problems.append(("witness", f"{role}'s bytes are not the ones its digest records"))
            continue
        try:
            document = json.loads(data)
        except ValueError:
            problems.append(("witness", f"{role} is not JSON"))
            continue
        errors = schema_errors(document, {"$ref": "#/$defs/witness"}, schema)
        if errors or document["kind"] != kind:
            problems.append(("witness", f"{role} is no passing {kind}: " + "; ".join(errors or ["another kind"])))
        elif document["candidate_surface_sha256"] != surface or document["host"]["surface_sha256"] != surface \
                or document["handshake_sha256"] != handshake or document["sdks"] != record["sdks"]:
            problems.append(("witness", f"{role} names another candidate, Host surface, initialize schema or SDK "
                                        "than the handoff"))
        else:
            found[role] = document
    if len(found) == 2 and len({encoded([w["host"], w["consumer"]]) for w in found.values()}) != 1:
        problems.append(("witness", "the producer measurement and the consumer witness name different Hosts or consumers"))
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch")
    commands.add_parser("lock")
    commands.add_parser("check")
    candidate = commands.add_parser("handoff")
    candidate.add_argument("--selection", type=Path, required=True)
    candidate.add_argument("--retired", nargs="*", default=[])
    candidate.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.command == "fetch":
        fetch(root)
    elif args.command == "lock":
        (root / LOCK).write_bytes(encoded(build_lock(root)))
    elif args.command == "check":
        problems = check(root)
        for rule, detail in problems:
            print(f"{rule}: {detail}", file=sys.stderr)
        return 1 if problems else 0
    else:
        args.out.mkdir(parents=True, exist_ok=False)
        record, _, _ = handoff(root, args.out, read(args.selection), args.retired)
        (args.out / "capability-handoff.json").write_bytes(encoded(record))
        problems = handoff_problems(record, root, args.out)
        for rule, detail in problems:
            print(f"{rule}: {detail}", file=sys.stderr)
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
