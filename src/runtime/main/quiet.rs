//! Turns that give way to people: an open group's answer nobody asked for waits until the group is
//! quiet, and a turn Yuki began herself ends when somebody speaks.
use crate::Result;
use sqlx::SqliteConnection;

/// Whether execution x has done something that cannot be taken back.
pub(super) const CROSSED: &str = "(EXISTS(SELECT 1 FROM operations WHERE namespace=x.id AND state!='intent') OR EXISTS(SELECT 1 FROM model_requests r JOIN activations a ON a.id=r.activation JOIN model_attempts p ON p.logical=r.id WHERE a.execution=x.id AND r.native_tools))";

/// A new message of this conversation: end her own turns there that have not acted yet.
pub(crate) async fn interrupt(conn: &mut SqliteConnection, entry: &str) -> Result<()> {
    if !crate::settings::stored::of_entry(conn, entry)
        .await?
        .conversation
        .interrupts
    {
        return Ok(());
    }
    // Her turn has its Work from the start; one that has not acted ends with it.
    let ended = format!(
        "SELECT x.id FROM main_turns t JOIN executions x ON x.id=t.execution
          WHERE t.conversation=? AND x.state IN('pending','running') AND NOT x.cancelled
            AND (x.origin LIKE 'participation:%' OR x.origin LIKE 'wakeup:%') AND NOT {CROSSED}"
    );
    let ended: Vec<String> = sqlx::query_scalar(&ended)
        .bind(entry)
        .fetch_all(&mut *conn)
        .await?;
    for turn in ended {
        sqlx::query("UPDATE executions SET cancelled=1,state='held' WHERE id=?")
            .bind(&turn)
            .execute(&mut *conn)
            .await?;
        sqlx::query(
            "UPDATE work_nodes SET status='cancelled' WHERE owner_execution=?
              AND status NOT IN('completed','failed','cancelled')",
        )
        .bind(&turn)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// The group's newest message speaks for its talk: another person's waiting turn is not answered.
pub(super) async fn supersede(conn: &mut SqliteConnection, entry: &str, actor: &str) -> Result<()> {
    sqlx::query(
        "UPDATE executions SET cancelled=1,state='held' WHERE state='pending' AND NOT cancelled AND original_actor!=?2
           AND id IN(SELECT q.execution FROM main_quiet_turns q JOIN main_turns t ON t.execution=q.execution WHERE t.conversation=?1)",
    )
    .bind(entry)
    .bind(actor)
    .execute(conn)
    .await?;
    Ok(())
}

/// Whether a message later than `event` already waits for the group to be quiet.
pub(super) async fn passed(conn: &mut SqliteConnection, entry: &str, event: i64) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM main_quiet_turns q JOIN main_turns t ON t.execution=q.execution
          JOIN executions x ON x.id=q.execution JOIN main_inputs i ON i.execution=x.id
          WHERE t.conversation=? AND x.state='pending' AND NOT x.cancelled AND i.event>?)",
    )
    .bind(entry)
    .bind(event)
    .fetch_one(conn)
    .await?)
}

/// Start or restart the turn's wait. `fresh` is a turn this message opened; a message said to the
/// Bot makes the turn an ordinary one.
pub(super) async fn wait(
    conn: &mut SqliteConnection,
    turn: &str,
    fresh: bool,
    asked: bool,
    quiet_until: i64,
    merge_until: i64,
) -> Result<()> {
    if fresh && !asked {
        sqlx::query("INSERT INTO main_quiet_turns(execution) VALUES(?)")
            .bind(turn)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query(
        "UPDATE main_turns SET ready_after=? WHERE execution=?
          AND EXISTS(SELECT 1 FROM main_quiet_turns q WHERE q.execution=main_turns.execution)",
    )
    .bind(if asked { merge_until } else { quiet_until })
    .bind(turn)
    .execute(&mut *conn)
    .await?;
    if asked {
        sqlx::query("DELETE FROM main_quiet_turns WHERE execution=?")
            .bind(turn)
            .execute(conn)
            .await?;
    }
    Ok(())
}
