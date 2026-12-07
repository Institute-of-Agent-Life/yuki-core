"""A plugin with no SDK, for CORE-074's refusal on the released 1.4 Host.

It initializes from the binding its Host passes, then sends each frame of a script file exactly as written,
whatever the Host negotiated, so no SDK can hold one back and only the Host can refuse it. It waits for each
reply before the next frame, then stays connected until the Host closes its stdin. Every frame either way goes
to a JSON-lines log as {"direction", "frame"}.

  python raw_peer.py SCRIPT LOG
"""

import json
import os
import sys
from pathlib import Path


def main():
    script, log = Path(sys.argv[1]), Path(sys.argv[2])
    binding = json.loads(os.environ["YUKI_PLUGIN_BINDING"])

    def record(direction, frame):
        with log.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"direction": direction, "frame": frame}) + "\n")

    # Bytes either way, as relay.py frames them: text mode would end each line with \r\n on Windows.
    def send(frame):
        record("from_plugin", frame)
        sys.stdout.buffer.write((json.dumps(frame) + "\n").encode())
        sys.stdout.buffer.flush()

    def answer(number):
        while line := sys.stdin.buffer.readline():
            frame = json.loads(line)
            record("from_host", frame)
            if frame.get("id") == number and "method" not in frame:
                return frame
        sys.exit(0)

    version = {"major": 1, "minor": 0}
    send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
          "params": {"declarations": binding["declarations"], "manifest_revision": binding["manifest_revision"],
                     "optional_features": [], "required_features": ["initialize"],
                     "versions": {"min": version, "max": version}}})
    if "result" not in answer(1):
        return
    for frame in json.loads(script.read_bytes()):
        send(frame)
        answer(frame["id"])
    while line := sys.stdin.buffer.readline():
        record("from_host", json.loads(line))


if __name__ == "__main__":
    main()
