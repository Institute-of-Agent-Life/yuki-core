//! A narrow fallback after a local cancel did not resolve its target. No new
//! read access, no retry, and no operator-provided text enters the target.
use super::{
    Call, Request, control,
    tree::{self, Scope},
};
use crate::{Result, tools::contract::Refusal};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(super) async fn run(
    db: &mut SqliteConnection,
    call: &Call,
    scope: &Scope,
    request: &Request,
) -> Result<Value> {
    match control::run(db, &call.cfg, scope, &call.exec, &call.op, request).await {
        Err(error) if matches!(error.to_string().as_str(), DENIED | "subtask_not_owned") => {
            let Request::Stop {
                id: Some(target),
                cancel: true,
                ..
            } = request
            else {
                return Err(error);
            };
            let attached = scope.work.is_some() || scope.child;
            match transition(db, &call.exec, &call.op, target, attached).await {
                Err(denied) if denied.to_string() == DENIED => Err(error),
                other => other,
            }
        }
        other => other,
    }
}
/// What a superuser's own private turn is told of a Work outside its scope: that it is there and how it stands,
/// which `seen` then holds an abandonment to. Its steps, its note and its messages stay with its own source.
pub(super) async fn overview(
    db: &mut SqliteConnection,
    exec: &str,
    target: &str,
) -> Result<Option<Value>> {
    if !superuser(db, exec).await? || !direct(db, exec).await? {
        return Ok(None);
    }
    let row = sqlx::query(&format!(
        "SELECT parent,entry,goal,{} AS status,revision,
          (SELECT reason FROM work_admin_metadata WHERE work=work_nodes.id) AS reason
         FROM work_nodes JOIN personal_work_revisions r ON r.work=id WHERE id=? AND goal IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM work_sources ws JOIN invalidated_sources i ON i.source=ws.event WHERE ws.work=work_nodes.id)",
        tree::shown()
    ))
    .bind(target)
    .fetch_optional(db)
    .await?;
    row.map(|row| {
        Ok(json!({"id":target,"work_id":target,"parent_work_id":row.try_get::<Option<&str>,_>("parent")?,
            "conversation_id":row.try_get::<&str,_>("entry")?,"goal":row.try_get::<&str,_>("goal")?,
            "status":row.try_get::<&str,_>("status")?,"revision":row.try_get::<i64,_>("revision")?,
            "reason":row.try_get::<Option<&str>,_>("reason")?,
            "progress_available":false,"progress_reason":"original_private_source_not_authorized"}))
    })
    .transpose()
}

use tree::DENIED;
fn denied() -> crate::Error {
    Refusal::new(
        DENIED,
        "id 对应的任务不存在或无权操作；先用 get_tasks 查看。",
    )
    .into()
}
fn refused(code: &str) -> crate::Error {
    let words = match code {
        "superuser_abandon_private_only" => {
            "替别人或 SELF 放弃已失败的任务，只能在你本人的私聊（含 Desktop、ACP）里由你直接要求；也可以用 /ai admin work cancel <id>。"
        }
        "superuser_abandon_direct_only" => {
            "任务执行中不能替别人或 SELF 放弃已失败的任务；请另起一句直接说（在本人私聊、Desktop 或 ACP 里），也可以用 /ai admin work cancel <id>。"
        }
        "superuser_abandon_failed_only" => {
            "只能放弃已失败的任务；它现在不是 failed，先用 get_tasks 查看。"
        }
        _ => "该任务在你查看后状态已变化，操作未执行；先用 get_tasks 重新查看再决定。",
    };
    Refusal::new(code, words).into()
}
/// The status and revision this activation last read of a Work. Only its own receipts say it: a model argument
/// must not assert what the person saw. A change it made itself ends what it had read.
async fn seen(
    db: &mut SqliteConnection,
    exec: &str,
    target: &str,
) -> Result<Option<(Option<String>, i64)>> {
    Ok(sqlx::query_as(r#"SELECT json_extract(item.value,'$.status'),json_extract(item.value,'$.revision')
        FROM operations o JOIN json_each(CASE WHEN json_type(o.result,'$.items')='array'
          THEN json_extract(o.result,'$.items') ELSE json_array(json(o.result)) END) item
        WHERE o.namespace=?1 AND o.target='get_tasks' AND o.action='external' AND o.state='confirmed'
        AND json_extract(item.value,'$.work_id')=?2 AND json_type(item.value,'$.revision')='integer'
        AND NOT EXISTS(SELECT 1 FROM operations own WHERE own.namespace=o.namespace AND own.rowid>o.rowid
          AND own.target='manage_task' AND own.state='confirmed' AND json_extract(own.result,'$.work_id')=?2)
        ORDER BY o.rowid DESC LIMIT 1"#)
        .bind(exec).bind(target).fetch_optional(db).await?)
}
/// A Work read as failed is given up, or resumed, only as it was read.
pub(super) async fn unchanged(db: &mut SqliteConnection, exec: &str, target: &str) -> Result<()> {
    let Some((Some(status), read)) = seen(db, exec, target).await? else {
        return Ok(());
    };
    let moved: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_nodes w JOIN personal_work_revisions r ON r.work=w.id
          WHERE w.id=? AND r.revision!=?)",
    )
    .bind(target)
    .bind(read)
    .fetch_one(db)
    .await?;
    if status == "failed" && moved {
        return Err(refused("version_conflict"));
    }
    Ok(())
}

/// Whether the person this activation speaks for is a superuser now.
async fn superuser(db: &mut SqliteConnection, exec: &str) -> Result<bool> {
    // A schedule speaks for its owner here, only to be told where it may be asked.
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM executions x JOIN persons p ON p.id=coalesce(x.original_actor,
           (SELECT s.owner FROM schedule_occurrences o JOIN schedules s ON s.id=o.schedule WHERE o.execution=x.id)) AND p.enabled
          JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled AND root.admin WHERE x.id=?)",
    )
    .bind(exec)
    .fetch_one(db)
    .await?)
}
/// Whether this activation is that person's own message in their own private chat.
async fn direct(db: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        r#"SELECT EXISTS(
       SELECT 1 FROM executions x JOIN main_turns t ON t.execution=x.id
       JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
       JOIN events e ON e.id=x.source AND e.entry_id=t.conversation AND e.raw_actor=x.original_actor
       JOIN persons p ON p.id=x.original_actor
       JOIN entries c ON c.id=e.entry_id AND c.scope='private' AND c.closed_at IS NULL
       JOIN assignments a ON a.id=c.actor_stage AND a.id=e.actor_stage AND a.kind='person' AND a.status='active'
       JOIN persons peer ON peer.id=a.original_person AND coalesce(peer.current_root,peer.id)=coalesce(p.current_root,p.id)
       WHERE x.id=? AND x.origin IS NULL
         AND x.state IN ('running','pending') AND NOT x.cancelled
         AND json_extract(e.envelope,'$.kind')='message'
         AND NOT EXISTS (SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
    )"#,
    )
    .bind(exec)
    .fetch_one(db)
    .await?)
}
async fn transition(
    db: &mut SqliteConnection,
    exec: &str,
    op: &str,
    target: &str,
    attached: bool,
) -> Result<Value> {
    if !superuser(db, exec).await? {
        return Err(denied());
    }
    // Inside a Work the source is no longer this person's message.
    if attached
        || sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM executions x WHERE x.id=?1 AND (x.work_id IS NOT NULL
              OR EXISTS(SELECT 1 FROM work_runs r WHERE r.execution=x.id)))",
        )
        .bind(exec)
        .fetch_one(&mut *db)
        .await?
    {
        return Err(refused("superuser_abandon_direct_only"));
    }
    // The outer owner transaction has already run effects::authorize with
    // dispatch=true. Resolve the original person, private peer and generation
    // again here, immediately before the mutation.
    if !direct(db, exec).await? {
        return Err(refused("superuser_abandon_private_only"));
    }
    let row=sqlx::query("SELECT w.status,w.parent,r.revision FROM work_nodes w JOIN personal_work_revisions r ON r.work=w.id WHERE w.id=? AND w.goal IS NOT NULL")
        .bind(target).fetch_optional(&mut *db).await?.ok_or_else(denied)?;
    let revision: i64 = row.try_get("revision")?;
    if seen(db, exec, target)
        .await?
        .is_some_and(|(_, read)| read != revision)
    {
        return Err(refused("version_conflict"));
    }
    let status: &str = row.try_get("status")?;
    // A Work an error stopped is held with its run and stays open; it has failed all the same.
    if matches!(status, "active" | "queued")
        && crate::runtime::main::watchdog::stopped(db, target).await?
    {
        control::halt(db, None, exec, op, target, "cancelled", REASON, false).await?;
    } else if status == "failed" {
        sqlx::query("UPDATE work_nodes SET status='cancelled',updated=? WHERE id=?")
            .bind(tree::tick()?)
            .bind(target)
            .execute(&mut *db)
            .await?;
        if let Some(parent) = row.try_get::<Option<&str>, _>("parent")? {
            // The parent learns that it stopped; nothing wakes for it.
            super::mailbox::put(db, parent, exec, op, "child_terminal", REASON, None).await?;
        }
    } else {
        return Err(refused("superuser_abandon_failed_only"));
    }
    sqlx::query(
        "INSERT INTO work_admin_metadata(work,reason) VALUES(?,?)
        ON CONFLICT(work) DO UPDATE SET reason=excluded.reason",
    )
    .bind(target)
    .bind(REASON)
    .execute(db)
    .await?;
    Ok(json!({"work_id":target,"id":target,"status":"cancelled"}))
}
const REASON: &str = "superuser_abandoned";

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;
    #[tokio::test]
    async fn abandonment_requires_current_authority_and_a_direct_private_main() -> Result<()> {
        let mut db = SqliteConnection::connect("sqlite::memory:").await?;
        sqlx::raw_sql(
            r#"
          CREATE TABLE persons(id,enabled,current_root,admin);
          CREATE TABLE executions(id,source,original_actor,origin,work_id,state,cancelled);
          CREATE TABLE main_turns(execution,conversation,window);
          CREATE TABLE main_windows(conversation,generation);
          CREATE TABLE events(id,entry_id,raw_actor,actor_stage,envelope);
          CREATE TABLE entries(id,scope,closed_at,actor_stage);
          CREATE TABLE assignments(id,kind,status,original_person);
          CREATE TABLE work_runs(execution);
          CREATE TABLE invalidated_sources(source);
          CREATE TABLE work_nodes(id,status,goal,updated,principal,parent);
          CREATE TABLE schedules(id,owner);
          CREATE TABLE schedule_occurrences(schedule,execution);
          CREATE TABLE personal_work_revisions(work,revision);
          CREATE TABLE operations(namespace,target,action,state,result);
          CREATE TABLE work_admin_metadata(work PRIMARY KEY,reason);
          INSERT INTO persons VALUES('actor',1,'root',0),('root',1,NULL,1),('elsewhere',1,NULL,0);
          INSERT INTO executions VALUES('e',1,'actor',NULL,NULL,'running',0);
          INSERT INTO main_turns VALUES('e','p',1);
          INSERT INTO main_windows VALUES('p',1);
          INSERT INTO events VALUES(1,'p','actor','peer','{"kind":"message"}');
          INSERT INTO entries VALUES('p','private',NULL,'peer');
          INSERT INTO assignments VALUES('peer','person','active','actor');
          INSERT INTO work_nodes VALUES('target','failed','original',0,'elsewhere',NULL);
          INSERT INTO personal_work_revisions VALUES('target',5);
        "#,
        )
        .execute(&mut db)
        .await?;
        for change in [
            "UPDATE persons SET enabled=0 WHERE id='actor'",
            "UPDATE persons SET enabled=0 WHERE id='root'",
            "UPDATE persons SET admin=0 WHERE id='root'",
            "UPDATE executions SET source=NULL",
            "UPDATE executions SET origin='notification'",
            "UPDATE entries SET scope='group'",
            "UPDATE assignments SET original_person='elsewhere'",
            "UPDATE executions SET work_id='attached'",
            "INSERT INTO work_runs VALUES('e')",
            "UPDATE work_nodes SET status='active'",
            "UPDATE executions SET cancelled=1",
            "UPDATE main_windows SET generation=2",
        ] {
            let mut tx = db.begin().await?;
            sqlx::query(change).execute(&mut *tx).await?;
            assert!(
                transition(&mut tx, "e", "op", "target", false)
                    .await
                    .is_err(),
                "{change}"
            );
            tx.rollback().await?;
        }
        let mut tx = db.begin().await?;
        sqlx::raw_sql(r#"INSERT INTO operations VALUES('e','get_tasks','external','confirmed','{"items":[{"work_id":"target","revision":4}]}');
          UPDATE work_nodes SET status='active';"#).execute(&mut *tx).await?;
        assert_eq!(
            transition(&mut tx, "e", "op", "target", false)
                .await
                .unwrap_err()
                .to_string(),
            "version_conflict"
        );
        tx.rollback().await?;
        assert_eq!(
            transition(&mut db, "e", "op", "target", false).await?["status"],
            "cancelled"
        );
        let row: (String, String, String) = sqlx::query_as(
            "SELECT principal,goal,reason FROM work_nodes JOIN work_admin_metadata ON work=id",
        )
        .fetch_one(&mut db)
        .await?;
        assert_eq!(
            row,
            (
                "elsewhere".into(),
                "original".into(),
                "superuser_abandoned".into()
            )
        );
        assert!(
            transition(&mut db, "e", "op", "target", false)
                .await
                .is_err()
        );
        Ok(())
    }
}
