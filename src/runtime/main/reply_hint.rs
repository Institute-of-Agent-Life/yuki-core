//! The one text that tells a turn its final text reaches nobody and it speaks through `send` (upstream
//! `services/reply_hint.py`). A person's turn, the proactive private turn and the wake of a Work a message began have
//! it last in their runtime context; a schedule, a plugin's turn and a worker have none.
use crate::Result;
use serde_json::{Value, json};
use sqlx::SqliteConnection;

pub(super) fn text(work: bool) -> String {
    let record = if work {
        "聊天记录显示的是已送达的消息，工作材料和回执只有你看得到，都不要模仿续写。"
    } else {
        "上面是聊天记录，显示的是已送达的消息，不要模仿记录续写。"
    };
    format!(
        "{record}你写在最终正文里的话，对方一个字都看不到。想发言就直接调用 send 工具，把原话放进 text，想安静就不调用。"
    )
}
/// `origin` is the kind of what began the turn, none for a message.
pub(super) async fn material(
    conn: &mut SqliteConnection,
    exec: &str,
    origin: Option<&str>,
) -> Result<Option<Value>> {
    let work = match origin {
        None => false,
        Some("work")
            if sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT 1 FROM work_runs r JOIN work_nodes w ON w.id=r.work
                 JOIN executions o ON o.id=w.owner_execution
                 WHERE r.execution=? AND w.parent IS NULL AND o.source IS NOT NULL)",
            )
            .bind(exec)
            .fetch_one(conn)
            .await? =>
        {
            true
        }
        Some(_) => return Ok(None),
    };
    Ok(Some(json!({"reply_hint":text(work)})))
}
