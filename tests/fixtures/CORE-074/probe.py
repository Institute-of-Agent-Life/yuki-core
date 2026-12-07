"""Feed one scenario through the Python SDK's negotiated-call guard and print each decision, so the same
steps can be put to the Rust SDK (probe.rs) and the two compared. The SDK is whichever yuki_plugin_sdk
PYTHONPATH reaches: a released wheel unpacked, or a generated candidate.

A step "offer", "accept" or "answer" puts the initialize handshake to a fresh peer bound as the step says: its
offer, its reply to another peer's initialize frame, or what it takes from another peer's reply to its offer."""

from dataclasses import asdict
import json
import sys

from yuki_plugin_sdk import Binding, Peer
from yuki_plugin_sdk.host import Calls


def handshake(step):
    binding = Binding.from_json(step["binding"])
    if step["op"] == "offer":
        return {"ok": True, "offer": asdict(binding.offer())}
    peer = Peer(binding)
    if step["op"] == "accept":
        return {"ok": True, "reply": peer.receive(json.dumps(step["frame"]).encode()).reply}
    peer.request(step["id"], binding.offer())
    received = peer.receive(json.dumps(step["reply"]).encode())
    if received.error is not None:
        return {"ok": False, "error": received.error}
    return {"ok": True, "features": received.result.features}


def main():
    calls = None
    for step in json.load(sys.stdin):
        try:
            if step["op"] in ("offer", "accept", "answer"):
                decision = handshake(step)
            elif step["op"] == "negotiate":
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
