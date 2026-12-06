//! Feeds one scenario through the Rust SDK's negotiated-call guard and prints each decision, so the
//! same steps can be put to the Python SDK and the two compared.
use serde_json::{Value, json};
use std::io::{self, Read, Write};
use yuki_plugin_sdk::Id;
use yuki_plugin_sdk::host::{Calls, Incoming};

fn decide(calls: &mut Option<Calls>, step: &Value) -> Value {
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
