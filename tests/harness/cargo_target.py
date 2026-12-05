"""Where this run's cargo build put a binary."""

import os
from pathlib import Path


def cargo_binary(root, profile="debug", name="yuki-core"):
    """root's binary under the CARGO_TARGET_DIR the build used, else under root/target. ci/check.py
    runs cargo from root, so a relative CARGO_TARGET_DIR is relative to root."""
    target = Path(os.environ.get("CARGO_TARGET_DIR") or "target")
    return (target if target.is_absolute() else Path(root) / target) / profile / (
        name + ".exe" if os.name == "nt" else name)
