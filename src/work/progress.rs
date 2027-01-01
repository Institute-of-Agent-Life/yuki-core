//! A worker reports to its parent through durable mail. Reading a page never advances
//! the parent's consumption watermark, and a child's prompt and tool payloads stay private.
use super::tree::{self, Scope};
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(super) enum View<'a> {
    Overview,
    Summary(Option<i64>),
    Messages(Option<i64>, Option<&'a str>),
}

pub(super) async fn read(
    db: &mut SqliteConnection,
    scope: &Scope,
    exec: &str,
    id: &str,
    view: View<'_>,
) -> Result<Value> {
    if !tree::within(db, scope, id).await? {
        return tree::outline(db, id).await;
    }
    let mut detail = tree::detail(db, scope, id).await?;
    detail["id"] = json!(id);
    if detail["goal"] == ""
        && let Some(text) = super::unnamed::shown(db, exec, id).await?
    {
        detail["request"] = json!(text);
    }
    let (limit, cursor) = match view {
        View::Overview => (1, None),
        View::Summary(limit) => (limit.unwrap_or(3), None),
        View::Messages(limit, cursor) => (limit.unwrap_or(8), cursor),
    };
    let limit = limit.clamp(1, 50);
    let before = cursor
        .map(|raw| {
            if !raw.bytes().all(|c| c.is_ascii_digit()) {
                return Err("invalid_work_progress_cursor");
            }
            raw.parse::<i64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or("invalid_work_progress_cursor")
        })
        .transpose()?;
    if !matches!(view, View::Summary(_)) {
        let object = detail.as_object_mut().ok_or("missing work detail")?;
        object.remove("recent_activity");
        object.remove("context_note");
        if object.remove("result").is_some_and(|v| !v.is_null()) && matches!(view, View::Overview) {
            detail["result_ref"] = json!({"get_tasks":{"id":id}});
        }
    }
    let Some(parent) = detail["parent_work_id"].as_str() else {
        return Ok(detail);
    };
    // Only expose the tool name and time, never arguments, keys or results.
    let latest = sqlx::query(
        "SELECT a.occurred_at,CASE WHEN o.action='external' THEN o.target ELSE o.action END AS tool
         FROM work_activities a JOIN executions x ON x.id=a.execution
         JOIN operations o ON o.namespace=a.execution AND o.operation_id=a.ref
         WHERE a.work=? AND a.occurred_at IS NOT NULL
           AND NOT (o.target IS 'message_task' AND o.state='confirmed')
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
               OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id))
         ORDER BY a.occurred_at DESC,a.rowid DESC LIMIT 1",
    )
    .bind(id)
    .fetch_optional(&mut *db)
    .await?;
    // Match both endpoints and the sender's confirmed operation. System notices,
    // inbound replies, erased material and other children in this inbox are excluded.
    let rows = sqlx::query(
        "WITH reports AS (
            SELECT m.id,m.kind,m.body,m.origin_execution,json_extract(o.result,'$.at') AS sent
            FROM work_mail m JOIN work_runs sender ON sender.execution=m.origin_execution
            JOIN operations o ON o.namespace=sender.execution AND o.operation_id=m.source_key
            JOIN executions x ON x.id=sender.execution
            WHERE m.work=?1 AND sender.work=?2 AND m.kind IN('question','message')
              AND m.body IS NOT NULL AND o.target='message_task' AND o.state='confirmed'
              AND json_extract(o.result,'$.message_id')=CAST(m.id AS TEXT)
              AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
                  OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id))
         )
         SELECT * FROM reports WHERE ?3 IS NULL OR id<?3 OR id=(SELECT max(id) FROM reports)
         ORDER BY id DESC LIMIT ?4",
    )
    .bind(parent)
    .bind(id)
    .bind(before)
    .bind(limit + 2)
    .fetch_all(&mut *db)
    .await?;
    let mut called = None;
    if let Some(row) = latest {
        let at: &str = row.try_get("occurred_at")?;
        let tool: &str = row.try_get("tool")?;
        called = Some(chrono::DateTime::parse_from_rfc3339(at)?);
        detail["latest_activity"] = json!({"at":at,"kind":tool});
    }
    let mut messages: Vec<Value> = Vec::new();
    for (pos, row) in rows.iter().enumerate() {
        let mail: i64 = row.try_get("id")?;
        let kind = match row.try_get::<&str, _>("kind")? {
            "question" => "subagent_question",
            _ => "subagent_message",
        };
        let sent: Option<String> = row.try_get("sent")?;
        if pos == 0
            && sent
                .as_deref()
                .map(chrono::DateTime::parse_from_rfc3339)
                .transpose()?
                > called
        {
            detail["latest_activity"] = json!({"at":sent,"kind":kind});
        }
        if before.is_some_and(|n| mail >= n) {
            continue;
        }
        if messages.len() == limit as usize {
            let next = &messages[messages.len() - 1];
            if matches!(view, View::Messages(_, _)) {
                detail["next_cursor"] = next["cursor"].clone();
            } else if matches!(view, View::Summary(_)) {
                detail["more_messages"] =
                    json!({"id":id,"view":"messages","cursor":next["cursor"]});
            }
            break;
        }
        sqlx::query(
            "INSERT OR IGNORE INTO main_dependencies(execution,event)
             SELECT ?1,id FROM events WHERE id IN(SELECT source FROM executions WHERE id=?2
             UNION SELECT event FROM main_dependencies WHERE execution=?2)",
        )
        .bind(exec)
        .bind(row.try_get::<&str, _>("origin_execution")?)
        .execute(&mut *db)
        .await?;
        messages.push(json!({
            "message_id":mail.to_string(),"cursor":mail.to_string(),"at":sent,
            "kind":kind,"text":row.try_get::<String,_>("body")?
        }));
    }
    detail["recent_messages"] = json!(messages);
    Ok(detail)
}
