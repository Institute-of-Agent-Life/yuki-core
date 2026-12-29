"""Targeted Rust checks on win. Their partial snapshot never produces a suite receipt."""
import argparse
import io
import json
import shlex
import sys
from pathlib import Path

import win_docker as win


def selected(cards, registry):
    if not cards or len(cards) != len(set(cards)):
        raise ValueError("select distinct Rust cards")
    for card in cards:
        spec = registry.get(card, {})
        if not spec.get("rust") or spec.get("release") or spec.get("footprint") or spec.get("released_host"):
            raise ValueError(f"{card} needs the full suite or is not a Rust card")
    return cards


def guest(cards):
    import check
    import os

    out = Path("/tmp/yuki/out")
    out.mkdir(exist_ok=False)
    os.environ["YUKI_V4_HOST"] = "win"
    failed = False
    anchor = None
    for card in cards:
        dest = out / card / "ci"
        args = argparse.Namespace(card=card, out=dest, fault=None)
        if check.run_card(args, anchor):
            # A case failure need not hide other regressions. Never reuse an unverified build
            # or continue after a storage or cleanup failure.
            stage = json.loads((dest / "k16-stage.json").read_bytes())
            if not anchor or stage["status"] != "pass" or stage["over_h"] or stage["validation"]:
                return 1
            failed = True
            continue
        receipt = json.loads((dest / "manifest.json").read_bytes())
        if receipt["status"] != "verified" or receipt["card"] != card:
            raise ValueError("missing native verification")
        if not anchor:
            anchor = dest, receipt
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cards", nargs="+")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    cards = selected(args.cards, json.loads((win.ROOT / "ci/checks.json").read_bytes())["cards"])
    with win.Journal(win.HISTORY) as history, io.BytesIO() as buf:
        image = win.build_image((win.ROOT / win.RECIPE).read_bytes())
        source = win.snapshot(win.ROOT, buf, focused=True)
        if source["files"][win.RECIPE] != image["recipe_sha256"]:
            raise ValueError("recipe changed")
        print("Targeted snapshot:", len(source["files"]), "files,", buf.getbuffer().nbytes, "bytes", flush=True)
        command = win.RUN.split("code=0", 1)[0] + (
            "python3 -B -m unittest discover -s ci -p test_check.py >&2\n"
            "python3 -B -m unittest discover -s ci -p test_win_docker.py >&2\n"
            "python3 -B -c 'import sys; sys.path.insert(0, \"ci\"); import win_focus; "
            "sys.exit(win_focus.guest(sys.argv[1:]))' " + shlex.join(cards))
        return win.run(image, args.out.resolve(), buf, history, command=command,
                       stage_name="win-docker:targeted:" + ",".join(cards))


if __name__ == "__main__":
    sys.exit(main())
