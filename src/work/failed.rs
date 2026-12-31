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
    let key = format!("failed:{exec}");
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

/// Whether `work` is one of its own: a child would only meet the same refusal again.
pub(crate) async fn root(conn: &mut SqliteConnection, work: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT parent IS NULL FROM work_nodes WHERE id=?")
            .bind(work)
            .fetch_one(conn)
            .await?,
    )
}

/// Lets `work` go on in a new run from `due` on, whose first request is made anew and may take any profile
/// of the route. What was said to `exec` meanwhile is said to that run.
pub(crate) async fn renew(
    conn: &mut SqliteConnection,
    exec: &str,
    work: &str,
    logical: &str,
    due: &crate::model::retry::Due,
) -> Result<()> {
    let run = tree::wake(conn, work, exec, &format!("chain:{logical}")).await?;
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
