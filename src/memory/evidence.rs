use super::scope::{self, Reader};
use crate::{Result, runtime::effects};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Source {
    Event {
        id: i64,
        quote: String,
    },
    Tool {
        execution: String,
        operation: String,
        quote: String,
    },
    Run {
        execution: String,
        quote: String,
    },
}
pub struct Proof {
    pub kind: &'static str,
    pub key: String,
    pub version: String,
    /// None only for a SELF turn's tool result: Yuki herself, no person, produced it.
    pub author: Option<String>,
    pub entry: String,
    pub event: Option<i64>,
    pub execution: Option<String>,
    pub quote: String,
}

fn texts(value: &Value, strings: &mut Vec<String>) {
    match value {
        Value::String(s) => strings.push(s.clone()),
        Value::Array(items) => {
            for item in items {
                texts(item, strings)
            }
        }
        Value::Object(props) => {
            for item in props.values() {
                texts(item, strings)
            }
        }
        _ => {}
    }
}
/// Preserve existing text evidence versions. Transcript evidence binds the
/// exact original segment as well as its event. A referenced message is not
/// treated as speech authored by the sender of the reply.
pub async fn event_proof(conn: &mut SqliteConnection, id: i64, quote: &str) -> Result<Proof> {
    if quote.trim().is_empty() {
        return Err("empty event quote".into());
    }
    find_quote(conn, id, quote)
        .await?
        .ok_or_else(|| "quote is absent from original event text or transcript".into())
}
/// The proof of a nonempty quote, or None when the event does not hold those words: neither as it is
/// stored, nor as the model reads its mentions, nor in its transcript.
pub(crate) async fn find_quote(
    conn: &mut SqliteConnection,
    id: i64,
    quote: &str,
) -> Result<Option<Proof>> {
    let row=sqlx::query("SELECT e.entry_id,e.raw_actor,e.envelope FROM events e WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)").bind(id).fetch_one(&mut *conn).await?;
    let Some(source) = holding(conn, id, row.try_get("envelope")?, quote).await? else {
        return Ok(None);
    };
    Ok(Some(Proof {
        kind: "event",
        key: id.to_string(),
        version: scope::hash(&source),
        author: Some(row.try_get("raw_actor")?),
        entry: row.try_get("entry_id")?,
        event: Some(id),
        execution: None,
        quote: quote.into(),
    }))
}
async fn speech(conn: &mut SqliteConnection, id: i64) -> Result<Vec<(i64, String)>> {
    Ok(sqlx::query_as(
        "SELECT segment,text FROM history_transcripts WHERE source=? ORDER BY segment",
    )
    .bind(id)
    .fetch_all(conn)
    .await?)
}
/// A message's text with what was heard in it, one below the other.
fn with_speech(text: &str, speech: &[(i64, String)]) -> String {
    std::iter::once(text)
        .chain(speech.iter().map(|(_, s)| s.as_str()))
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("\n")
}
/// What of an event the version of a quote binds; None when the event does not hold those words.
async fn holding(
    conn: &mut SqliteConnection,
    id: i64,
    envelope: &str,
    quote: &str,
) -> Result<Option<Value>> {
    let raw: Value = serde_json::from_str(envelope)?;
    let texts: Vec<&str> = raw["segments"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|s| s["type"] == "text")
        .filter_map(|s| s["text"].as_str())
        .collect();
    let text = texts.join("");
    let source = if raw["text"].as_str().is_some_and(|s| s.contains(quote))
        || text.contains(quote)
        || (raw["text"].is_string()
            && crate::context::event::shown_text(conn, id, envelope)
                .await?
                .contains(quote))
    {
        raw
    } else {
        let speech = speech(conn, id).await?;
        let whole = raw["text"].as_str().unwrap_or(&text);
        if speech.is_empty()
            || !(with_speech(&text, &speech).contains(quote)
                || with_speech(whole, &speech).contains(quote))
        {
            return Ok(None);
        }
        json!([raw, speech])
    };
    Ok(Some(source))
}
/// A character of a message as a Python Yuki read it, and the bytes it stands for in the message as it is
/// stored here; none for what only upstream wrote there.
type Shown = (char, Option<(usize, usize)>);

/// The text of a message stored without one, from its segments. Words on both sides of a mention or a picture are
/// not next to each other.
fn rebuilt(envelope: &Value) -> String {
    let mut text = String::new();
    let mut apart = false;
    for segment in envelope["segments"].as_array().into_iter().flatten() {
        match segment["text"]
            .as_str()
            .filter(|_| segment["type"] == "text")
        {
            Some(part) => {
                if apart && !text.is_empty() {
                    text.push(char::REPLACEMENT_CHARACTER);
                }
                text.push_str(part);
                apart = false;
            }
            None => apart = true,
        }
    }
    text
}

/// The words of a message that a Python Yuki quoted, as they are stored here, or None when the message does not
/// hold them. The whole stored text decides, as it did upstream, and never the text segments alone. Upstream took
/// a quotation from the text with what was heard in it under a heading, or from the same with Yuki's own mention
/// under her character's name, and mostly kept it on one line. What this answers is a quote `find_quote` finds.
pub(crate) async fn quoted_before(
    conn: &mut SqliteConnection,
    id: i64,
    quote: &str,
    character: Option<&str>,
) -> Result<Option<String>> {
    if quote.trim().is_empty() {
        return Ok(None);
    }
    let envelope: String = sqlx::query_scalar("SELECT envelope FROM events WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    let raw: Value = serde_json::from_str(&envelope)?;
    let text = match raw["text"].as_str().filter(|text| !text.is_empty()) {
        Some(text) => text.to_owned(),
        None => rebuilt(&raw),
    };
    let text = text.as_str();
    let speech = speech(conn, id).await?;
    let stored = with_speech(text, &speech);
    if stored.contains(quote) && holding(conn, id, &envelope, quote).await?.is_some() {
        return Ok(Some(quote.into()));
    }
    let mut found = located(&upstream_form(text, &speech, &[], ""), quote);
    if let (None, Some(name)) = (found, character) {
        let own = crate::context::event::own_spans(conn, id, &envelope).await?;
        found = located(&upstream_form(text, &speech, &own, name), quote);
    }
    let Some(words) = found.and_then(|(start, end)| stored.get(start..end)) else {
        return Ok(None);
    };
    Ok(holding(conn, id, &envelope, words)
        .await?
        .map(|_| words.to_owned()))
}
/// Upstream's evidence_content, or its self_mention_evidence when `own` has the character spans of Yuki's own
/// mentions.
fn upstream_form(
    text: &str,
    speech: &[(i64, String)],
    own: &[(usize, usize)],
    name: &str,
) -> Vec<Shown> {
    const HEADING: &str = "\n[当前消息的语音转写（自动识别，可能有误）]\n";
    let chars: Vec<Shown> = text
        .char_indices()
        .map(|(at, c)| (c, Some((at, at + c.len_utf8()))))
        .collect();
    let mut shown = Vec::with_capacity(chars.len());
    let mut last = 0;
    for &(start, end) in own {
        if start < last || start >= end || end > chars.len() {
            continue;
        }
        shown.extend_from_slice(&chars[last..start]);
        let whole = chars[start].1.zip(chars[end - 1].1);
        let whole = whole.map(|((from, _), (_, to))| (from, to));
        shown.extend(std::iter::once('@').chain(name.chars()).map(|c| (c, whole)));
        last = end;
    }
    shown.extend_from_slice(&chars[last..]);
    let mut at = text.len();
    for (_, heard) in speech.iter().filter(|(_, heard)| !heard.is_empty()) {
        shown.extend(HEADING.chars().map(|c| (c, None)));
        // `with_speech` puts a line break before it, unless it is the first.
        at += usize::from(at > 0);
        shown.extend(
            heard
                .char_indices()
                .map(|(n, c)| (c, Some((at + n, at + n + c.len_utf8())))),
        );
        at += heard.len();
    }
    shown
}
/// Where a quotation is in the stored text, whatever the blanks between its words.
fn located(shown: &[Shown], quote: &str) -> Option<(usize, usize)> {
    let blank = |c: char| c.is_whitespace() || c.is_control();
    let wanted: Vec<&str> = quote.split(blank).filter(|word| !word.is_empty()).collect();
    let wanted = wanted.join(" ");
    if wanted.is_empty() {
        return None;
    }
    let mut line = String::new();
    let mut origins = Vec::new();
    for &(c, origin) in shown {
        let c = if blank(c) { ' ' } else { c };
        if c == ' ' && (line.is_empty() || line.ends_with(' ')) {
            continue;
        }
        origins.push((line.len(), origin.filter(|_| c != ' ')));
        line.push(c);
    }
    let from = line.find(&wanted)?;
    let through = from + wanted.len();
    origins
        .into_iter()
        .filter(|(at, _)| (from..through).contains(at))
        .filter_map(|(_, origin)| origin)
        .reduce(|(start, _), (_, end)| (start, end))
}
/// Read retained receipts under a separately installed maintenance scope. Action dispatch
/// continues to use effects::authorize and the live original route.
pub(crate) async fn execution_scope(
    conn: &mut SqliteConnection,
    r: &Reader,
    execution: &str,
    actor: &str,
) -> Result<(Option<String>, String)> {
    if !r.archived_evidence {
        effects::authorize(conn, execution, actor, false).await?;
        // A SELF turn's results are cited only under that SELF origin, and no person wrote them.
        if let Some(home) = crate::history::query::self_home(conn, execution).await? {
            return Ok((None, home));
        }
        let origin = crate::history::query::scope(conn, execution, actor).await?;
        return Ok((Some(origin.subject), origin.home));
    }
    let (subject, entry): (String, String) = sqlx::query_as(
        "SELECT actor,entry FROM maintenance_execution_access WHERE execution=? AND entry=?",
    )
    .bind(execution)
    .bind(&r.base.home)
    .fetch_one(conn)
    .await?;
    if !r.admits_entry(&entry) {
        return Err("original evidence unavailable".into());
    }
    Ok((Some(subject), entry))
}

pub async fn resolve(
    conn: &mut SqliteConnection,
    r: &Reader,
    actor: &str,
    source: &Source,
) -> Result<Proof> {
    let (kind, key, value, author, entry, event, execution, quote) = match source {
        Source::Event { id, quote } => {
            let original = event_proof(conn, *id, quote).await?;
            if !r.admits_entry(&original.entry) {
                return Err("original evidence unavailable".into());
            }
            return Ok(original);
        }
        Source::Tool {
            execution,
            operation,
            quote,
        } => {
            let (author, home) = execution_scope(conn, r, execution, actor).await?;
            let raw: String = if author.is_some() {
                sqlx::query_scalar("SELECT result FROM operations WHERE namespace=? AND operation_id=? AND state='confirmed' AND result IS NOT NULL").bind(execution).bind(operation).fetch_one(&mut *conn).await?
            } else {
                // A SELF turn cites the result as the model was shown it; erasing a source scrubs
                // that copy too.
                sqlx::query_scalar("SELECT i.paired_receipt FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.execution=? AND i.operation_id=? AND o.state='confirmed' AND i.paired_receipt IS NOT NULL").bind(execution).bind(operation).fetch_one(&mut *conn).await?
            };
            (
                "tool",
                json!([execution, operation]).to_string(),
                serde_json::from_str(&raw)?,
                author,
                home,
                None,
                Some(execution.clone()),
                quote,
            )
        }
        Source::Run { execution, quote } => {
            let (author, home) = execution_scope(conn, r, execution, actor).await?;
            let raw:String=sqlx::query_scalar("SELECT t.result FROM main_turns t JOIN executions x ON x.id=t.execution WHERE t.execution=? AND x.state='completed' AND t.result IS NOT NULL").bind(execution).fetch_one(&mut *conn).await?;
            (
                "run",
                execution.clone(),
                serde_json::from_str(&raw)?,
                // Only a person's turn is cited whole; a SELF turn cites its tool results.
                Some(author.ok_or("original evidence unavailable")?),
                home,
                None,
                Some(execution.clone()),
                quote,
            )
        }
    };
    if quote.trim().is_empty() || !r.admits_entry(&entry) {
        return Err("original evidence unavailable".into());
    }
    if kind != "event" {
        let mut text = Vec::new();
        texts(&value, &mut text);
        if !text.iter().any(|t| t.contains(quote)) {
            return Err("quote is absent from original result".into());
        }
    }
    Ok(Proof {
        kind,
        key,
        version: scope::hash(&value),
        author,
        entry,
        event,
        execution,
        quote: quote.clone(),
    })
}
pub async fn attach(conn: &mut SqliteConnection, fact: &str, proof: Proof) -> Result<()> {
    sqlx::query("INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(fact,kind,source_key,source_version,quote) DO NOTHING")
        .bind(fact).bind(proof.kind).bind(proof.key).bind(proof.version).bind(proof.entry).bind(proof.author).bind(proof.execution).bind(proof.event).bind(proof.quote).execute(conn).await?;
    Ok(())
}

/// Evidence version and visible count share the same source checks as the actual detail rows.
pub async fn readable(
    conn: &mut SqliteConnection,
    r: &Reader,
    actor: &str,
    fact: &str,
    only_home: bool,
) -> Result<Vec<Value>> {
    let entries = serde_json::to_string(&r.base.entries)?;
    let rows=sqlx::query("SELECT * FROM memory_evidence WHERE fact=? AND quote IS NOT NULL AND entry IN(SELECT value FROM json_each(?)) AND (NOT ? OR entry=?) ORDER BY id")
        .bind(fact).bind(entries).bind(only_home).bind(&r.base.home).fetch_all(&mut *conn).await?;
    let mut allowed = Vec::new();
    for row in rows {
        let kind: String = row.try_get("kind")?;
        let key: String = row.try_get("source_key")?;
        let quote: String = row.try_get("quote")?;
        let src = match kind.as_str() {
            "event" => Source::Event {
                id: row.try_get("event")?,
                quote,
            },
            "tool" => {
                let (execution, operation) = serde_json::from_str(&key)?;
                Source::Tool {
                    execution,
                    operation,
                    quote,
                }
            }
            "run" => Source::Run {
                execution: key.clone(),
                quote,
            },
            _ => return Err("invalid stored evidence kind".into()),
        };
        let proof = match resolve(conn, r, actor, &src).await {
            Ok(proof) => proof,
            Err(e)
                if e.downcast_ref::<sqlx::Error>()
                    .is_some_and(|e| !matches!(e, sqlx::Error::RowNotFound))
                    || e.downcast_ref::<serde_json::Error>().is_some() =>
            {
                return Err(e);
            }
            Err(_) => continue,
        };
        if proof.version != row.try_get::<String, _>("source_version")? {
            continue;
        }
        let mut item = json!({"id":row.try_get::<i64,_>("id")?,"kind":kind,"key":key,"version":proof.version,"entry":proof.entry,"author":proof.author,"quote":proof.quote});
        if let Some(authority) = row.try_get::<Option<String>, _>("attribution")? {
            item["authority"] = json!(authority);
        }
        if row.try_get::<Option<&str>, _>("relation")? == Some("group_statement") {
            item["relation"] = json!("group_statement");
        }
        allowed.push(item);
    }
    Ok(allowed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_quotation_is_found_in_every_form_upstream_read() {
        let text = "[提及Agent] 记住我\n喜欢  橘子";
        let speech = [(0, "也喜欢 柚子".to_owned()), (1, "还有茶".to_owned())];
        let stored = with_speech(text, &speech);
        let found = |own: &[(usize, usize)], quote: &str| {
            located(&upstream_form(text, &speech, own, "Mio"), quote)
                .map(|(start, end)| &stored[start..end])
        };
        assert_eq!(found(&[], "记住我 喜欢 橘子"), Some("记住我\n喜欢  橘子"));
        assert_eq!(found(&[(0, 9)], "@Mio 记住我"), Some("[提及Agent] 记住我"));
        assert_eq!(found(&[], "@Mio 记住我"), None);
        let heading = "[当前消息的语音转写（自动识别，可能有误）]";
        assert_eq!(
            found(&[], &format!("橘子 {heading} 也喜欢 柚子 {heading} 还有茶")),
            Some("橘子\n也喜欢 柚子\n还有茶")
        );
        assert_eq!(found(&[], heading), None);
        assert_eq!(found(&[], "不喜欢橘子"), None);
        assert_eq!(found(&[], " \n"), None);
    }

    #[test]
    fn words_around_a_mention_are_not_one_quotation() {
        let message = json!({"segments":[{"type":"text","text":"甲"},{"type":"mention","label":"丙"},
            {"type":"text","text":"乙"},{"type":"text","text":"丁"}]});
        let text = rebuilt(&message);
        let found = |quote: &str| located(&upstream_form(&text, &[], &[], ""), quote).is_some();
        assert!(!found("甲乙"));
        assert!(found("乙丁"));
        assert_eq!(rebuilt(&json!({"segments":[{"type":"media"}]})), "");
    }

    #[test]
    fn a_message_that_is_only_heard_is_quoted_from_its_first_word() {
        let speech = [(0, "柚子".to_owned())];
        let shown = upstream_form("", &speech, &[], "");
        let quote = "[当前消息的语音转写（自动识别，可能有误）] 柚子";
        assert_eq!(located(&shown, quote), Some((0, "柚子".len())));
        assert_eq!(with_speech("", &speech), "柚子");
    }
}
