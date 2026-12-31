//! A Work whose model request ended for good fails with the oracle's reason (`work_supervisor`), and one whose
//! route may still answer goes on in a new run.
use super::{bound, delegation, tree};
use crate::Result;
use sqlx::SqliteConnection;

/// Ends the Work of `exec` as failed. What it started here stops with it; an Agent on another computer goes
/// on, for Yuki's own failure is nobody's decision to stop that.
pub(crate) async fn fail(conn: &mut SqliteConnection, exec: &str, reason: &str) -> Result<()> {
    let Some(work) = bound(conn, exec).await? else {
        return Ok(());
    };
    let below: Vec<String> = sqlx::query_scalar(
        "WITH RECURSIVE branch(id,depth) AS(SELECT ?,0 UNION ALL SELECT w.id,b.depth+1 FROM work_nodes w JOIN branch b ON w.parent=b.id)
         SELECT b.id FROM branch b JOIN work_nodes w ON w.id=b.id WHERE b.depth>0
         AND w.status NOT IN('completed','failed','cancelled')
         AND NOT EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=b.id) ORDER BY b.depth DESC,b.id",
    )
    .bind(&work)
    .fetch_all(&mut *conn)
    .await?;
    // A run an operator resumed may fail once more, which is another ending.
    let asked: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM model_requests r JOIN activations a ON a.id=r.activation WHERE a.execution=?",
    )
    .bind(exec)
    .fetch_one(&mut *conn)
    .await?;
    let key = format!("failed:{exec}:{asked}");
    for node in &below {
        sqlx::query("UPDATE executions SET cancelled=1,state='held' WHERE id IN(SELECT execution FROM work_runs WHERE work=?) AND state IN('pending','running')")
            .bind(node)
            .execute(&mut *conn)
            .await?;
        let own = format!("{key}:{node}");
        tree::terminal(conn, node, exec, &own, "cancelled", reason).await?;
    }
    tree::terminal(conn, &work, exec, &key, "failed", reason).await?;
    sqlx::query("INSERT INTO work_admin_metadata(work,reason) VALUES(?,?) ON CONFLICT(work) DO UPDATE SET reason=excluded.reason")
        .bind(&work)
        .bind(reason)
        .execute(&mut *conn)
        .await?;
    // Its parent reads that; what the ended turn held above it may commit.
    if !delegation::returned(conn, &work, &key).await? {
        delegation::release_above(conn, &work).await?;
    }
    Ok(())
}

/// What a resume says to a Work that has nothing more to be told. It is no instruction.
pub(crate) const RESUMED: &str = "Resume the original Work";

/// What an explicit resume of `work` says to it (oracle `continue_lost_response`): whose last request may have
/// been taken, and never was asked again, goes on from what it has.
pub(crate) async fn resumed(conn: &mut SqliteConnection, work: &str) -> Result<&'static str> {
    let lost: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_admin_metadata WHERE work=? AND reason=?)",
    )
    .bind(work)
    .bind(crate::model::ended::LOST)
    .fetch_one(conn)
    .await?;
    Ok(if lost {
        "收到明确的恢复要求。上一次模型请求中断，没有拿到回复，也没有重发。从已有材料接着完成原目标。"
    } else {
        RESUMED
    })
}

/// Whether `work` is one of its own: a child would only meet the same refusal again.
pub(crate) async fn root(conn: &mut SqliteConnection, work: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT parent IS NULL FROM work_nodes WHERE id=?")
            .bind(work)
            .fetch_one(conn)
            .await?,
    )
}

/// Whether nothing but the run `exec` itself stops its Work: nobody has cancelled or ended it.
pub(crate) async fn stands(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM executions x JOIN work_runs r ON r.execution=x.id JOIN work_nodes w ON w.id=r.work
          WHERE x.id=? AND x.state IN('pending','running') AND NOT x.cancelled AND w.status IN('active','queued','need_input'))",
    )
    .bind(exec)
    .fetch_one(conn)
    .await?)
}

/// Whether the Work of `exec`, or one above it, is paused. A run that an error stops then ends nothing (oracle: the
/// pause took its lease, and a stale owner commits no state): the resume goes on with it.
pub(crate) async fn paused(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_runs r JOIN work_held h ON h.work=r.work WHERE r.execution=?)",
    )
    .bind(exec)
    .fetch_one(conn)
    .await?)
}

/// What a Work waits for that found the database busy.
pub(crate) const BUSY: &str = "sqlite_busy";

/// The database was busy for `exec`, which changed nothing: its Work waits a moment and goes on where it was.
pub(crate) async fn busy(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
    let Some(work) = bound(conn, exec).await? else {
        return Ok(());
    };
    let before: i64 =
        sqlx::query_scalar("UPDATE main_turns SET busy=busy+1 WHERE execution=? RETURNING busy-1")
            .bind(exec)
            .fetch_one(&mut *conn)
            .await?;
    let wait = [250, 750, 1500][usize::try_from(before)?.min(2)];
    sqlx::query("UPDATE work_nodes SET status='queued' WHERE id=? AND status='active'")
        .bind(work)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE main_turns SET ready_after=max(ready_after,?),diagnostic=? WHERE execution=?",
    )
    .bind(tree::tick()? + wait)
    .bind(BUSY)
    .bind(exec)
    .execute(conn)
    .await?;
    Ok(())
}

/// Whether the Work of `exec` went on without what was erased from under that run (`rebase`).
pub(crate) async fn rebased(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM rebased_runs WHERE execution=?)")
            .bind(exec)
            .fetch_one(conn)
            .await?,
    )
}

/// The Work of `exec`, which had read a message erased since, goes on without it: gives the run that its next one
/// comes from. The message the Work began with has to stand, and is its goal again where the goal was written with
/// the erased one in view. None for a worker, whose own material may hold those words.
async fn rebase(conn: &mut SqliteConnection, exec: &str) -> Result<Option<String>> {
    let began: Option<(String, String, i64, String, bool)> = sqlx::query_as(
        "SELECT w.id,w.owner_execution,e.id,e.envelope,w.goal IS NULL FROM work_runs r JOIN work_nodes w ON w.id=r.work
         JOIN executions o ON o.id=w.owner_execution JOIN events e ON e.id=o.source
         WHERE r.execution=? AND w.parent IS NULL AND NOT EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=w.id)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((work, owner, event, envelope, forgotten)) = began else {
        return Ok(None);
    };
    if forgotten {
        let said = crate::context::event::shown_text(conn, event, &envelope).await?;
        let goal = if said.trim().is_empty() {
            format!("完成请求 event:{event}")
        } else {
            said
        };
        sqlx::query("UPDATE work_nodes SET goal=?,note=NULL WHERE id=?")
            .bind(goal)
            .bind(&work)
            .execute(&mut *conn)
            .await?;
    }
    if crate::privacy::source::execution_erased(conn, &owner, None).await? {
        // The run stays erased, so that a late answer to it is held; what comes after it does not depend on that.
        for statement in [
            "INSERT OR IGNORE INTO rebased_runs(execution) VALUES(?)",
            "INSERT OR IGNORE INTO memory_read_redactions(execution) VALUES(?)",
            "DELETE FROM main_dependencies WHERE execution=? AND event IN(SELECT source FROM invalidated_sources)",
        ] {
            sqlx::query(statement)
                .bind(&owner)
                .execute(&mut *conn)
                .await?;
        }
    }
    sqlx::query("DELETE FROM work_sources WHERE work=? AND event IN(SELECT source FROM invalidated_sources)")
        .bind(&work)
        .execute(conn)
        .await?;
    Ok(Some(owner))
}

/// Ends the Work of a run that an error of the program stopped, or has it go on where only its sources changed
/// (`moved`). A message erased from under the run is such a change, whatever the error says.
pub(crate) async fn stopped(
    conn: &mut SqliteConnection,
    exec: &str,
    reason: &str,
    moved: bool,
) -> Result<()> {
    if crate::privacy::source::execution_erased(conn, exec, None).await? {
        return match rebase(conn, exec).await? {
            Some(owner) => changed(conn, exec, &owner).await,
            None => fail(conn, exec, "runner_failed").await,
        };
    }
    if moved {
        changed(conn, exec, exec).await
    } else {
        fail(conn, exec, reason).await
    }
}

/// The Work of `exec` goes on in a new run that reads its sources as they are now (oracle
/// `work_journal_source_changed`, which is retryable): after 2, 10 and then 30 seconds while they keep changing.
/// `from` is the run it comes from.
async fn changed(conn: &mut SqliteConnection, exec: &str, from: &str) -> Result<()> {
    let Some(work) = bound(conn, exec).await? else {
        return Ok(());
    };
    let runs: Vec<String> = sqlx::query_scalar(
        "SELECT occurrence FROM work_runs WHERE work=? ORDER BY rowid DESC LIMIT 3",
    )
    .bind(&work)
    .fetch_all(&mut *conn)
    .await?;
    let before = runs
        .iter()
        .take_while(|run| run.starts_with("source:"))
        .count();
    let due = crate::model::retry::Due {
        at: tree::tick()? + crate::model::retry::wait_ms(before),
        reason: "work_journal_source_changed",
    };
    renew(conn, (exec, from), &work, &format!("source:{exec}"), &due).await
}

/// Lets `work` go on in a new run from `due` on, whose first request is made anew and may take any profile
/// of the route. `occurrence` says once what it follows. What was said to `exec` meanwhile is said to that run.
pub(crate) async fn renew(
    conn: &mut SqliteConnection,
    (exec, from): (&str, &str),
    work: &str,
    occurrence: &str,
    due: &crate::model::retry::Due,
) -> Result<()> {
    let run = tree::wake(conn, work, from, occurrence).await?;
    sqlx::query("UPDATE main_inputs SET execution=? WHERE execution=? AND NOT consumed AND event NOT IN(SELECT source FROM invalidated_sources)")
        .bind(&run)
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE work_nodes SET status='queued' WHERE id=? AND status='active'")
        .bind(work)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE main_turns SET ready_after=?,diagnostic=? WHERE execution=?")
        .bind(due.at)
        .bind(due.reason)
        .bind(&run)
        .execute(conn)
        .await?;
    Ok(())
}
