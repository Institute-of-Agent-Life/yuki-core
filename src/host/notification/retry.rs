//! What becomes of a notification that could not leave. While its receiver is away one not begun just waits, and one begun is tried
//! again later (upstream `plugin_host/notification_delivery.py`, `_prepare_pending` and `_deliver_ready`). A manual retry
//! resumes only an original effect proved never dispatched.
use crate::{Result, runtime::effects};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// Seconds before the next attempt, by how many there were (upstream `notification_repository.py`, `retry_outbox`).
const WAITS: [i64; 5] = [10, 30, 120, 600, 1800];

fn wait(attempts: i64) -> i64 {
    let index = usize::try_from(attempts - 1).unwrap_or(0);
    WAITS[index.min(WAITS.len() - 1)] * 1000
}

/// Whether nothing of a delivery was planned or sent yet.
pub(super) async fn untouched(
    db: &mut SqliteConnection,
    execution: &str,
    operation: &str,
) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM operations o WHERE o.namespace=?1 AND o.operation_id=?2
         AND o.state='intent' AND NOT EXISTS(SELECT 1 FROM operations c WHERE c.namespace=?1 AND c.parent=?2)
         AND NOT EXISTS(SELECT 1 FROM host_calls c WHERE c.execution=?1 AND c.operation=?2)
         AND NOT EXISTS(SELECT 1 FROM social_plans s WHERE s.namespace=?1 AND s.operation_id=?2))",
    ).bind(execution).bind(operation).fetch_one(db).await?)
}

pub(super) async fn refused(
    db: &mut SqliteConnection,
    publication: &str,
    ordinal: i64,
    category: &str,
) -> Result<Value> {
    if !matches!(
        category,
        "bot_unavailable"
            | "gateway_disconnected"
            | "group_closed"
            | "target_grant_revoked"
            | "canonical_owner_mismatch"
            | "canonical_owner_disabled"
    ) {
        return Err("invalid predispatch refusal".into());
    }
    if matches!(category, "bot_unavailable" | "gateway_disconnected") {
        return away(db, publication, ordinal).await;
    }
    let refused = refuse(db, publication, ordinal, category).await?;
    // Each delivery goes out by itself, but all of a publication have one target: what ended one ends those after
    // it now. One already on the wire still waits for its own receipt.
    let ended: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM notification_deliveries WHERE publication=? AND ordinal=? AND state IN('failed','unknown','cancelled'))",
    )
    .bind(publication)
    .bind(ordinal)
    .fetch_one(&mut *db)
    .await?;
    if ended {
        let later: Vec<i64> = sqlx::query_scalar(
            "SELECT ordinal FROM notification_deliveries WHERE publication=? AND ordinal>? AND state='pending' ORDER BY ordinal",
        )
        .bind(publication)
        .bind(ordinal)
        .fetch_all(&mut *db)
        .await?;
        for later in later {
            refuse(db, publication, later, category).await?;
        }
    }
    Ok(refused)
}

/// The receiver is away. What was not begun waits for it, however long, and that is no attempt. What was begun and has
/// nothing on its way is tried again after a wait, until its attempts are used up.
async fn away(db: &mut SqliteConnection, publication: &str, ordinal: i64) -> Result<Value> {
    let row = sqlx::query(
        "SELECT d.execution,d.operation,d.state,o.state AS sending,c.attempts,c.max_attempts FROM notification_deliveries d
         JOIN notification_outbox_control c USING(publication,ordinal)
         JOIN operations o ON o.namespace=d.execution AND o.operation_id=d.operation
         WHERE d.publication=? AND d.ordinal=?",
    )
    .bind(publication)
    .bind(ordinal)
    .fetch_one(&mut *db)
    .await?;
    let (execution, operation): (&str, &str) = (row.get("execution"), row.get("operation"));
    if row.get::<&str, _>("state") != "pending"
        || terminal(row.get("sending"))
        || untouched(db, execution, operation).await?
        || on_wire(db, execution, operation).await?
    {
        return Ok(Value::Null);
    }
    let attempts = row.get::<i64, _>("attempts") + 1;
    if attempts >= row.get::<i64, _>("max_attempts") {
        return stopped(
            db,
            publication,
            ordinal,
            (execution, operation),
            "gateway_disconnected",
        )
        .await;
    }
    sqlx::query(
        "UPDATE notification_outbox_control SET attempts=?,error_category='gateway_disconnected',next_attempt=CAST(unixepoch('subsec')*1000 AS INTEGER)+?
         WHERE publication=? AND ordinal=?",
    )
    .bind(attempts)
    .bind(wait(attempts))
    .bind(publication)
    .bind(ordinal)
    .execute(db)
    .await?;
    Ok(Value::Null)
}

fn terminal(state: &str) -> bool {
    matches!(state, "confirmed" | "failed" | "unknown")
}

/// Whether a part is on the wire, or queued to its plugin and about to be: it settles from its own receipt, or from the
/// plugin's restart.
async fn on_wire(db: &mut SqliteConnection, execution: &str, operation: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM operations WHERE namespace=?1 AND parent=?2 AND state='dispatched')
         OR EXISTS(SELECT 1 FROM host_calls c JOIN operations o ON o.namespace=c.execution AND o.operation_id=c.operation
           WHERE c.execution=?1 AND (o.parent=?2 OR o.operation_id=?2) AND c.state IN('queued','dispatched'))
         OR EXISTS(SELECT 1 FROM social_parts WHERE namespace=?1 AND operation_id=?2 AND state='dispatched')",
    )
    .bind(execution)
    .bind(operation)
    .fetch_one(db)
    .await?)
}

async fn refuse(
    db: &mut SqliteConnection,
    publication: &str,
    ordinal: i64,
    category: &str,
) -> Result<Value> {
    let row = sqlx::query("SELECT execution,operation,state FROM notification_deliveries WHERE publication=? AND ordinal=?")
        .bind(publication).bind(ordinal).fetch_one(&mut *db).await?;
    if row.get::<&str, _>("state") != "pending" {
        return Ok(Value::Null);
    }
    if !untouched(db, row.get("execution"), row.get("operation")).await? {
        return stopped(
            db,
            publication,
            ordinal,
            (row.get("execution"), row.get("operation")),
            category,
        )
        .await;
    }
    sqlx::query(
        "UPDATE notification_outbox_control SET error_category=? WHERE publication=? AND ordinal=?",
    )
    .bind(category)
    .bind(publication)
    .bind(ordinal)
    .execute(&mut *db)
    .await?;
    if matches!(
        category,
        "target_grant_revoked" | "canonical_owner_mismatch" | "canonical_owner_disabled"
    ) {
        // Nobody may have it: that is no attempt to tell them, so none is counted.
        sqlx::query("UPDATE notification_deliveries SET state=? WHERE publication=? AND ordinal=? AND state='pending'")
            .bind(ending(category))
            .bind(publication)
            .bind(ordinal)
            .execute(&mut *db)
            .await?;
    }
    super::writer::delivered(db, publication, ordinal, ending(category)).await
}

/// How a delivery nobody sent ends: one whose target may not be written to any more is cancelled (upstream
/// `notification_repository.py`, `revoke_target`), any other failed.
fn ending(category: &str) -> &'static str {
    if category == "target_grant_revoked" {
        "cancelled"
    } else {
        "failed"
    }
}

/// A started notification whose target is closed to it, or whose attempts are used up: what went out settles from its own
/// receipts, and only the parts never dispatched are refused. A part still on the wire has no receipt yet, so the
/// delivery waits for it; nothing is left pending once it has one.
async fn stopped(
    db: &mut SqliteConnection,
    publication: &str,
    ordinal: i64,
    (execution, operation): (&str, &str),
    category: &str,
) -> Result<Value> {
    let state: String =
        sqlx::query_scalar("SELECT state FROM operations WHERE namespace=? AND operation_id=?")
            .bind(execution)
            .bind(operation)
            .fetch_one(&mut *db)
            .await?;
    if !terminal(&state) {
        if on_wire(db, execution, operation).await? {
            return Ok(Value::Null);
        }
        let refused = json!({"error":category}).to_string();
        sqlx::query("UPDATE operations SET state='failed',result=? WHERE namespace=? AND parent=? AND state='intent'")
            .bind(&refused).bind(execution).bind(operation).execute(&mut *db).await?;
        sqlx::query("UPDATE social_parts SET state='failed',error=? WHERE namespace=? AND operation_id=? AND state='prepared'")
            .bind(category).bind(execution).bind(operation).execute(&mut *db).await?;
        let planned: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM social_plans WHERE namespace=? AND operation_id=?)",
        )
        .bind(execution)
        .bind(operation)
        .fetch_one(&mut *db)
        .await?;
        if planned {
            crate::social::send::aggregate(db, execution, operation).await?;
        } else {
            sqlx::query("UPDATE operations SET state=CASE WHEN EXISTS(SELECT 1 FROM operations c WHERE c.namespace=?2 AND c.parent=?3 AND c.state='unknown') THEN 'unknown' ELSE 'failed' END,result=?1
                WHERE namespace=?2 AND operation_id=?3 AND state IN('intent','dispatched')")
                .bind(&refused).bind(execution).bind(operation).execute(&mut *db).await?;
        }
        sqlx::query(
            "UPDATE notification_outbox_control SET error_category=? WHERE publication=? AND ordinal=?",
        )
        .bind(category)
        .bind(publication)
        .bind(ordinal)
        .execute(&mut *db)
        .await?;
    }
    let state: String =
        sqlx::query_scalar("SELECT state FROM operations WHERE namespace=? AND operation_id=?")
            .bind(execution)
            .bind(operation)
            .fetch_one(&mut *db)
            .await?;
    if !terminal(&state) {
        return Ok(Value::Null);
    }
    let state = if state == "failed" {
        ending(category)
    } else {
        state.as_str()
    };
    super::writer::delivered(db, publication, ordinal, state).await
}

pub(crate) async fn read(db: &mut SqliteConnection, id: i64) -> Result<Value> {
    let row = sqlx::query("SELECT c.*,d.state,d.execution,d.operation,p.plugin,p.origin FROM notification_outbox_control c
        JOIN notification_deliveries d USING(publication,ordinal) JOIN notification_publications p ON p.id=c.publication WHERE c.id=?")
        .bind(id).fetch_optional(&mut *db).await?.ok_or("not_found")?;
    authorize(db, row.get("execution"), row.get("origin")).await?;
    Ok(
        json!({"id":id,"notification_id":row.get::<&str,_>("publication"),"ordinal":row.get::<i64,_>("ordinal"),
        "plugin_id":row.get::<&str,_>("plugin"),"revision":row.get::<i64,_>("revision"),"state":row.get::<&str,_>("state"),
        "attempts":row.get::<i64,_>("attempts"),"max_attempts":row.get::<i64,_>("max_attempts"),"error_category":row.get::<Option<&str>,_>("error_category")}),
    )
}

async fn authorize(db: &mut SqliteConnection, execution: &str, origin: &str) -> Result<()> {
    effects::authorize(db, execution, origin, true)
        .await
        .map_err(|_| "state_mismatch")?;
    super::transport::authorize(db, execution)
        .await
        .map_err(|_| "state_mismatch".into())
}

pub(crate) async fn retry(db: &mut SqliteConnection, id: i64, revision: i64) -> Result<Value> {
    let row = sqlx::query("SELECT c.*,d.state,d.execution,d.operation,p.origin FROM notification_outbox_control c
        JOIN notification_deliveries d USING(publication,ordinal) JOIN notification_publications p ON p.id=c.publication WHERE c.id=?")
        .bind(id).fetch_optional(&mut *db).await?.ok_or("not_found")?;
    if row.get::<i64, _>("revision") != revision {
        return Err("version_conflict".into());
    }
    if row.get::<&str, _>("state") != "failed"
        || row.get::<i64, _>("attempts") >= row.get::<i64, _>("max_attempts")
        || !matches!(
            row.get::<Option<&str>, _>("error_category"),
            Some("bot_unavailable" | "gateway_disconnected" | "effect_gate_timeout")
        )
        || !untouched(db, row.get("execution"), row.get("operation")).await?
    {
        return Err("precondition_failed".into());
    }
    authorize(db, row.get("execution"), row.get("origin")).await?;
    sqlx::query(
        "UPDATE notification_deliveries SET state='pending' WHERE publication=? AND ordinal=?",
    )
    .bind(row.get::<&str, _>("publication"))
    .bind(row.get::<i64, _>("ordinal"))
    .execute(&mut *db)
    .await?;
    sqlx::query("UPDATE notification_outbox_control SET error_category='manual_retry',next_attempt=CAST(unixepoch('subsec')*1000 AS INTEGER)+? WHERE id=?")
        .bind(wait(row.get("attempts")))
        .bind(id)
        .execute(&mut *db)
        .await?;
    sqlx::query("UPDATE executions SET state='running' WHERE id=? AND state='held'")
        .bind(row.get::<&str, _>("execution"))
        .execute(db)
        .await?;
    Ok(
        json!({"resource_id":id.to_string(),"revision":revision+1,"effective_state":{"status":"pending"}}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;

    /// r3 B5: a notification of a picture and its text, refused at its first delivery because the
    /// group closed, leaves nothing pending: the text, never dispatched, is refused the same way.
    #[tokio::test]
    async fn a_group_closed_before_a_publication_starts_leaves_none_of_its_deliveries_pending() {
        let dir =
            std::env::temp_dir().join(format!("yuki-notification-retry-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::store::bootstrap(&dir).await.unwrap();
        let mut db = SqliteConnection::connect_with(
            &sqlx::sqlite::SqliteConnectOptions::new().filename(dir.join("core.sqlite")),
        )
        .await
        .unwrap();
        // Only the rows the refusal reads; the publication's other references are not under test.
        sqlx::raw_sql(
            "PRAGMA foreign_keys=OFF;
             INSERT INTO executions(id,origin,state) VALUES('delivery','origin','running');
             INSERT INTO notification_publications(id,plugin,event_key,revision,digest,event,event_type,entry,
               receiver,window,origin,delivery_execution,resume_waiting_work)
             VALUES('pub','relay','key','1','digest',1,'notice','entry','a',1,'origin','delivery',0);
             INSERT INTO operations(namespace,operation_id,action,target,payload,state)
             VALUES('delivery','picture','external','social.send','{}','intent'),
                   ('delivery','text','external','social.send','{}','intent');
             INSERT INTO notification_deliveries(publication,ordinal,execution,operation)
             VALUES('pub',0,'delivery','picture'),('pub',1,'delivery','text');",
        )
        .execute(&mut db)
        .await
        .unwrap();
        refused(&mut db, "pub", 0, "group_closed").await.unwrap();
        let states: Vec<(i64, String)> = sqlx::query_as(
            "SELECT ordinal,state FROM notification_deliveries WHERE publication='pub' ORDER BY ordinal",
        )
        .fetch_all(&mut db)
        .await
        .unwrap();
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(
            states,
            [(0, "failed".to_owned()), (1, "failed".to_owned())],
            "a delivery after the refused picture was left pending"
        );
    }

    /// An untouched delivery waits for its receiver without an attempt. One begun waits upstream's times
    /// between its attempts, and the fifth ends it.
    #[tokio::test]
    async fn a_receiver_that_is_away_costs_an_attempt_only_once_the_delivery_was_begun() {
        let dir =
            std::env::temp_dir().join(format!("yuki-notification-away-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        crate::store::bootstrap(&dir).await.unwrap();
        let mut db = SqliteConnection::connect_with(
            &sqlx::sqlite::SqliteConnectOptions::new().filename(dir.join("core.sqlite")),
        )
        .await
        .unwrap();
        sqlx::raw_sql(
            "PRAGMA foreign_keys=OFF;
             INSERT INTO executions(id,origin,state) VALUES('delivery','origin','running');
             INSERT INTO notification_publications(id,plugin,event_key,revision,digest,event,event_type,entry,
               receiver,window,origin,delivery_execution,resume_waiting_work)
             VALUES('pub','relay','key','1','digest',1,'notice','entry','a',1,'origin','delivery',0);
             INSERT INTO operations(namespace,operation_id,action,target,payload,state)
             VALUES('delivery','text','external','social.send','{}','intent');
             INSERT INTO notification_deliveries(publication,ordinal,execution,operation)
             VALUES('pub',0,'delivery','text');",
        )
        .execute(&mut db)
        .await
        .unwrap();
        const SEEN: &str = "SELECT d.state,c.attempts,CASE WHEN c.next_attempt=0 THEN 0
             ELSE CAST(round((c.next_attempt-unixepoch('subsec')*1000)/10000.0) AS INTEGER)*10 END
             FROM notification_deliveries d JOIN notification_outbox_control c USING(publication,ordinal)";
        refused(&mut db, "pub", 0, "bot_unavailable").await.unwrap();
        let untouched: (String, i64, i64) = sqlx::query_as(SEEN).fetch_one(&mut db).await.unwrap();
        sqlx::raw_sql(
            "INSERT INTO operations(namespace,operation_id,action,target,payload,state,parent,ordinal)
             VALUES('delivery','part','external','social.part','{}','intent','text',0);",
        )
        .execute(&mut db)
        .await
        .unwrap();
        let mut begun = Vec::new();
        for _ in 0..5 {
            refused(&mut db, "pub", 0, "gateway_disconnected")
                .await
                .unwrap();
            let seen: (String, i64, i64) = sqlx::query_as(SEEN).fetch_one(&mut db).await.unwrap();
            begun.push((seen.0, seen.2));
        }
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(untouched, ("pending".to_owned(), 0, 0));
        let waits: Vec<i64> = begun[..4].iter().map(|seen| seen.1).collect();
        assert!(
            begun[..4].iter().all(|seen| seen.0 == "pending"),
            "{begun:?}"
        );
        assert_eq!(waits, [10, 30, 120, 600]);
        assert_eq!(begun[4].0, "failed", "the fifth attempt is the last");
    }
}
