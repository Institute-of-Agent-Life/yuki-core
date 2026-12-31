//! What a gateway says of the files of a message, and of the message it answers: names, MIME types and sizes, and for a
//! quoted message its words and its attachments (upstream `telegram_ingress.py`). Both stand beside the segments.
use crate::Result;
use serde_json::{Value, json};
use sqlx::SqliteConnection;

struct File {
    /// A segment of the message, or which attachment of the quoted one.
    at: i64,
    name: Option<String>,
    mime: Option<String>,
    size: Option<i64>,
    sticker: bool,
    summary: Option<String>,
}
impl File {
    fn of(value: &Value, at: &str) -> Option<Self> {
        let text = |key: &str| {
            value[key]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(|s| s.chars().take(512).collect::<String>())
        };
        Some(Self {
            at: value[at].as_i64().filter(|n| *n >= 0)?,
            name: text("name"),
            mime: text("mime_type"),
            size: value["file_size"].as_i64().filter(|n| *n >= 0),
            sticker: value["is_sticker"] == true,
            summary: text("summary"),
        })
    }
}

pub(crate) struct Facts {
    own: Vec<File>,
    /// None when the gateway did not say what is quoted.
    quoted: Option<Vec<File>>,
}

/// Reads what stands beside the segments and gives them the names and the quote. A message that arrives again keeps
/// the quote it was stored with.
pub(crate) fn take(params: &Value, segments: &mut Value, again: bool) -> Facts {
    let own: Vec<File> = params["files"]
        .as_array()
        .into_iter()
        .flatten()
        .take(256)
        .filter_map(|file| File::of(file, "segment"))
        .collect();
    for file in &own {
        if let Some(name) = &file.name
            && let Some(segment) = usize::try_from(file.at)
                .ok()
                .and_then(|at| segments.get_mut(at))
            && segment["type"] == "media"
        {
            segment["name"] = json!(name);
        }
    }
    let quote = &params["quoted"];
    if !quote.is_object() || again {
        return Facts { own, quoted: None };
    }
    let media: Vec<&Value> = quote["media"]
        .as_array()
        .into_iter()
        .flatten()
        .take(16)
        .filter(|item| {
            matches!(
                item["kind"].as_str(),
                Some("image" | "video" | "file" | "record" | "audio")
            ) && item["slot"].as_u64().is_some()
                && item["reference"]
                    .as_str()
                    .is_some_and(|s| !s.is_empty() && s.len() <= 1024)
        })
        .collect();
    let text: String = quote["text"]
        .as_str()
        .unwrap_or_default()
        .chars()
        .take(8000)
        .collect();
    if (!text.is_empty() || !media.is_empty())
        && let Some(reply) = segments
            .as_array_mut()
            .into_iter()
            .flatten()
            .find(|segment| segment["type"] == "reply")
    {
        let mut said = json!({"text":text,"media":media.iter().map(|item| json!({
            "slot":item["slot"],"kind":item["kind"],"reference":item["reference"]})).collect::<Vec<_>>()});
        if let Some(author) = quote["author"].as_str() {
            said["author"] = json!(author);
        }
        reply["snapshot"] = said;
    }
    Facts {
        own,
        quoted: Some(
            media
                .into_iter()
                .filter_map(|item| File::of(item, "slot"))
                .collect(),
        ),
    }
}

impl Facts {
    /// Whether the gateway said what is quoted, attachments or none.
    pub(crate) fn quotes(&self) -> bool {
        self.quoted.is_some()
    }

    /// Keeps them with the attachments this event brought.
    pub(crate) async fn record(&self, conn: &mut SqliteConnection, event: i64) -> Result<()> {
        let quoted = self.quoted.as_deref().unwrap_or_default();
        for (files, own) in [(self.own.as_slice(), true), (quoted, false)] {
            for file in files {
                sqlx::query(
                    "INSERT OR IGNORE INTO media_facts(event,slot,name,mime,size,sticker,summary)
                     SELECT s.event,s.slot,?1,?2,?3,?4,?5 FROM media_sources s JOIN events e ON e.id=s.event
                     WHERE s.event=?6 AND s.state!='erased'
                      AND s.segment=?7+CASE WHEN ?8 THEN 0 ELSE json_array_length(e.envelope,'$.segments') END",
                )
                .bind(file.name.as_deref().filter(|_| !own))
                .bind(&file.mime)
                .bind(file.size)
                .bind(file.sticker)
                .bind(file.summary.as_deref().filter(|_| !own))
                .bind(event)
                .bind(file.at)
                .bind(own)
                .execute(&mut *conn)
                .await?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::take;
    use serde_json::json;

    #[test]
    fn names_and_a_quote_go_into_the_segments_and_a_known_message_keeps_its_own() {
        let said = json!({
            "files":[{"segment":1,"name":"a.csv","mime_type":"text/csv","file_size":23,"is_sticker":false},
                     {"segment":0,"name":"not a file"},{"segment":9,"name":"nowhere"}],
            "quoted":{"text":"earlier","author":"42","media":[
                {"slot":0,"kind":"file","reference":"b","name":"b.txt"},{"slot":1,"kind":"card","reference":"c"}]}});
        let plain = json!([{"type":"text","text":"x"},{"type":"media","kind":"file","reference":"a"},
            {"type":"reply","native_id":"1:2"}]);
        let mut segments = plain.clone();
        let facts = take(&said, &mut segments, false);
        assert!(facts.quotes());
        let mut told = plain.clone();
        told[1]["name"] = json!("a.csv");
        let mut again = told.clone();
        told[2]["snapshot"] = json!({"text":"earlier","author":"42","media":[{"slot":0,"kind":"file","reference":"b"}]});
        assert_eq!(segments, told);
        let mut segments = plain.clone();
        assert!(!take(&said, &mut segments, true).quotes());
        assert_eq!(segments, again.take());
        let mut segments = plain.clone();
        assert!(!take(&json!({}), &mut segments, false).quotes());
        assert_eq!(segments, plain);
    }
}
