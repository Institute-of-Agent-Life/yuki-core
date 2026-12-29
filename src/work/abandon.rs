//! A narrow fallback after a local cancel did not resolve its target. No new
//! read access, no retry, and no operator-provided text enters the target.
use super::{
    Call, Request, control,
    tree::{self, Scope},
};
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(super) async fn run(
    db: &mut SqliteConnection,
    call: &Call,
    scope: &Scope,
    request: &Request,
) -> Result<Value> {
    match control::run(db, &call.cfg, scope, &call.exec, &call.op, request).await {
        Err(error) if error.to_string() == "Work not accessible from this original source" => {
            let Request::Stop {
                id: Some(target),
                cancel: true,
                ..
            } = request
            else {
                return Err(error);
            };
            if scope.work.is_some() || scope.child {
                return Err(error);
            }
            transition(db, &call.exec, &call.actor, target).await
        }
        other => other,
    }
}

const DENIED: &str = "Work not accessible from this original source";
async fn transition(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    target: &str,
) -> Result<Value> {
    // The outer owner transaction has already run effects::authorize with
    // dispatch=true. Resolve the original person, private peer, generation
    // and current superuser again here, immediately before the mutation.
    let allowed:bool=sqlx::query_scalar(r#"SELECT EXISTS(
       SELECT 1 FROM executions x JOIN main_turns t ON t.execution=x.id
       JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
       JOIN events e ON e.id=x.source AND e.entry_id=t.conversation AND e.raw_actor=x.original_actor
       JOIN persons p ON p.id=x.original_actor AND p.enabled
       JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled AND root.admin
       JOIN entries c ON c.id=e.entry_id AND c.scope='private' AND c.closed_at IS NULL
       JOIN assignments a ON a.id=c.actor_stage AND a.id=e.actor_stage AND a.kind='person' AND a.status='active'
       JOIN persons peer ON peer.id=a.original_person AND coalesce(peer.current_root,peer.id)=root.id
       WHERE x.id=?1 AND x.original_actor=?2 AND x.origin IS NULL AND x.work_id IS NULL
         AND x.state IN ('running','pending') AND NOT x.cancelled
         AND NOT EXISTS (SELECT 1 FROM work_runs r WHERE r.execution=x.id)
         AND json_extract(e.envelope,'$.kind')='message'
         AND NOT EXISTS (SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
    )"#).bind(exec).bind(actor).fetch_one(&mut *db).await?;
    if !allowed {
        return Err(DENIED.into());
    }
    let row=sqlx::query("SELECT w.status,r.revision FROM work_nodes w JOIN personal_work_revisions r ON r.work=w.id WHERE w.id=? AND w.goal IS NOT NULL")
        .bind(target).fetch_optional(&mut *db).await?.ok_or(DENIED)?;
    let revision: i64 = row.try_get("revision")?;
    // Only the actual read receipts in this activation can supply a revision.
    // A model argument must not assert what the user saw.
    let seen:Option<i64>=sqlx::query_scalar(r#"SELECT json_extract(item.value,'$.revision')
        FROM operations o JOIN json_each(CASE WHEN json_type(o.result,'$.items')='array'
          THEN json_extract(o.result,'$.items') ELSE json_array(json(o.result)) END) item
        WHERE o.namespace=?1 AND o.target='get_tasks' AND o.action='external' AND o.state='confirmed'
        AND json_extract(item.value,'$.work_id')=?2 AND json_type(item.value,'$.revision')='integer'
        ORDER BY o.rowid DESC LIMIT 1"#)
        .bind(exec).bind(target).fetch_optional(&mut *db).await?;
    if seen.is_some_and(|v| v != revision) {
        return Err("version_conflict".into());
    }
    if row.try_get::<&str, _>("status")? != "failed" {
        return Err("superuser_abandon_failed_only".into());
    }
    let result = sqlx::query(
        "UPDATE work_nodes SET status='cancelled',updated=? WHERE id=? AND status='failed'
        AND EXISTS(SELECT 1 FROM personal_work_revisions WHERE work=work_nodes.id AND revision=?)",
    )
    .bind(tree::tick()?)
    .bind(target)
    .bind(revision)
    .execute(&mut *db)
    .await?;
    if result.rows_affected() != 1 {
        return Err("version_conflict".into());
    }
    sqlx::query(
        "INSERT INTO work_admin_metadata(work,reason) VALUES(?,'superuser_abandoned')
        ON CONFLICT(work) DO UPDATE SET reason=excluded.reason",
    )
    .bind(target)
    .execute(db)
    .await?;
    Ok(json!({"work_id":target,"id":target,"status":"cancelled"}))
}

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
          CREATE TABLE work_nodes(id,status,goal,updated,principal);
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
          INSERT INTO work_nodes VALUES('target','failed','original',0,'elsewhere');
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
                transition(&mut tx, "e", "actor", "target").await.is_err(),
                "{change}"
            );
            tx.rollback().await?;
        }
        let mut tx = db.begin().await?;
        sqlx::raw_sql(r#"INSERT INTO operations VALUES('e','get_tasks','external','confirmed','{"items":[{"work_id":"target","revision":4}]}');
          UPDATE work_nodes SET status='active';"#).execute(&mut *tx).await?;
        assert_eq!(
            transition(&mut tx, "e", "actor", "target")
                .await
                .unwrap_err()
                .to_string(),
            "version_conflict"
        );
        tx.rollback().await?;
        assert_eq!(
            transition(&mut db, "e", "actor", "target").await?["status"],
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
        assert!(transition(&mut db, "e", "actor", "target").await.is_err());
        Ok(())
    }
}
