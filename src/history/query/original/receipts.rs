use super::{Request, Result, Scope, reach, strip};
use crate::runtime::effects;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeSet;

fn take_rows(result: &mut Value) -> Vec<Value> {
    let mut rows = vec![];
    for field in ["events", "context"] {
        for row in result[field].as_array_mut().into_iter().flatten() {
            rows.push(row.clone());
            *row = row["event_id"].clone();
        }
    }
    if let Some(anchor) = result.get_mut("receipt_anchor")
        && let Some(row) = anchor.get_mut("event")
    {
        rows.push(row.clone());
        *row = row["event_id"].clone();
    }
    rows
}
pub(crate) async fn anchor(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    key: &str,
    args: &str,
    result: &Value,
) -> Result<Value> {
    let s = reach(db, exec, actor).await?;
    if let Some(old) = sqlx::query_scalar::<_, String>(
        "SELECT args FROM history_public_anchors WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(key)
    .fetch_optional(&mut *db)
    .await?
    {
        if old != args {
            return Err("original history operation argument conflict".into());
        }
        return Ok(json!({"operation":key}));
    }
    if let Some(old) = sqlx::query(
        "SELECT action,target,payload,state FROM operations WHERE namespace=? AND operation_id=?",
    )
    .bind(exec)
    .bind(key)
    .fetch_optional(&mut *db)
    .await?
    {
        // A model call is read_chat in contract-41 shape; an operator query records its own request.
        let parsed = match old.get::<&str, _>("target") {
            "read_chat" => match crate::tools::lower::stored("read_chat", old.get("payload"))? {
                crate::tools::lower::Request::Chat(q) => q,
                _ => return Err("history receipt conflicts with original operation".into()),
            },
            _ => Request::parse(old.get("payload"))?,
        };
        if old.get::<&str, _>("action") != "external"
            || !matches!(
                old.get::<&str, _>("target"),
                "read_chat" | "query_chat_history"
            )
            || old.get::<&str, _>("state") != "intent"
            || serde_json::to_string(&parsed)? != args
        {
            return Err("history receipt conflicts with original operation".into());
        }
    } else {
        effects::apply(
            db,
            &effects::Action::Intent {
                execution: exec.into(),
                id: key.into(),
                actor: actor.into(),
                action: effects::Operation::External,
                target: "query_chat_history".into(),
                payload: args.into(),
                parent: None,
                ordinal: None,
            },
        )
        .await?;
    }
    let mut blueprint = result.clone();
    let selected = take_rows(&mut blueprint);
    strip(&mut blueprint);
    sqlx::query("INSERT INTO history_public_anchors VALUES(?,?,?,?)")
        .bind(exec)
        .bind(key)
        .bind(args)
        .bind(blueprint.to_string())
        .execute(&mut *db)
        .await?;
    let allowed = serde_json::to_string(&s.entries)?;
    let mut seen = BTreeSet::new();
    for mut row in selected {
        let event = row["event_id"].as_i64().ok_or("missing canonical event")?;
        if !seen.insert(event) {
            continue;
        }
        let item = row["_item"]
            .as_i64()
            .ok_or("missing original history slot")?;
        let visible:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM history_public_events WHERE event=? AND item=? AND entry IN(SELECT value FROM json_each(?)))").bind(event).bind(item).bind(&allowed).fetch_one(&mut *db).await?;
        strip(&mut row);
        sqlx::query("INSERT INTO history_public_rows VALUES(?,?,?,?,?)")
            .bind(exec)
            .bind(key)
            .bind(event)
            .bind(item)
            .bind(visible.then(|| row.to_string()))
            .execute(&mut *db)
            .await?;
    }
    // Bodies live only in scrubbed per-source rows, never in the generic effect receipt.
    let receipt = json!({"operation":key,"events":seen});
    sqlx::query("UPDATE operations SET state='confirmed',result=? WHERE namespace=? AND operation_id=? AND state='intent'").bind(receipt.to_string()).bind(exec).bind(key).execute(&mut *db).await?;
    Ok(receipt)
}

async fn row(
    db: &mut SqliteConnection,
    exec: &str,
    key: &str,
    event: i64,
    allowed: &str,
) -> Result<Value> {
    let body:Option<String>=sqlx::query_scalar("SELECT snap.body FROM history_public_rows snap JOIN history_public_events live ON live.item=snap.item AND live.event=snap.event WHERE snap.execution=? AND snap.operation=? AND snap.event=? AND live.entry IN(SELECT value FROM json_each(?))").bind(exec).bind(key).bind(event).bind(allowed).fetch_optional(&mut *db).await?.flatten();
    Ok(match body {
        Some(body) => serde_json::from_str(&body)?,
        None => json!({"id":event,"event_id":event,"status":"missing"}),
    })
}
pub(super) async fn replay(
    db: &mut SqliteConnection,
    exec: &str,
    key: &str,
    args: &str,
    s: &Scope,
) -> Result<Option<Value>> {
    let Some(old) = sqlx::query(
        "SELECT args,blueprint FROM history_public_anchors WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(key)
    .fetch_optional(&mut *db)
    .await?
    else {
        return Ok(None);
    };
    if old.get::<&str, _>("args") != args {
        return Err("original history operation argument conflict".into());
    }
    let mut result: Value = serde_json::from_str(old.get("blueprint"))?;
    let allowed = serde_json::to_string(&s.entries)?;
    let mut visible = BTreeSet::new();
    let mut entries = BTreeSet::new();
    for field in ["events", "context"] {
        for item in result[field].as_array_mut().into_iter().flatten() {
            let id = item.as_i64().ok_or("invalid original event slot")?;
            *item = row(db, exec, key, id, &allowed).await?;
            if let Some(entry) = item["conversation_id"].as_str() {
                visible.insert(id);
                entries.insert(entry.to_owned());
            }
        }
    }
    if let Some(anchor) = result.get_mut("receipt_anchor")
        && let Some(item) = anchor.get_mut("event")
    {
        let id = item.as_i64().ok_or("invalid original receipt slot")?;
        *item = row(db, exec, key, id, &allowed).await?;
        if let Some(entry) = item["conversation_id"].as_str() {
            visible.insert(id);
            entries.insert(entry.to_owned());
        }
    }
    if let Some(fields) = result["matched_fields"].as_object_mut() {
        fields.retain(|id, _| id.parse::<i64>().is_ok_and(|id| visible.contains(&id)));
    }
    if let Some(sources) = result["sources"].as_array_mut() {
        sources.retain(|v| {
            v["conversation_id"]
                .as_str()
                .is_some_and(|id| entries.contains(id) && s.entries.iter().any(|e| e == id))
        });
    }
    if result["conversation_id"]
        .as_str()
        .is_some_and(|id| !s.entries.iter().any(|e| e == id))
    {
        result["conversation_id"] = Value::Null;
        for field in ["platform", "binding_id", "target_id", "generation", "kind"] {
            result.as_object_mut().unwrap().remove(field);
        }
    }
    if let Some(center) = result["center_event_id"].as_i64()
        && !visible.contains(&center)
    {
        result["center_status"] = json!("unavailable");
        result["anchor_status"] = json!("missing");
    }
    if let Some(center) = result["receipt_anchor"]["event_id"].as_i64()
        && !visible.contains(&center)
    {
        result["receipt_anchor"]["status"] = json!("missing");
        result["anchor_status"] = json!("missing");
    }
    super::forwards::lift(&mut result);
    Ok(Some(result))
}
/// Resolve live attachment hints and quoted speech only after selecting visible hits
/// or reopening a receipt. Do not cache another event's speech or a stale file path.
pub(super) async fn live_media(
    db: &mut SqliteConnection,
    result: &mut Value,
    dependency: Option<&str>,
) -> Result<()> {
    for field in ["events", "context"] {
        for row in listed(result, field) {
            let Some(event) = row["event_id"].as_i64() else {
                continue;
            };
            if row["attachments"]
                .as_array()
                .is_some_and(|items| !items.is_empty())
            {
                let handles = crate::media::handles::display(db, event).await?;
                for attachment in listed(row, "attachments") {
                    if let Some(path) = handles
                        .iter()
                        .find(|h| {
                            h["source_event"] == event
                                && h["segment_index"] == attachment["segment_index"]
                        })
                        .and_then(|h| h.get("sticker_index_candidate"))
                    {
                        attachment["sticker_index_candidate"] = path.clone();
                    }
                }
            }
            let (Some(target), Some(entry)) = (
                row["reply_to_event_id"].as_i64(),
                row["conversation_id"].as_str(),
            ) else {
                continue;
            };
            let speech: Vec<(i64, String)> = sqlx::query_as(
                "SELECT t.segment,t.text FROM event_reply_links l
                 JOIN history_public_events p ON p.source_event=l.target
                 JOIN history_transcripts t ON t.source=l.target
                 WHERE l.event=? AND l.state='linked' AND l.target=? AND p.entry=?
                 ORDER BY t.segment",
            )
            .bind(event)
            .bind(target)
            .bind(entry)
            .fetch_all(&mut *db)
            .await?;
            if speech.is_empty() {
                continue;
            }
            if let Some(exec) = dependency {
                sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                    .bind(exec)
                    .bind(target)
                    .execute(&mut *db)
                    .await?;
            }
            if let Some(parts) = row["asr"].as_array_mut() {
                for (segment, text) in speech {
                    parts.push(json!({"segment_index":segment,"text":text,"source":"reply"}));
                }
            }
        }
    }
    Ok(())
}

pub(crate) async fn material(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    key: &str,
) -> Result<Value> {
    let s = reach(db, exec, actor).await?;
    let args: String = sqlx::query_scalar(
        "SELECT args FROM history_public_anchors WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(key)
    .fetch_one(&mut *db)
    .await?;
    let mut result = replay(db, exec, key, &args, &s)
        .await?
        .ok_or("missing original history receipt")?;
    let allowed = serde_json::to_string(&s.entries)?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,live.event FROM history_public_rows snap JOIN history_public_events live ON live.item=snap.item AND live.event=snap.event WHERE snap.execution=?1 AND snap.operation=?2 AND snap.body IS NOT NULL AND live.entry IN(SELECT value FROM json_each(?3)) UNION SELECT ?1,x.source FROM history_public_rows snap JOIN history_public_events live ON live.item=snap.item AND live.event=snap.event JOIN social_outbound o ON o.id=live.outbound JOIN executions x ON x.id=o.namespace WHERE snap.execution=?1 AND snap.operation=?2 AND snap.body IS NOT NULL AND x.source IS NOT NULL AND live.entry IN(SELECT value FROM json_each(?3)) UNION SELECT ?1,d.event FROM history_public_rows snap JOIN history_public_events live ON live.item=snap.item AND live.event=snap.event JOIN social_outbound o ON o.id=live.outbound JOIN main_dependencies d ON d.execution=o.namespace WHERE snap.execution=?1 AND snap.operation=?2 AND snap.body IS NOT NULL AND live.entry IN(SELECT value FROM json_each(?3))").bind(exec).bind(key).bind(allowed).execute(&mut *db).await?;
    live_media(db, &mut result, Some(exec)).await?;
    Ok(json!({"namespace":exec,"id":key,"state":"confirmed","result":model_view(result)}))
}

/// The rows of one list of a result.
fn listed<'a>(value: &'a mut Value, name: &str) -> impl Iterator<Item = &'a mut Value> + use<'a> {
    value
        .get_mut(name)
        .and_then(Value::as_array_mut)
        .into_iter()
        .flatten()
}
fn renamed(row: &mut Value, names: &[(&str, &str)]) {
    let Some(row) = row.as_object_mut() else {
        return;
    };
    for (old, new) in names {
        if let Some(value) = row.remove(*old) {
            row.insert((*new).to_owned(), value);
        }
    }
}
/// One message as the model reads it. It names its conversation only where the page holds several.
fn model_event(row: &mut Value, several: bool) {
    renamed(
        row,
        &[
            ("sender_display_name", "author_name"),
            ("author_account_id", "account_id"),
            ("reply_to_event_id", "reply_to"),
        ],
    );
    for item in listed(row, "attachments") {
        renamed(item, &[("attachment_index", "attachment")]);
    }
    if let Some(row) = row.as_object_mut() {
        row.retain(|name, value| {
            !value.is_null()
                && !matches!(
                    name.as_str(),
                    "id" | "author_person_id" | "author_presence_id"
                )
                && (several || name != "conversation_id")
        });
    }
}
/// The stored result under the names upstream gives the model (`social/history.py`, `_result` and
/// `chat_event`).
fn model_view(mut result: Value) -> Value {
    let several = listed(&mut result, "sources").count() > 1;
    for part in ["events", "context"] {
        for row in listed(&mut result, part) {
            model_event(row, several);
        }
    }
    for source in listed(&mut result, "sources") {
        renamed(source, &[("conversation_name", "name")]);
        if let Some(source) = source.as_object_mut() {
            source.retain(|_, value| !value.is_null() && value.as_str() != Some(""));
        }
    }
    if let Some(map) = result.as_object_mut() {
        if map
            .remove("center_status")
            .is_some_and(|status| status == "unavailable")
        {
            map.insert("around_status".into(), json!("unavailable"));
        }
        let status = map.remove("anchor_status");
        if let Some(anchor) = map.remove("receipt_anchor") {
            let mut event = anchor["event"].clone();
            model_event(&mut event, several);
            let mut receipt = json!({"operation_id":map.remove("operation_id"),
                "receipt_status":map.remove("receipt_status"),"event_id":map.remove("event_id"),
                "anchor_status":status,"event":event});
            if let Some(receipt) = receipt.as_object_mut() {
                receipt.retain(|_, value| !value.is_null());
            }
            map.insert("receipt".into(), receipt);
        }
    }
    super::forwards::fail(&mut result);
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_model_reads_upstream_names() {
        let row = json!({"id":7,"event_id":7,"sender_display_name":"Alice","author_account_id":"a",
            "reply_to_event_id":3,"conversation_id":"c","attachments":[{"attachment_index":1}]});
        let shown = json!({"event_id":7,"author_name":"Alice","account_id":"a","reply_to":3,
            "attachments":[{"attachment":1}]});
        let view = model_view(json!({"events":[row.clone()],"context":[],
            "sources":[{"conversation_id":"c","conversation_name":"Tea","thread_id":null}],
            "center_status":"available"}));
        assert_eq!(
            view,
            json!({"events":[shown.clone()],"context":[],"sources":[{"conversation_id":"c","name":"Tea"}]})
        );
        let lost = model_view(
            json!({"events":[],"sources":[],"center_status":"unavailable",
            "anchor_status":"unavailable"}),
        );
        assert_eq!(
            lost,
            json!({"events":[],"sources":[],"around_status":"unavailable"})
        );
        let sent = model_view(
            json!({"events":[],"sources":[{"conversation_id":"c"},{"conversation_id":"d"}],"operation_id":"o",
            "receipt_status":"succeeded","event_id":7,"anchor_status":"available",
            "receipt_anchor":{"event_id":7,"status":"available","event":row}}),
        );
        let mut named = shown;
        named["conversation_id"] = json!("c");
        assert_eq!(
            sent["receipt"],
            json!({"operation_id":"o","receipt_status":"succeeded","anchor_status":"available","event_id":7,"event":named})
        );
        assert!(sent.get("receipt_anchor").is_none() && sent.get("event_id").is_none());
    }
}
