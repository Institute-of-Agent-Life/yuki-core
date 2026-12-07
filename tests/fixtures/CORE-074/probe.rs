//! Feeds one scenario through the Rust SDK's negotiated-call guard and prints each decision, so the
//! same steps can be put to the Python SDK and the two compared.
//!
//! A step "offer", "accept" or "answer" puts the initialize handshake to a fresh peer bound as
//! the step says: its offer, its reply to another peer's initialize frame, or what it takes from
//! another peer's reply to its offer.
use serde_json::{Value, json};
use std::io::{self, Read, Write};
use yuki_plugin_sdk::host::{Calls, Incoming};
use yuki_plugin_sdk::{Binding, Id, Peer, Received};

fn handshake(step: &Value) -> Value {
    let Ok(binding) = serde_json::from_value::<Binding>(step["binding"].clone()) else {
        return json!({"ok": false, "error": "invalid binding"});
    };
    if step["op"] == "offer" {
        return json!({"ok": true, "offer": binding.offer()});
    }
    let mut peer = match Peer::new(binding.clone()) {
        Ok(peer) => peer,
        Err(error) => return json!({"ok": false, "error": error}),
    };
    if step["op"] == "accept" {
        return match peer.receive(step["frame"].to_string().as_bytes()) {
            Ok(Received::Reply(reply)) => json!({"ok": true, "reply": reply}),
            Ok(_) => json!({"ok": false, "error": "no reply"}),
            Err(error) => json!({"ok": false, "error": error}),
        };
    }
    let Ok(id) = serde_json::from_value::<Id>(step["id"].clone()) else {
        return json!({"ok": false, "error": "invalid id"});
    };
    if let Err(error) = peer.request(id, binding.offer()) {
        return json!({"ok": false, "error": error});
    }
    match peer.receive(step["reply"].to_string().as_bytes()) {
        Ok(Received::Response { result: Ok(result), .. }) => {
            json!({"ok": true, "features": result.features})
        }
        Ok(Received::Response { result: Err(error), .. }) => json!({"ok": false, "error": error}),
        Ok(_) => json!({"ok": false, "error": "no response"}),
        Err(error) => json!({"ok": false, "error": error}),
    }
}

fn decide(calls: &mut Option<Calls>, step: &Value) -> Value {
    if ["offer", "accept", "answer"].iter().any(|op| step["op"] == *op) {
        return handshake(step);
    }
    if step["op"] == "negotiate" {
        *calls = None;
        return match Calls::negotiated(&step["initialized"]) {
            Ok(negotiated) => {
                *calls = Some(negotiated);
                json!({"ok": true})
            }
            Err(error) => json!({"ok": false, "error": error}),
        };
    }
    let Some(calls) = calls.as_mut() else {
        return json!({"ok": false, "error": "not negotiated"});
    };
    if step["op"] == "request" {
        let Ok(id) = serde_json::from_value::<Id>(step["id"].clone()) else {
            return json!({"ok": false, "error": "invalid id"});
        };
        let method = step["method"].as_str().unwrap_or_default();
        return match calls.request(id, method, step["params"].clone()) {
            Ok(frame) => json!({"ok": true, "frame": frame}),
            Err(error) => json!({"ok": false, "error": error}),
        };
    }
    match calls.receive(step["frame"].to_string().as_bytes()) {
        Ok(Incoming::Call { method, .. }) => json!({"ok": true, "kind": "call", "method": method}),
        Ok(Incoming::Notification { method, .. }) => {
            json!({"ok": true, "kind": "notification", "method": method})
        }
        Ok(Incoming::Result { method, .. }) => json!({"ok": true, "kind": "response", "method": method}),
        Err(error) => json!({"ok": false, "error": error}),
    }
}

fn main() {
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).expect("a scenario on stdin");
    let steps: Vec<Value> = serde_json::from_str(&input).expect("a JSON array of steps");
    let mut calls = None;
    let mut output = io::stdout().lock();
    for step in &steps {
        writeln!(output, "{}", decide(&mut calls, step)).expect("stdout");
    }
}
