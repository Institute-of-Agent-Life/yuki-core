//! What a group says while one of its turns runs. Before the turn's next request it reads the new messages, and an
//! ordinary one that waits for its own answer becomes an input of this turn (upstream
//! `services/main_agent_turns.py`, `observation_boundary`).
use crate::{
    Result,
    ingress::{addressed, admit},
};
use sqlx::SqliteConnection;

/// Take the waiting messages of the group into `exec`, if it is about to ask the model again after a batch of calls
/// and has no Work. The turn keeps its own message, person and rights. A message said to the Bot, one this turn has
/// already read as talk, and one whose sender may no longer be answered keep their own turn.
pub(super) async fn join(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
    let turn: Option<(String, i64, i64)> = sqlx::query_as(
        "SELECT t.conversation,t.window,t.rowid FROM main_turns t JOIN executions x ON x.id=t.execution
         JOIN entries d ON d.id=t.conversation AND d.scope='group' AND d.closed_at IS NULL
         JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
         JOIN model_tool_intents last ON last.logical=(SELECT id FROM model_requests WHERE activation='main:'||x.id ORDER BY ordinal DESC LIMIT 1)
         WHERE x.id=? AND x.state='running' AND NOT x.cancelled AND x.source IS NOT NULL AND x.origin IS NULL AND x.work_id IS NULL
          AND NOT EXISTS(SELECT 1 FROM compact_manual WHERE execution=x.id)
         GROUP BY t.execution HAVING count(*)=count(last.paired_receipt)",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((entry, window, place)) = turn else {
        return Ok(());
    };
    if !crate::settings::stored::of_entry(conn, &entry)
        .await?
        .conversation
        .auto_reply
    {
        return Ok(());
    }
    let waiting: Vec<String> = sqlx::query_scalar(
        "SELECT x.id FROM main_turns t JOIN executions x ON x.id=t.execution
         WHERE t.conversation=?1 AND t.window=?2 AND t.rowid>?3 AND x.state='pending' AND NOT x.cancelled
          AND x.source IS NOT NULL AND x.origin IS NULL AND x.work_id IS NULL
          AND NOT EXISTS(SELECT 1 FROM activations WHERE execution=x.id)
          AND NOT EXISTS(SELECT 1 FROM compact_manual WHERE execution=x.id)
          AND NOT EXISTS(SELECT 1 FROM main_inputs i JOIN exec_public_tails o
           ON o.execution=?4 AND o.first_event=i.event AND o.last_event=i.event WHERE i.execution=x.id)
          AND NOT EXISTS(SELECT 1 FROM main_inputs i JOIN history_items h ON h.source_event=i.event
           JOIN compact_view_items v ON v.item=h.id AND v.execution=?4 WHERE i.execution=x.id)
         ORDER BY t.rowid",
    )
    .bind(&entry)
    .bind(window)
    .bind(place)
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    for other in waiting {
        if !ordinary(conn, &other).await? {
            continue;
        }
        for statement in [
            "INSERT OR IGNORE INTO main_dependencies SELECT ?1,event FROM main_dependencies WHERE execution=?2",
            "UPDATE main_inputs SET execution=?1 WHERE execution=?2",
        ] {
            sqlx::query(statement)
                .bind(exec)
                .bind(&other)
                .execute(&mut *conn)
                .await?;
        }
        // It never began: as with a private message that joins, one execution answers both.
        for statement in [
            "DELETE FROM main_dependencies WHERE execution=?",
            "DELETE FROM main_quiet_turns WHERE execution=?",
            "DELETE FROM budget_members WHERE execution=?",
            "DELETE FROM root_tool_budgets WHERE root=?",
            "DELETE FROM root_budgets WHERE root=?",
            "DELETE FROM main_turns WHERE execution=?",
            "DELETE FROM executions WHERE id=?",
        ] {
            sqlx::query(statement)
                .bind(&other)
                .execute(&mut *conn)
                .await?;
        }
    }
    Ok(())
}

/// Whether every message of the turn is open talk that may still be answered.
async fn ordinary(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    let events: Vec<i64> = sqlx::query_scalar("SELECT event FROM main_inputs WHERE execution=?")
        .bind(exec)
        .fetch_all(&mut *conn)
        .await?;
    for event in &events {
        let Ok(proof) = admit::validate_claim(conn, *event).await else {
            return Ok(false);
        };
        let frame: admit::Frame = serde_json::from_value(proof["envelope"].clone())?;
        if addressed::is(conn, &frame).await? {
            return Ok(false);
        }
    }
    Ok(!events.is_empty())
}

/// What was said in the group, to Yuki or not, since the turn's own message and is not in it yet, as (event, line):
/// the messages its history would show it. What came after a stop that has not been carried out is left out. Nothing is
/// marked: the request that carries it may not go out.
pub(super) async fn read(
    conn: &mut SqliteConnection,
    exec: &str,
    zone: &str,
) -> Result<Vec<(i64, String)>> {
    let events: Vec<i64> = sqlx::query_scalar(&format!(
        "SELECT e.id FROM main_turns t JOIN executions x ON x.id=t.execution
         JOIN entries d ON d.id=t.conversation AND d.scope='group'
         JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
         LEFT JOIN work_talk k ON k.execution=x.id
         JOIN events e ON e.entry_id=t.conversation AND e.id>coalesce(x.source,k.after_event)
         JOIN history_items h ON h.source_event=e.id AND h.visible
         WHERE x.id=?1 AND (x.origin IS NULL OR k.execution IS NOT NULL) AND json_extract(e.envelope,'$.kind')='message'
          AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE execution=x.id AND event=e.id)
          AND NOT EXISTS(SELECT 1 FROM exec_public_tails WHERE execution=x.id AND first_event=e.id AND last_event=e.id)
          AND NOT EXISTS(SELECT 1 FROM compact_view_items v WHERE v.execution=x.id AND v.item=h.id)
          AND h.id>coalesce((SELECT j.last_item FROM compact_views c JOIN compact_jobs j ON j.id=c.checkpoint WHERE c.execution=x.id),0)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
          AND NOT EXISTS(SELECT 1 FROM stops_waiting s WHERE s.entry=t.conversation AND s.event<e.id)
          AND NOT {} ORDER BY e.id",
        crate::context::event::command("e.id")
    ))
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    let mut said = Vec::with_capacity(events.len());
    for event in events {
        said.push((event, crate::context::event::line(conn, event, zone).await?));
    }
    Ok(said)
}

/// A Work wakes in a group: what is said there after its first request is new to it. A worker reads no chat.
pub(super) async fn woken(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
    sqlx::query(
        "INSERT OR IGNORE INTO work_talk SELECT x.id,coalesce((SELECT max(id) FROM events),0) FROM executions x
         JOIN work_runs r ON r.execution=x.id AND r.kind='resume' JOIN work_nodes w ON w.id=r.work AND w.parent IS NULL
         JOIN main_turns t ON t.execution=x.id JOIN entries d ON d.id=t.conversation AND d.scope='group'
         WHERE x.id=? AND x.source IS NULL",
    )
    .bind(exec)
    .execute(conn)
    .await?;
    Ok(())
}

/// The request that carries these lines is reserved in this transaction.
pub(super) async fn sent(
    conn: &mut SqliteConnection,
    exec: &str,
    said: &[(i64, String)],
) -> Result<()> {
    for (event, line) in said {
        // The turn acts for nobody by what was not said to Yuki, so it does not depend on it.
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,event_id FROM accepted_sources WHERE event_id=?2")
            .bind(exec)
            .bind(event)
            .execute(&mut *conn)
            .await?;
        sqlx::query("INSERT OR IGNORE INTO exec_public_tails(execution,first_event,last_event,message) VALUES(?1,?2,?2,?3)")
            .bind(exec)
            .bind(event)
            .bind(line)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}
