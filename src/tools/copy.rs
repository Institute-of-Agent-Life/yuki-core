//! One file source for copy_file, view_file and send(file): `device` is always the computer the
//! source is on and `to_device` the destination computer (upstream file_source, #576/#600).
use super::contract::Refusal;
use serde_json::{Map, Value, json};

fn choose_one() -> Refusal {
    Refusal::new(
        "choose_one_source",
        "来源三选一：path（可带 device）、artifact_id，或 event_id 加 attachment",
    )
}

/// The one selected source; any other combination is choose_one_source.
pub fn source(args: &Value) -> Result<Value, Refusal> {
    let has = |key: &str| args.get(key).is_some_and(|v| !v.is_null());
    let chosen = [
        has("path"),
        has("artifact_id"),
        has("event_id") || has("attachment"),
    ];
    if chosen.iter().filter(|c| **c).count() != 1
        || has("event_id") != has("attachment")
        || (has("device") && !has("path"))
    {
        return Err(choose_one());
    }
    let mut out = Map::new();
    for key in ["path", "device", "artifact_id", "event_id", "attachment"] {
        if has(key) {
            out.insert(key.into(), args[key].clone());
        }
    }
    Ok(Value::Object(out))
}

/// The typed copy request an effect provider receives: where the bytes come from and go to.
pub fn request(args: &Value) -> Result<Value, Refusal> {
    let mut destination = json!({"path":args["destination"]});
    if let Some(device) = args.get("to_device").filter(|v| !v.is_null()) {
        destination["device"] = device.clone();
    }
    Ok(json!({"source":source(args)?,"destination":destination}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn device_names_the_source_and_to_device_the_destination() {
        assert_eq!(
            request(&json!({"path":"a","device":"d1","destination":"b","to_device":"d2"})).unwrap(),
            json!({"source":{"path":"a","device":"d1"},"destination":{"path":"b","device":"d2"}})
        );
        for refused in [
            json!({"path":"a","artifact_id":"x","destination":"b"}),
            json!({"event_id":1,"destination":"b"}),
            json!({"attachment":0,"destination":"b"}),
            json!({"artifact_id":"x","device":"d1","destination":"b"}),
            json!({"destination":"b"}),
        ] {
            assert_eq!(request(&refused).unwrap_err().error, "choose_one_source");
        }
    }
}
