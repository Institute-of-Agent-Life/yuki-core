use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::time::{SystemTime, UNIX_EPOCH};

pub fn now() -> Result<i64> {
    Ok(i64::try_from(
        SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs(),
    )?)
}
/// One set_short_note call: a slot and the text it now holds.
pub struct Note {
    pub slot: i64,
    pub text: String,
}
pub async fn update(
    conn: &mut SqliteConnection,
    exec: &str,
    note: &Note,
    now: i64,
) -> Result<Value> {
    let slot = Some(note.slot)
        .filter(|s| (1..=3).contains(s))
        .ok_or("invalid short-state slot")?;
    let text = Some(note.text.as_str())
        .filter(|s| s.chars().count() <= 300)
        .ok_or("invalid short-state text")?
        .trim();
    sqlx::query("UPDATE short_state SET text='' WHERE expires<=?")
        .bind(now)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO short_state VALUES(?,?,1,?,?) ON CONFLICT(slot) DO UPDATE SET text=excluded.text,revision=revision+1,expires=excluded.expires,execution=excluded.execution")
        .bind(slot).bind(text).bind(now.checked_add(86400).ok_or("expiry overflow")?).bind(exec).execute(conn).await?;
    Ok(json!({"slot":slot,"text":text}))
}
pub async fn live(conn: &mut SqliteConnection, exec: &str, now: i64) -> Result<Vec<Value>> {
    let rows=sqlx::query("SELECT slot,text,revision,expires,execution FROM short_state WHERE text<>'' AND expires>? ORDER BY slot").bind(now).fetch_all(&mut *conn).await?;
    let mut items = Vec::new();
    for row in rows {
        // These three slots are shared transient data. Bind any source propagated into a new request.
        let origin: String = row.try_get("execution")?;
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events WHERE id IN (SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=events.id)").bind(exec).bind(origin).execute(&mut *conn).await?;
        items.push(json!({"slot":row.try_get::<i64,_>("slot")?,"text":row.try_get::<String,_>("text")?,"revision":row.try_get::<i64,_>("revision")?,"expires_at":row.try_get::<i64,_>("expires")?}));
    }
    Ok(items)
}
