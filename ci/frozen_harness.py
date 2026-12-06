"""Where a frozen core harness starts the owner binary, learned from that harness's own code.

A witness replays a published candidate through the harness of the commit it pins, so the candidate
must sit where that harness looks. Two layouts exist. A harness whose service.py imports
tests/harness/cargo_target.py starts the binary a build record names under CARGO_TARGET_DIR. An
older one, such as 0ef956a9's, builds <ctx.root>/target/<profile>/yuki-core itself, with the profile
its compact Owner hands Service, else Service's default."""

import ast
import hashlib
import importlib.util
import json
import os
import types
from pathlib import Path

NAME = "yuki-core.exe" if os.name == "nt" else "yuki-core"
ROLES = {"ci": "service", "release": "release"}


def owner_profile(compact):
    """The profile compact.py's Owner hands Service: a constant it passes, or the default of the Owner
    parameter it passes; None when it passes none, so Service's own default applies. Refused when the
    harness's code says neither."""
    tree = ast.parse(compact)
    owner = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Owner"), None)
    init = next((node for node in (owner.body if owner else []) if isinstance(node, ast.FunctionDef)
                 and node.name == "__init__"), None)
    made = [node for node in ast.walk(init) if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Service"] \
        if init else []
    if len(made) != 1:
        raise ValueError("the frozen compact.Owner does not start exactly one Service")
    given = ([keyword.value for keyword in made[0].keywords if keyword.arg == "profile"] or made[0].args[2:3])
    if not given:
        return None
    if isinstance(given[0], ast.Constant):
        return given[0].value
    parameters = init.args.args[-len(init.args.defaults):] if init.args.defaults else []
    defaults = {p.arg: d for p, d in zip(parameters, init.args.defaults)}
    if isinstance(given[0], ast.Name) and isinstance(defaults.get(given[0].id), ast.Constant):
        return defaults[given[0].id].value
    raise ValueError("the frozen compact.Owner hands Service a profile its code does not fix")


def place(source, root, exe):
    """Put exe, the candidate's verified bytes, where the harness in source starts the owner of a case
    whose ctx.root is root. Returns the path, the layout ("record" or "profile") and the environment
    the harness needs for it."""
    source, root = Path(source), Path(root)
    service = (source / "tests/harness/service.py").read_text(encoding="utf-8")
    profile = owner_profile((source / "tests/harness/compact.py").read_text(encoding="utf-8"))
    imports = {alias.name for node in ast.walk(ast.parse(service)) if isinstance(node, ast.ImportFrom)
               for alias in node.names if node.module == "tests.harness.cargo_target"}
    if "cargo_binary" in imports:
        profile = profile or "ci"
        if profile not in ROLES:
            raise ValueError(f"a build record names no binary for the {profile} profile")
        target = root / "target"
        path = target / profile / NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(exe)
        record = root / "rust-build.json"
        record.write_text(json.dumps({"binaries": {ROLES[profile]: {
            "path": f"{profile}/{NAME}", "sha256": hashlib.sha256(exe).hexdigest()}}}), encoding="utf-8")
        return {"path": str(path), "layout": "record",
                "environment": {"CARGO_TARGET_DIR": str(target), "YUKI_RUST_BUILD": str(record)}}
    # The harness computes the path itself: ask its own Service, as its Owner would make it.
    spec = importlib.util.spec_from_file_location("frozen_harness_service", source / "tests/harness/service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    context = types.SimpleNamespace(root=root)
    owner = module.Service(context, root / "probe") if profile is None else module.Service(context, root / "probe", profile)
    path = Path(owner.binary)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("the frozen harness looks for its binary outside the witness's own root")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(exe)
    return {"path": str(path), "layout": "profile", "environment": {}}
