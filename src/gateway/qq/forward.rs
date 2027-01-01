//! One layer of a merged forward, as `get_forward_msg` gives it (upstream `adapters/onebot/normalizer.py`,
//! `forward_nodes`). A forward inside it is counted and never opened.
use super::{Hub, frame, projection};
use crate::{Result, ingress::admit::Segment, media::forwards::Observed};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::{collections::HashSet, time::Duration};

/// How many messages, and how many files, one forward may bring. QQ's own limit is far below it.
const MOST: usize = 1000;
/// How long the platform has: it may have to fetch the messages itself.
const WAIT: Duration = Duration::from_secs(30);

pub(crate) struct Node {
    pub author: String,
    pub time: Option<i64>,
    pub text: String,
    pub files: Vec<File>,
    pub nested: usize,
}
pub(crate) struct File {
    pub observed: Observed,
    /// What the model reads of it besides its number.
    pub facts: Map<String, Value>,
}

impl Hub {
    /// Asked through the account that received the message, and no other.
    pub(crate) async fn forward(&self, stage: &str, locator: &str) -> Result<Vec<Node>> {
        let bot = self
            .inner()
            .and_then(|inner| inner.bot_of(stage))
            .ok_or("original receiver unavailable")?;
        let mut answer = self
            .request_within(stage, "get_forward_msg", json!({"id":locator}), None, WAIT)
            .await?;
        if answer["status"] != "ok" || answer["retcode"] != 0 {
            return Err("forward unavailable".into());
        }
        crate::commands::secrets::scrub(&mut answer["data"]);
        nodes(&answer["data"], bot)
    }
}

/// The list of messages, wherever the gateway puts it.
fn listed(payload: &Value) -> Result<&Vec<Value>> {
    if let Some(items) = payload.as_array() {
        return Ok(items);
    }
    if payload["status"] == "failed"
        || payload
            .get("retcode")
            .is_some_and(|code| code.as_i64() != Some(0))
    {
        return Err("forward unavailable".into());
    }
    let data = &payload["data"];
    [
        &payload["messages"],
        &payload["message_list"],
        data,
        &data["list"],
        &data["messages"],
        &data["message_list"],
    ]
    .into_iter()
    .find_map(Value::as_array)
    .ok_or_else(|| "invalid forward".into())
}

fn nodes(payload: &Value, bot: &str) -> Result<Vec<Node>> {
    let items = listed(payload)?;
    if items.len() > MOST {
        return Err("forward too long".into());
    }
    let nodes = items
        .iter()
        .map(|item| node(item, bot))
        .collect::<Result<Vec<_>>>()?;
    if nodes.iter().map(|node| node.files.len()).sum::<usize>() > MOST {
        return Err("forward has too many files".into());
    }
    Ok(nodes)
}

fn node(item: &Value, bot: &str) -> Result<Node> {
    let body = if !item.is_object() {
        return Err("invalid forward".into());
    } else if item["type"] == "node" && item["data"].is_object() {
        &item["data"]
    } else {
        item
    };
    let parts = match body.get("message").unwrap_or(&body["content"]) {
        Value::Array(parts) => parts.clone(),
        Value::String(text) => coded(text),
        Value::Null => vec![],
        _ => return Err("invalid forward".into()),
    };
    let (mut said, mut names) = (Vec::<Segment>::new(), Vec::new());
    let (mut files, mut nested) = (Vec::new(), 0);
    for (index, part) in parts.iter().enumerate() {
        let (Some(kind), Some(data)) = (
            part["type"].as_str().filter(|kind| !kind.is_empty()),
            part["data"].as_object(),
        ) else {
            return Err("invalid forward".into());
        };
        match kind {
            "image" | "video" | "file" | "record" => files.push(file(index, part, kind, data)),
            "forward" | "node" => nested += 1,
            // A part that says nothing readable takes nothing from the rest.
            _ => {
                if let Ok(Some((segment, name))) = frame::segment(index, part) {
                    said.push(segment);
                    names.push(name);
                }
            }
        }
    }
    let time = match &body["time"] {
        Value::Number(at) => at.as_i64(),
        _ => None,
    };
    if time.is_some_and(|at| chrono::DateTime::from_timestamp(at, 0).is_none()) {
        return Err("invalid forward".into());
    }
    let author = [
        &body["sender"]["card"],
        &body["sender"]["nickname"],
        &body["nickname"],
    ]
    .into_iter()
    .find_map(frame::id)
    .unwrap_or_default();
    Ok(Node {
        author,
        time,
        text: projection::render(&mut said, &names, &HashSet::from([bot])),
        files,
        nested,
    })
}

fn file(index: usize, part: &Value, kind: &str, data: &Map<String, Value>) -> File {
    let (reference, onebot, sticker) = match frame::segment(index, part) {
        Ok(Some((
            Segment::Media {
                reference,
                onebot,
                sticker,
                ..
            },
            _,
        ))) => (Some(reference), onebot, sticker.is_some()),
        _ => (None, None, false),
    };
    let handle = |key: &str| {
        data.get(key)
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
    };
    let mut names: Vec<_> = ["file", "file_id", "media_id"]
        .into_iter()
        .filter_map(|key| handle(key).map(|value| (key, value)))
        .collect();
    if names.is_empty() {
        names.extend(handle("url").map(|value| ("url", value)));
    }
    let identity = format!(
        "{:x}",
        Sha256::digest(json!([kind, names]).to_string().as_bytes())
    );
    let mut facts = Map::new();
    for key in ["filename", "name", "mime_type", "size"] {
        if let Some(value) = data.get(key).filter(|v| v.is_string() || v.is_number()) {
            facts.insert(key.into(), value.clone());
        }
    }
    if !data.contains_key("size")
        && let Some(size) = data
            .get("file_size")
            .filter(|v| v.is_string() || v.is_number())
    {
        facts.insert("size".into(), size.clone());
    }
    if sticker {
        facts.insert("sticker".into(), json!(true));
    }
    File {
        observed: Observed {
            outer: 0,
            kind: kind.into(),
            identity,
            // Bytes that came with the answer are not kept in a reference.
            origin: reference.filter(|r| !r.starts_with("base64://") && !r.starts_with("data:")),
            onebot: onebot.and_then(|onebot| serde_json::to_string(&onebot).ok()),
        },
        facts,
    }
}

/// A message in its string form: text, and `[CQ:kind,key=value,...]` for everything else.
fn coded(text: &str) -> Vec<Value> {
    let plain = |text: &str| {
        text.replace("&#44;", ",")
            .replace("&#91;", "[")
            .replace("&#93;", "]")
            .replace("&amp;", "&")
    };
    let word = |text: &str| {
        !text.is_empty()
            && text
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
    };
    let written = |text: &str| json!({"type":"text","data":{"text":plain(text)}});
    let mut parts = Vec::new();
    let (mut from, mut look) = (0, 0);
    while let Some(start) = text[look..].find("[CQ:").map(|at| at + look) {
        look = start + 4;
        let Some(end) = text[look..].find(']').map(|at| at + look) else {
            break;
        };
        let mut fields = text[look..end].split(',');
        let kind = fields.next().unwrap_or_default();
        let mut data = Map::new();
        let whole = word(kind)
            && fields.filter(|field| !field.is_empty()).all(|field| {
                field.split_once('=').is_some_and(|(key, value)| {
                    data.insert(key.into(), json!(plain(value)));
                    word(key)
                })
            });
        if !whole {
            continue;
        }
        if from < start {
            parts.push(written(&text[from..start]));
        }
        parts.push(json!({"type":kind,"data":data}));
        look = end + 1;
        from = look;
    }
    if from < text.len() {
        parts.push(written(&text[from..]));
    }
    parts
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_envelope_gives_the_same_list() {
        let list = json!([{"nickname":"甲","content":"你好"}]);
        for payload in [
            list.clone(),
            json!({"messages":list}),
            json!({"message_list":list}),
            json!({"data":list}),
            json!({"data":{"list":list}}),
            json!({"status":"ok","retcode":0,"data":{"messages":list}}),
            json!({"data":{"message_list":list}}),
        ] {
            let nodes = nodes(&payload, "100").unwrap();
            assert_eq!(
                (nodes[0].author.as_str(), nodes[0].text.as_str()),
                ("甲", "你好")
            );
        }
        assert!(nodes(&json!({"status":"failed","retcode":1200,"data":[]}), "100").is_err());
        assert!(nodes(&json!({"data":null}), "100").is_err());
        assert!(nodes(&json!(["不是对象"]), "100").is_err());
        assert!(nodes(&json!({"messages":[]}), "100").unwrap().is_empty());
    }

    #[test]
    fn a_message_in_string_form_is_read_like_its_parts() {
        let item = json!({"message":"看&#91;这&#93;[CQ:at,qq=100] [CQ:image,file=a.png,url=u&#44;v&amp;w][CQ:forward,id=9] [CQ:坏"});
        let node = node(&item, "100").unwrap();
        assert_eq!(node.text, "看[这][提及Agent]  [CQ:坏");
        assert_eq!((node.files.len(), node.nested), (1, 1));
        assert_eq!(node.files[0].observed.origin.as_deref(), Some("a.png"));
    }

    #[test]
    fn a_new_signature_is_no_new_file() {
        let read = |url: &str| {
            let item = json!({"message":[{"type":"file","data":{"file":"r.pdf","url":url,"file_size":12}}]});
            node(&item, "100").unwrap().files.remove(0)
        };
        let (old, new) = (read("https://a/?k=1"), read("https://a/?k=2"));
        assert_eq!(old.observed.identity, new.observed.identity);
        assert_ne!(old.observed.origin, new.observed.origin);
        assert_eq!(Value::Object(new.facts), json!({"size":12}));
    }
}
