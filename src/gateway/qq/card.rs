//! What a share card says, for the model and the history: bounded words out of a payload nobody vouches for, as
//! upstream's `adapters/onebot/card_parser.py` takes them.
use crate::ingress::admit::Card;
use serde_json::{Map, Value};

const PAYLOAD: usize = 128_000;
const FIELD: usize = 500;
const TEXT: usize = 2000;

pub(super) fn read(data: &Value) -> Option<Card> {
    let payload = match data {
        Value::Object(payload) => payload.clone(),
        Value::String(raw) if !raw.is_empty() && raw.chars().count() <= PAYLOAD => {
            match serde_json::from_str::<Value>(raw).ok()? {
                Value::Object(payload) => payload,
                _ => return None,
            }
        }
        _ => return None,
    };
    let prompt = field(&payload, &["prompt"]);
    let meta = described(payload.get("meta"));
    let title = field(&meta, &["title"]);
    let description = field(&meta, &["desc", "description"]);
    let provider = field(&meta, &["tag", "source"]);
    let links = ["jumpUrl", "jump_url", "url"];
    let link = if links.iter().any(|key| given(meta.get(*key)).is_some()) {
        field(&meta, &links)
    } else {
        field(&payload, &["jumpUrl"])
    };
    let (kind, number) = netease(&link, &prompt);
    let mut lines = Vec::new();
    if !title.is_empty() {
        lines.push(format!("标题：{title}"));
    } else if !prompt.is_empty() {
        lines.push(format!("标题：{prompt}"));
    }
    for (label, text) in [("说明", &description), ("来源", &provider)] {
        if !text.is_empty() {
            lines.push(format!("{label}：{text}"));
        }
    }
    if let (Some(kind), Some(number)) = (kind, number) {
        lines.push(format!("网易云{kind} ID：{number}"));
    }
    if !link.is_empty() {
        lines.push(format!("链接：{link}"));
    }
    if lines.is_empty() {
        return None;
    }
    let heading = match kind {
        Some("专辑") => "用户分享了一个网易云专辑",
        Some(_) => "用户分享了一首网易云歌曲",
        None => "用户分享了一张卡片",
    };
    let text = clean(&format!("[{heading}]\n{}", lines.join("\n")));
    let summary = [title, prompt, provider]
        .into_iter()
        .find(|text| !text.is_empty())
        .unwrap_or_else(|| "分享卡片".into());
    Some(Card {
        text: text.chars().take(TEXT).collect(),
        summary,
        url: (!link.is_empty()).then_some(link),
    })
}

/// The part of the payload that describes what was shared.
fn described(meta: Option<&Value>) -> Map<String, Value> {
    let Some(meta) = meta.and_then(Value::as_object) else {
        return Map::new();
    };
    ["news", "music", "detail_1", "miniapp"]
        .iter()
        .find_map(|key| meta.get(*key).and_then(Value::as_object))
        .or_else(|| meta.values().find_map(Value::as_object))
        .cloned()
        .unwrap_or_default()
}

/// A value that says something: not null, false, zero or empty.
fn given(value: Option<&Value>) -> Option<&Value> {
    value.filter(|value| match value {
        Value::Null => false,
        Value::Bool(set) => *set,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(items) => !items.is_empty(),
    })
}

/// The first of these keys that says something, when that is text.
fn field(from: &Map<String, Value>, keys: &[&str]) -> String {
    let text = keys
        .iter()
        .find_map(|key| given(from.get(*key)))
        .and_then(Value::as_str)
        .unwrap_or("");
    clean(text).chars().take(FIELD).collect()
}

/// One kind of line end, no control characters, no blanks at the ends of lines.
fn clean(text: &str) -> String {
    let text = text.replace("\r\n", "\n").replace('\r', "\n");
    let kept: String = text
        .chars()
        .filter(|c| matches!(c, '\n' | '\t') || !c.is_ascii_control())
        .collect();
    let lines: Vec<&str> = kept.lines().map(str::trim_end).collect();
    lines.join("\n").trim().to_owned()
}

/// Whether the link is of a NetEase album or song, and its number there.
fn netease(link: &str, prompt: &str) -> (Option<&'static str>, Option<String>) {
    let Ok(url) = reqwest::Url::parse(link) else {
        return (None, None);
    };
    let host = url.host_str().unwrap_or("").trim_end_matches('.');
    if !["music.163.com", "y.music.163.com"].contains(&host) {
        return (None, None);
    }
    let path = url.path().to_lowercase();
    let kind = if path.contains("/album") || prompt.contains("专辑") {
        Some("专辑")
    } else if path.contains("/song") || prompt.contains("歌曲") {
        Some("歌曲")
    } else {
        None
    };
    let number = url
        .query_pairs()
        .find(|(key, value)| key == "id" && !value.is_empty())
        .map(|(_, value)| value.into_owned())
        .filter(|value| value.chars().all(|c| c.is_ascii_digit()));
    (kind, number)
}

#[cfg(test)]
mod tests {
    use super::read;
    use serde_json::json;

    #[test]
    fn a_card_that_says_nothing_or_is_no_object_is_none() {
        for data in [
            json!(null),
            json!(""),
            json!("[1]"),
            json!("{"),
            json!("{\"meta\":{\"news\":{\"title\":7}}}"),
        ] {
            assert!(read(&data).is_none(), "{data}");
        }
        let card = read(
            &json!({"prompt":"[分享] 一页\u{0}","meta":{"other":{"url":"https://example.test/a?id=5"}}}),
        );
        assert_eq!(
            card.unwrap().text,
            "[用户分享了一张卡片]\n标题：[分享] 一页\n链接：https://example.test/a?id=5"
        );
    }
}
