//! One file source for copy_file, view_file and send(file): `device` is always the computer the
//! source is on and `to_device` the destination computer (upstream file_source, #576/#600).
use super::contract::Refusal;
use serde_json::Value;

fn choose_one() -> Refusal {
    Refusal::new(
        "choose_one_source",
        "来源三选一：path（可带 device）、artifact_id，或 event_id 加 attachment",
    )
}

/// The message has no such attachment, or there is no such message for who asks.
pub(crate) fn no_attachment() -> Refusal {
    Refusal::new(
        "attachment_not_found",
        "这条消息没有该附件；先读聊天记录，用真实 event_id 与从 0 开始的 attachment",
    )
}

/// Where a file comes from.
#[derive(Clone, Debug, PartialEq)]
pub enum Source {
    /// A path in Yuki's own environment, or on the named computer.
    Path {
        path: String,
        device: Option<String>,
    },
    /// A published or sent file snapshot.
    Artifact(String),
    /// One attachment of a chat message.
    Attachment { event: i64, index: i64 },
}

/// The attachment a path of the shared originals names: `<directory of its message>/<number>-<digest>.<extension>`.
fn cached(path: &str) -> Option<Source> {
    let mut parts = path
        .strip_prefix(crate::media::handles::CACHE)?
        .splitn(3, '/');
    let _conversation = parts.next()?;
    let event = parts.next()?.parse().ok().filter(|n| *n > 0)?;
    let index = parts.next()?.split_once('-')?.0.parse().ok()?;
    Some(Source::Attachment { event, index })
}

/// The one selected source; any other combination is choose_one_source.
pub fn source(args: &Value) -> Result<Source, Refusal> {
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
    let text = |key: &str| args[key].as_str().map(str::to_owned);
    // A number no message can have is one that has no attachment (upstream `attachment_not_found`).
    let number = |key: &str| {
        args[key].as_i64().ok_or_else(|| {
            if args[key].is_number() {
                no_attachment()
            } else {
                choose_one()
            }
        })
    };
    Ok(if let Some(path) = text("path") {
        let device = text("device");
        match cached(&path) {
            Some(attachment) if device.is_none() => attachment,
            _ => Source::Path { path, device },
        }
    } else if let Some(id) = text("artifact_id") {
        Source::Artifact(id)
    } else {
        Source::Attachment {
            event: number("event_id")?,
            index: number("attachment")?,
        }
    })
}

/// A copy_file call: one source, a destination path, and the destination computer if any.
#[derive(Clone, Debug, PartialEq)]
pub struct Copy {
    pub source: Source,
    pub destination: String,
    pub to_device: Option<String>,
}
pub fn request(args: &Value) -> Result<Copy, Refusal> {
    Ok(Copy {
        source: source(args)?,
        destination: args["destination"]
            .as_str()
            .ok_or_else(|| Refusal::new("tool_input_validation_failed", "参数 destination：必填"))?
            .to_owned(),
        to_device: args["to_device"].as_str().map(str::to_owned),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn device_names_the_source_and_to_device_the_destination() {
        assert_eq!(
            request(&json!({"path":"a","device":"d1","destination":"b","to_device":"d2"})).unwrap(),
            Copy {
                source: Source::Path {
                    path: "a".into(),
                    device: Some("d1".into())
                },
                destination: "b".into(),
                to_device: Some("d2".into()),
            }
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
        let original = "/inputs/media-cache/v1/conversation/42/3-abc.png";
        assert_eq!(
            source(&json!({"path":original})).unwrap(),
            Source::Attachment {
                event: 42,
                index: 3
            }
        );
        for other in [
            json!({"path":original,"device":"d1"}),
            json!({"path":"/inputs/media-cache/v1/conversation/42/"}),
            json!({"path":"/workspace/42/3-abc.png"}),
        ] {
            assert!(matches!(source(&other).unwrap(), Source::Path { .. }));
        }
        let beyond = json!({"event_id":1_u64 << 63,"attachment":0,"destination":"b"});
        assert_eq!(request(&beyond).unwrap_err().error, "attachment_not_found");
    }
}
