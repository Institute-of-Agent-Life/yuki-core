//! A Work that waits only sees what is said to Yuki or answered by somebody she asked: the message keeps its own
//! turn. What the wait signal tells about it is read when the signal is read, so a Work is never told of a state
//! that has passed (upstream `WorkQueries.handling` and `WorkControl.take_inputs`).
use crate::Result;
use serde_json::{Value, json};
use sqlx::SqliteConnection;

/// How the hit of a term names a message that keeps its own turn.
pub(super) const DIRECT: &str = "direct:";
pub(super) const ASKED: &str = "asked:";
const UNREADABLE: &str = "原事件正文不可读";

pub(super) fn only_seen(hit: &str) -> bool {
    hit.starts_with(DIRECT) || hit.starts_with(ASKED)
}

/// The wait signal as the run reads it now.
pub(super) async fn signal(
    conn: &mut SqliteConnection,
    observer: &str,
    exec: &str,
    body: String,
) -> Result<String> {
    let mut signal: Value = serde_json::from_str(&body)?;
    let (mut requests, mut answers) = (Vec::<i64>::new(), Vec::<i64>::new());
    for term in signal["conditions"].as_array().into_iter().flatten() {
        let hit = term["hit"].as_str().unwrap_or_default();
        for (kind, found) in [(DIRECT, &mut requests), (ASKED, &mut answers)] {
            if let Some(event) = hit.strip_prefix(kind) {
                let event = event.parse::<i64>()?;
                if !found.contains(&event) {
                    found.push(event);
                }
            }
        }
    }
    if requests.is_empty() && answers.is_empty() {
        return Ok(body);
    }
    if !requests.is_empty() {
        let mut items = Vec::new();
        for event in requests {
            let mut item = json!({"event_id":event});
            if !visible(conn, exec, event).await? {
                item["text"] = json!(words(conn, exec, event).await?.0);
            }
            let handled = handlers(conn, observer, exec, event).await?;
            item["handling"] = if handled.is_empty() {
                json!("由它自己的对话处理，尚未登记任务")
            } else {
                json!(handled)
            };
            items.push(item);
        }
        signal["requests"] = json!(items);
        signal["observation"] = json!(
            "requests 是对方直接发来的消息，由 handling 所列的工作处理，不要重复执行或答复，细节用 get_tasks(id=work_id) 查。它正是你在等的内容时，按它继续你自己的工作。"
        );
    }
    if !answers.is_empty() {
        let mut said = json!({});
        for event in answers {
            let (text, from) = words(conn, exec, event).await?;
            said[event.to_string()] = json!({"text":text,"from":from});
        }
        signal["answers"] = said;
        signal["observation"] = json!(
            "answers 是被问到的人对你原问题的回答，据此继续你的工作。那条消息在它自己的对话里另行处理，不要重复答复。"
        );
    }
    Ok(signal.to_string())
}

/// Whether the run's conversation already shows this message.
async fn visible(conn: &mut SqliteConnection, exec: &str, event: i64) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=?2) AND (
          EXISTS(SELECT 1 FROM main_inputs WHERE execution=?1 AND event=?2)
          OR EXISTS(SELECT 1 FROM exec_public_tails WHERE execution=?1 AND message IS NOT NULL
            AND ?2 BETWEEN first_event AND last_event)
          OR EXISTS(SELECT 1 FROM compact_view_items v JOIN history_items h ON h.id=v.item
            WHERE v.execution=?1 AND v.message IS NOT NULL AND h.source_event=?2))",
    )
    .bind(exec)
    .bind(event)
    .fetch_one(conn)
    .await?)
}

/// What the message says and who said it, while its conversation still holds it.
async fn words(
    conn: &mut SqliteConnection,
    exec: &str,
    event: i64,
) -> Result<(String, Option<String>)> {
    let envelope: Option<String> = sqlx::query_scalar(
        "SELECT envelope FROM events WHERE id=?1
         AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=?1)",
    )
    .bind(event)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(envelope) = envelope else {
        return Ok((UNREADABLE.into(), None));
    };
    // Withdrawing the message later reaches this run too.
    depend(conn, exec, event).await?;
    let frame: Value = serde_json::from_str(&envelope)?;
    let from = ["card", "nickname"]
        .iter()
        .find_map(|name| {
            frame["sender"][name]
                .as_str()
                .filter(|s| !s.trim().is_empty())
        })
        .map(str::to_owned);
    let text = crate::context::event::shown_text(conn, event, &envelope).await?;
    Ok((text, from))
}

async fn depend(conn: &mut SqliteConnection, exec: &str, event: i64) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
        .bind(exec)
        .bind(event)
        .execute(conn)
        .await?;
    Ok(())
}

/// The Works that took the message, but the one that looks: the one opened for it, the one whose turn read it, or
/// the one it was handed to. In a group the steps of another person's Work are not told.
const HANDLERS: &str = "WITH handed AS(
  SELECT m.work FROM work_mail m JOIN work_wait_mail l ON l.mail=m.id
  WHERE l.source_event=?2 AND m.kind='instruction' AND m.source_key='resume:'||m.work||':'||?2),
 opened AS(SELECT work FROM work_accept_sources WHERE event=?2),
 took AS(SELECT work FROM handed UNION SELECT work FROM opened WHERE NOT EXISTS(SELECT 1 FROM handed)
  UNION SELECT r.work FROM main_inputs i JOIN work_runs r ON r.execution=i.execution
   WHERE i.event=?2 AND NOT EXISTS(SELECT 1 FROM handed) AND NOT EXISTS(SELECT 1 FROM opened))
 SELECT w.id,w.goal,w.owner_execution,
  CASE WHEN w.status IN('completed','cancelled','failed') THEN w.status
   WHEN EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=w.id) THEN 'suspended'
   WHEN w.status='need_input' THEN 'waiting_user'
   WHEN w.status='active' AND EXISTS(SELECT 1 FROM work_waits a WHERE a.work=w.id AND a.state IN('armed','proposed'))
    THEN 'waiting_external'
   WHEN w.status='active' THEN 'running' ELSE w.status END,
  d.scope='private' OR coalesce(p.current_root,p.id)=coalesce(q.current_root,q.id)
 FROM took JOIN work_nodes w ON w.id=took.work JOIN work_nodes me ON me.id=?1 JOIN entries d ON d.id=me.entry
 JOIN main_turns t ON t.execution=w.owner_execution JOIN main_turns mine ON mine.execution=me.owner_execution
 LEFT JOIN persons p ON p.id=w.principal LEFT JOIN persons q ON q.id=me.principal
 WHERE w.id<>me.id AND w.entry=me.entry AND t.window=mine.window AND w.goal IS NOT NULL ORDER BY w.rowid";

async fn handlers(
    conn: &mut SqliteConnection,
    observer: &str,
    exec: &str,
    event: i64,
) -> Result<Vec<Value>> {
    let rows: Vec<(String, String, String, String, Option<bool>)> = sqlx::query_as(HANDLERS)
        .bind(observer)
        .bind(event)
        .fetch_all(&mut *conn)
        .await?;
    let mut found = Vec::new();
    for (work, goal, owner, state, readable) in rows {
        let mut item = json!({"work_id":work,"state":state});
        if !goal.is_empty() {
            // What is quoted here came from that request, so this run goes with it when it is erased.
            sqlx::query(
                "INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events
                 WHERE id IN(SELECT source FROM executions WHERE id=?2
                 UNION SELECT event FROM main_dependencies WHERE execution=?2)",
            )
            .bind(exec)
            .bind(&owner)
            .execute(&mut *conn)
            .await?;
            item["goal"] = json!(super::unnamed::excerpt(&goal));
        }
        if readable == Some(true) {
            item["recent_steps"] = super::unnamed::steps(conn, &work).await?;
        }
        found.push(item);
    }
    Ok(found)
}
