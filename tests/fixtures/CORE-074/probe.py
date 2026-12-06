"""Feed one scenario through the Python SDK's negotiated-call guard and print each decision, so the same
steps can be put to the Rust SDK (probe.rs) and the two compared. The SDK is whichever yuki_plugin_sdk
PYTHONPATH reaches: a released wheel unpacked, or a generated candidate."""

import json
import sys

from yuki_plugin_sdk.host import Calls


def main():
    calls = None
    for step in json.load(sys.stdin):
        try:
            if step["op"] == "negotiate":
                calls = None
                calls = Calls(step["initialized"])
                decision = {"ok": True}
            elif calls is None:
                decision = {"ok": False, "error": "not negotiated"}
            elif step["op"] == "request":
                decision = {"ok": True, "frame": calls.request(step["id"], step["method"], step["params"])}
            else:
                kind, method, _ = calls.receive(step["frame"])
                decision = {"ok": True, "kind": kind, "method": method}
        except ValueError as error:
            decision = {"ok": False, "error": str(error)}
        print(json.dumps(decision, sort_keys=True))


main()
