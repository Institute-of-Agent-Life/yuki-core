//! Self-erasure follows the same writer transaction and owner obligations as
//! administrative erasure. Only a later, independent human text can authorize it.
use crate::{
    Result,
    ingress::admit::{self, Frame, Segment},
    runtime::effects,
};
use serde_json::json;
use sqlx::SqliteConnection;

enum Request {
    Preview,
    Invalid,
    Agree(i64),
}

fn request(frame: &Frame) -> Option<Request> {
    let text: String = frame
        .segments
        .iter()
        .filter_map(|s| match s {
            Segment::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    let mut words = text.split_whitespace();
    if words.next().is_some_and(|w| w.eq_ignore_ascii_case("/ai"))
        && words
            .next()
            .is_some_and(|w| w.eq_ignore_ascii_case("forgetme"))
    {
        return Some(if words.next().is_none() {
            Request::Preview
        } else {
            Request::Invalid
        });
    }
    // A quote, transcription, forward or a tool result cannot provide the number.
    let raw = text
        .trim_matches([' ', '\n', '。', '.', '!', '！'])
        .strip_prefix("确认")?
        .trim_start();
    if raw.is_empty() || raw.len() > 18 || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    if frame
        .text
        .as_deref()
        .is_some_and(|v| v.trim() != text.trim())
        || frame
            .segments
            .iter()
            .any(|s| !matches!(s, Segment::Text { .. } | Segment::Mention { .. }))
    {
        return Some(Request::Invalid);
    }
    Some(Request::Agree(raw.parse().ok()?))
}

/// The number of a message that is only "确认 N".
pub(crate) fn number(frame: &Frame) -> Option<i64> {
    match request(frame) {
        Some(Request::Agree(number)) => Some(number),
        _ => None,
    }
}

pub(crate) async fn route(db: &mut SqliteConnection, event: i64, frame: &Frame) -> Result<bool> {
    let Some(request) = request(frame) else {
        return Ok(false);
    };
    if sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM memory_command_events WHERE event=?)",
    )
    .bind(event)
    .fetch_one(&mut *db)
    .await?
    {
        return Ok(true);
    }
    if matches!(request, Request::Agree(_))
        && !sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM own_erasure_previews)")
            .fetch_one(&mut *db)
            .await?
    {
        return Ok(false);
    }
    let claim = admit::claim(db, event).await?;
    let exec = claim["execution"]
        .as_str()
        .ok_or("missing privacy execution")?;
    let (actor,person,family):(String,String,String)=sqlx::query_as(
        "SELECT p.id,r.id,(SELECT json_group_array(id) FROM (SELECT m.id FROM persons m WHERE coalesce(m.current_root,m.id)=r.id ORDER BY m.id))
         FROM events e JOIN persons p ON p.id=e.raw_actor AND p.enabled
         JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.original_person=p.id AND a.status='active'
         WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)")
        .bind(event).fetch_one(&mut *db).await?;
    let text = match request {
        Request::Invalid => "请单独发送 /ai forgetme 查看删除范围，再另发一条确认消息。".into(),
        Request::Preview => {
            sqlx::query("INSERT INTO own_erasure_previews VALUES(?,?,?)")
                .bind(event)
                .bind(&person)
                .bind(&family)
                .execute(&mut *db)
                .await?;
            format!(
                "将删除你的人物资料、所有关联账号绑定、记忆、群成员关系、可归属的聊天和私聊记录，并停止任务及定时安排。外部副本可能仍存在。若确定删除，请另发一条「确认 {event}」。"
            )
        }
        Request::Agree(number) => {
            let valid:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM own_erasure_previews p WHERE p.event=? AND p.event<? AND p.person=? AND p.family=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=p.event))")
                .bind(number).bind(event).bind(&person).bind(&family).fetch_one(&mut *db).await?;
            if valid {
                // Do not enqueue a new chat event or send against a revoked binding.
                sqlx::query("INSERT INTO memory_command_events VALUES(?,?,'suppressed')")
                    .bind(event)
                    .bind(exec)
                    .execute(&mut *db)
                    .await?;
                sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
                    .bind(exec)
                    .execute(&mut *db)
                    .await?;
                super::forget::apply(db, &format!("self-forget:{number}"), &person).await?;
                return Ok(true);
            }
            "没有等你确认的这一项。".to_owned()
        }
    };
    effects::apply(
        db,
        &effects::Action::Intent {
            execution: exec.into(),
            actor,
            id: format!("memory-reply:{event}"),
            action: effects::Operation::External,
            target: "send".into(),
            payload: json!({"text":text}).to_string(),
            parent: None,
            ordinal: None,
        },
    )
    .await?;
    sqlx::query("INSERT INTO memory_command_events(event,execution) VALUES(?,?)")
        .bind(event)
        .bind(exec)
        .execute(&mut *db)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(exec)
        .execute(db)
        .await?;
    Ok(true)
}
