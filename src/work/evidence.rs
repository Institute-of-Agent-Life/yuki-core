//! A Work context needs one consistent view of its descendant effects. Keep
//! the original receipt in its execution namespace. Do not forward raw inputs,
//! result pages, provider credentials or private child output to another run.
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeSet;

// One statement pins the lease, descendants, latest transition and pending
// set to the same SQLite read view (also when called from a writer).
// Work activities have a durable sequence, unlike expiring diagnostic traces.
const WINDOW: &str = r#"
WITH RECURSIVE lease(id,principal,entry) AS (
 SELECT w.id,w.principal,w.entry FROM executions x
 JOIN work_runs r ON r.execution=x.id
 JOIN work_nodes w ON w.id=r.work
 WHERE x.id=?1 AND w.id=?2 AND x.work_id=w.id AND x.state IN ('pending','running')
 AND NOT x.cancelled AND w.goal IS NOT NULL
 AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=w.id)
), tree(id) AS (
 SELECT id FROM lease
 UNION
 SELECT w.id FROM tree t JOIN work_nodes w ON w.parent=t.id
 JOIN lease l ON l.principal=w.principal AND l.entry=w.entry
 WHERE w.goal IS NOT NULL
), facts AS (
 SELECT r.work, o.operation_id AS effect_key,o.state,
 coalesce((SELECT max(a.rowid) FROM work_activities a
           WHERE a.work=r.work AND a.execution=x.id AND a.ref=o.operation_id AND a.kind=o.state),0) AS updated,
 CASE WHEN o.state IN ('dispatched','unknown') THEN 1
      WHEN o.state='intent' THEN 0
      WHEN NOT json_valid(coalesce(o.result,'')) THEN 1
      WHEN json_extract(o.result,'$.outcome.pending')=1 OR json_extract(o.result,'$.outcome.uncertain')=1
        OR json_extract(o.result,'$.outcome.status') IN ('running','queued','waiting','unknown','uncertain') THEN 1
      ELSE 0 END AS unresolved
 FROM tree t JOIN work_runs r ON r.work=t.id JOIN executions x ON x.id=r.execution
 JOIN model_tool_intents m ON m.execution=x.id
 JOIN operations o ON o.namespace=x.id AND o.operation_id=m.operation_id
 WHERE NOT EXISTS (SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
   OR i.source=o.value_source OR i.source IN (SELECT event FROM main_dependencies WHERE execution=x.id))
), ranked AS (
 SELECT *, row_number() OVER(ORDER BY updated DESC,effect_key DESC) AS pos FROM facts
)
SELECT a.work,a.effect_key,a.state,a.updated,a.unresolved
FROM lease LEFT JOIN ranked a ON a.pos<=32 OR a.unresolved
ORDER BY a.pos
"#;

pub(super) async fn snapshot(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    context: &mut Value,
) -> Result<()> {
    let rows = sqlx::query(WINDOW)
        .bind(exec)
        .bind(id)
        .fetch_all(conn)
        .await?;
    if rows.is_empty() {
        return Err("Work evidence lease is no longer active".into());
    }
    let mut window = vec![];
    let mut seen = BTreeSet::new();
    let mut pending = BTreeSet::new();
    for row in rows {
        let Some(key) = row.try_get::<Option<String>, _>("effect_key")? else {
            continue;
        };
        if !seen.insert(key.clone()) {
            continue;
        }
        let unresolved: bool = row.try_get("unresolved")?;
        if unresolved {
            pending.insert(key.clone());
        }
        window.push(
            json!({"effect_key":key,"work_id":row.try_get::<String,_>("work")?,
          "state":row.try_get::<String,_>("state")?,"updated":row.try_get::<i64,_>("updated")?,
          "unresolved":unresolved}),
        );
    }
    if let Some(latest) = window.first() {
        context["latest_effect"] = latest.clone();
    }
    context["execution_evidence"] = Value::Array(window);
    context["pending_effect_keys"] = json!(pending);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;
    #[tokio::test]
    async fn snapshot_includes_older_unknowns_and_tracks_late_settlement() -> Result<()> {
        let mut db = SqliteConnection::connect("sqlite::memory:").await?;
        sqlx::raw_sql(r#"
        CREATE TABLE executions(id,work_id,state,cancelled,source);
        CREATE TABLE work_runs(execution,work);
        CREATE TABLE work_nodes(id,parent,principal,entry,goal);
        CREATE TABLE work_suspensions(work);
        CREATE TABLE work_activities(work,execution,ref,kind);
        CREATE TABLE operations(namespace,operation_id,state,result,value_source);
        CREATE TABLE model_tool_intents(execution,operation_id);
        CREATE TABLE invalidated_sources(source);
        CREATE TABLE main_dependencies(execution,event);
        INSERT INTO executions VALUES('lease','w','running',0,1),('child','c','completed',0,2),('other','o','running',0,3);
        INSERT INTO work_runs VALUES('lease','w'),('child','c'),('other','o');
        INSERT INTO work_nodes VALUES('w',NULL,'p','a','goal'),('c','w','p','a','part'),('o',NULL,'p','a','elsewhere');
        INSERT INTO operations VALUES('child','old','unknown',NULL,NULL);
        INSERT INTO work_activities VALUES('c','child','old','unknown');
        WITH RECURSIVE seq(n) AS(SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<35)
        INSERT INTO operations SELECT 'lease',printf('k%02d',n),'confirmed','{}',NULL FROM seq;
        INSERT INTO work_activities SELECT 'w','lease',operation_id,state FROM operations WHERE namespace='lease' ORDER BY operation_id;
        INSERT INTO operations VALUES('child','new','confirmed','{"outcome":{"pending":true}}',NULL),('other','hidden','unknown',NULL,NULL);
        INSERT INTO work_activities VALUES('c','child','new','confirmed'),('o','other','hidden','unknown');
        INSERT INTO model_tool_intents SELECT namespace,operation_id FROM operations;
        "#).execute(&mut db).await?;
        let mut first = json!({});
        snapshot(&mut db, "lease", "w", &mut first).await?;
        assert_eq!(first["execution_evidence"].as_array().unwrap().len(), 33);
        assert_eq!(first["pending_effect_keys"], json!(["new", "old"]));
        assert_eq!(first["latest_effect"]["effect_key"], "new");
        sqlx::raw_sql(
            "UPDATE operations SET state='confirmed',result='{}' WHERE operation_id='old';
                       INSERT INTO work_activities VALUES('c','child','old','confirmed');",
        )
        .execute(&mut db)
        .await?;
        let mut second = json!({});
        snapshot(&mut db, "lease", "w", &mut second).await?;
        assert_eq!(second["pending_effect_keys"], json!(["new"]));
        assert_eq!(second["latest_effect"]["effect_key"], "old");
        assert_eq!(first["latest_effect"]["effect_key"], "new");
        sqlx::query("INSERT INTO invalidated_sources VALUES(2)")
            .execute(&mut db)
            .await?;
        snapshot(&mut db, "lease", "w", &mut second).await?;
        assert_eq!(second["latest_effect"]["effect_key"], "k35");
        assert_eq!(second["pending_effect_keys"], json!([]));
        sqlx::query("UPDATE executions SET cancelled=1 WHERE id='lease'")
            .execute(&mut db)
            .await?;
        assert!(snapshot(&mut db, "lease", "w", &mut second).await.is_err());
        Ok(())
    }
}
