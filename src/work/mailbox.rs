use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub async fn put(
    conn: &mut SqliteConnection,
    target: &str,
    exec: &str,
    key: &str,
    kind: &str,
    body: &str,
    reply_to: Option<i64>,
) -> Result<i64> {
    if let Some(parent) = reply_to {
        let actual:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_mail m JOIN work_runs r ON r.execution=? JOIN work_runs sender ON sender.execution=m.origin_execution WHERE m.id=? AND m.kind='question' AND m.body IS NOT NULL AND m.work=r.work AND sender.work=?)").bind(exec).bind(parent).bind(target).fetch_one(&mut *conn).await?;
        if !actual {
            return Err("reply does not reference this private inbox".into());
        }
    }
    if let Some((id,old_kind,old,reply))=sqlx::query_as::<_,(i64,String,Option<String>,Option<i64>)>("SELECT id,kind,body,reply_to FROM work_mail WHERE work=? AND origin_execution=? AND source_key=?")
        .bind(target).bind(exec).bind(key).fetch_optional(&mut *conn).await?{
        if old.as_deref()!=Some(body)||old_kind!=kind||reply!=reply_to{return Err("private message key conflicts with original".into());}return Ok(id)
    }
    Ok(sqlx::query_scalar("INSERT INTO work_mail(work,origin_execution,source_key,kind,body,reply_to) VALUES(?,?,?,?,?,?) RETURNING id")
        .bind(target).bind(exec).bind(key).bind(kind).bind(body).bind(reply_to).fetch_one(conn).await?)
}

/// What the Work has not been sent yet, and the last of it. Reading takes nothing away: a compaction or a hold
/// can still come before the request that carries it, and `sent` marks it where that request is reserved.
/// One request takes 8 KiB of inputs, or one larger input whole; the rest stay unread for the next.
pub async fn unread(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
) -> Result<(Vec<Value>, Option<i64>)> {
    let rows=sqlx::query("SELECT m.* FROM work_mail m WHERE m.work=? AND m.id>coalesce((SELECT watermark FROM work_consumption WHERE work=m.work),0) ORDER BY m.id")
        .bind(work).fetch_all(&mut *conn).await?;
    let mut items = Vec::new();
    let mut watermark = None;
    let mut size = 0;
    for r in rows {
        let id: i64 = r.try_get("id")?;
        let Some(mut body) = r.try_get::<Option<String>, _>("body")? else {
            watermark = Some(id);
            continue;
        };
        let kind: String = r.try_get("kind")?;
        let handed: Option<i64> = sqlx::query_scalar(
            "SELECT m.source_event FROM work_wait_mail m WHERE m.mail=? AND ?='instruction'
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=m.source_event)",
        )
        .bind(id)
        .bind(&kind)
        .fetch_optional(&mut *conn)
        .await?;
        // A message handed over whole comes with its recordings' transcripts and its attachments.
        if let Some(event) = handed
            && r.try_get::<&str, _>("source_key")?.starts_with("resume:")
        {
            body.push_str(&crate::context::event::beside(conn, event).await?);
        }
        if size + body.len() > 8192 && !items.is_empty() {
            break;
        }
        size += body.len();
        watermark = Some(id);
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events WHERE id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=events.id)")
            .bind(exec).bind(r.try_get::<String,_>("origin_execution")?).execute(&mut *conn).await?;
        sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?,m.source_event FROM work_wait_mail m WHERE m.mail=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=m.source_event)").bind(exec).bind(id).execute(&mut *conn).await?;
        // A message handed over by its event says so, and that this Work is where it belongs now.
        let text = match handed {
            Some(event) => {
                format!("[Work input_id={id} event_id={event} 已归入当前任务]\n{body}")
            }
            None if kind == "wait_signal" => {
                super::handling::signal(conn, work, exec, body).await?
            }
            None => body,
        };
        let mut item = json!({"id":id,"kind":kind,"text":text,"reply_to":r.try_get::<Option<i64>,_>("reply_to")?});
        let child = child(conn, work, &kind, &r).await?;
        if let Some((child, status)) = &child {
            if kind == "question" {
                item["message_id"] = json!(id.to_string());
                item["sender_work_id"] = json!(child);
                item["target_work_id"] = json!(work);
            } else {
                item["child_id"] = json!(child);
                item["state"] = json!(status);
            }
        }
        // Beside its question, a worker that stopped for the answer is told as what it is now.
        let waiting = child
            .filter(|(_, status)| kind == "question" && status == "need_input")
            .map(|(child, _)| {
                json!({"kind":"child_state","child_id":child,"state":"waiting_user","text":item["text"]})
            });
        items.push(item);
        items.extend(waiting);
    }
    Ok((items, watermark))
}

/// The worker a question or an end came from, and its state: for an end, only while it is still that end.
async fn child(
    conn: &mut SqliteConnection,
    work: &str,
    kind: &str,
    mail: &sqlx::sqlite::SqliteRow,
) -> Result<Option<(String, String)>> {
    Ok(match kind {
        "question" => sqlx::query_as(
            "SELECT w.id,w.status FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE r.execution=? AND w.parent=?",
        )
        .bind(mail.try_get::<&str, _>("origin_execution")?)
        .bind(work)
        .fetch_optional(conn)
        .await?,
        "child_terminal" => sqlx::query_as(
            "SELECT id,status FROM work_nodes WHERE terminal_operation=? AND parent=? LIMIT 1",
        )
        .bind(mail.try_get::<&str, _>("source_key")?)
        .bind(work)
        .fetch_optional(conn)
        .await?,
        _ => None,
    })
}

/// The Main request `logical` that carries the turn's private input up to here is reserved in this transaction.
pub async fn sent(conn: &mut SqliteConnection, exec: &str, logical: &str, last: i64) -> Result<()> {
    sqlx::query("UPDATE model_requests SET mail_before=coalesce((SELECT c.watermark FROM work_runs r JOIN work_consumption c ON c.work=r.work WHERE r.execution=?),0) WHERE id=?")
        .bind(exec)
        .bind(logical)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO work_consumption SELECT work,? FROM work_runs WHERE execution=? ON CONFLICT(work) DO UPDATE SET watermark=max(watermark,excluded.watermark)")
        .bind(last)
        .bind(exec)
        .execute(conn)
        .await?;
    Ok(())
}
