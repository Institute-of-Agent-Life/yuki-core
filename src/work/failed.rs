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

/// Whether nothing but the run `exec` itself stops its Work: nobody has cancelled, paused or ended it.
pub(crate) async fn stands(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM executions x JOIN work_runs r ON r.execution=x.id JOIN work_nodes w ON w.id=r.work
          WHERE x.id=? AND x.state IN('pending','running') AND NOT x.cancelled AND w.status IN('active','queued','need_input')
           AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=w.id))",
    )
    .bind(exec)
    .fetch_one(conn)
    .await?)
}

/// The Work of `exec` goes on in a new run that reads its sources as they are now (oracle
/// `work_journal_source_changed`, which is retryable): after 2, 10 and then 30 seconds while they keep changing.
pub(crate) async fn changed(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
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
    renew(conn, exec, &work, &format!("source:{exec}"), &due).await
}

/// Lets `work` go on in a new run from `due` on, whose first request is made anew and may take any profile
/// of the route. `occurrence` says once what it follows. What was said to `exec` meanwhile is said to that run.
pub(crate) async fn renew(
    conn: &mut SqliteConnection,
    exec: &str,
    work: &str,
    occurrence: &str,
    due: &crate::model::retry::Due,
) -> Result<()> {
    let run = tree::wake(conn, work, exec, occurrence).await?;
    sqlx::query("UPDATE main_inputs SET execution=? WHERE execution=? AND NOT consumed")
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
