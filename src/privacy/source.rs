use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

const QUALITY_PREFIX: &str = "maintenance-quality:";

pub(crate) async fn retain_quality(
    conn: &mut SqliteConnection,
    owner: &str,
    source: i64,
) -> Result<String> {
    check(conn, owner, source).await?;
    let item: Option<String> = sqlx::query_scalar(
        "SELECT reference FROM maintenance_quality_dependencies WHERE owner=? AND source=?",
    )
    .bind(owner)
    .bind(source)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some(item) = item {
        return Ok(item);
    }
    let item = format!("{QUALITY_PREFIX}{}", crate::identity::new_id(conn).await?);
    sqlx::query("INSERT INTO maintenance_quality_dependencies VALUES(?,?,?)")
        .bind(owner)
        .bind(source)
        .bind(&item)
        .execute(conn)
        .await?;
    Ok(item)
}

pub(crate) async fn require_live_quality_refs(
    conn: &mut SqliteConnection,
    owner: &str,
    refs: &Value,
) -> Result<()> {
    if !refs.is_array() {
        return Err("original audit receipt erased".into());
    }
    let invalid: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM json_each(?1) r
          WHERE NOT EXISTS(SELECT 1 FROM maintenance_quality_dependencies h JOIN events e ON e.id=h.source
           JOIN persons p ON p.id=e.raw_actor JOIN persons root ON root.id=coalesce(p.current_root,p.id)
           WHERE h.owner=?2 AND h.reference=r.value AND p.enabled AND root.enabled
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=h.source)))",
    )
    .bind(refs.to_string())
    .bind(owner)
    .fetch_one(conn)
    .await?;
    if invalid {
        return Err("original audit receipt sources unavailable".into());
    }
    Ok(())
}

pub async fn is_erased(conn: &mut SqliteConnection, source: i64) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=?)")
            .bind(source)
            .fetch_one(conn)
            .await?,
    )
}

pub async fn execution_erased(
    conn: &mut SqliteConnection,
    exec: &str,
    source: Option<i64>,
) -> Result<bool> {
    if let Some(source) = source
        && is_erased(conn, source).await?
    {
        return Ok(true);
    }
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM main_dependencies d JOIN invalidated_sources i ON i.source=d.event WHERE d.execution=?1)
        OR EXISTS(SELECT 1 FROM plugin_session_redactions WHERE execution=?1)
        OR EXISTS(SELECT 1 FROM participation_mention_redactions WHERE execution=?1)
        OR EXISTS(SELECT 1 FROM memory_read_redactions WHERE execution=?1)")
      .bind(exec).fetch_one(conn).await?)
}

/// Whether what this execution made is erased with it: a drawing, a version of a file, a message it sent. Of a turn
/// that only read an erased message among what its group said, it is not.
pub(crate) async fn product_erased(
    conn: &mut SqliteConnection,
    exec: &str,
    source: Option<i64>,
) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=?2 OR i.source IN(
               SELECT event FROM main_dependencies WHERE execution=?1))
              OR EXISTS(SELECT 1 FROM plugin_session_redactions WHERE execution=?1)
              OR EXISTS(SELECT 1 FROM participation_mention_redactions WHERE execution=?1)
              OR EXISTS(SELECT 1 FROM memory_read_redactions WHERE execution=?1 AND NOT talk)",
    )
    .bind(exec)
    .bind(source)
    .fetch_one(conn)
    .await?)
}
/// Whether an owner may have a source. A person who was paused and then merged is who they became.
async fn check(conn: &mut SqliteConnection, owner: &str, source: i64) -> Result<()> {
    let allowed: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM source_owners o JOIN events e ON e.id=?
         LEFT JOIN persons p ON p.id=e.raw_actor LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         WHERE o.id=? AND o.enabled AND (((p.enabled OR p.current_root IS NOT NULL) AND r.enabled) OR
           (e.raw_actor IS NULL AND EXISTS(SELECT 1 FROM notification_publications n
            JOIN notification_target_scope grant ON grant.plugin=n.plugin AND grant.entry=n.entry AND grant.receiver=n.receiver
            JOIN entries entry ON entry.id=n.entry AND entry.closed_at IS NULL
            JOIN assignments receiver ON receiver.id=n.receiver AND receiver.status='active'
            LEFT JOIN persons owner ON owner.id=n.target_person LEFT JOIN persons root ON root.id=coalesce(owner.current_root,owner.id)
            WHERE n.event=e.id AND n.state='published'
            AND n.window=coalesce((SELECT generation FROM main_windows WHERE conversation=n.entry),1)
            AND (n.target_person IS NULL OR root.enabled))))
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
           AND NOT EXISTS(SELECT 1 FROM owner_erasures WHERE owner=o.id AND proof IS NULL))",
    )
    .bind(source)
    .bind(owner)
    .fetch_one(conn)
    .await?;
    if !allowed {
        return Err("owner, source or erasure watermark prevents publication".into());
    }
    Ok(())
}

pub async fn read(
    conn: &mut SqliteConnection,
    owner: &str,
    item: &str,
    source: i64,
) -> Result<Value> {
    check(conn, owner, source).await?;
    let row = sqlx::query(
        "SELECT e.envelope FROM source_holds h JOIN events e ON e.id=h.source
         WHERE h.owner=? AND h.item=? AND h.source=?",
    )
    .bind(owner)
    .bind(item)
    .bind(source)
    .fetch_one(conn)
    .await?;
    Ok(
        json!({"source":source,"ref":item,"envelope":serde_json::from_str::<Value>(row.try_get("envelope")?)?}),
    )
}

pub async fn acquire(
    conn: &mut SqliteConnection,
    owner: &str,
    item: &str,
    source: i64,
) -> Result<Value> {
    check(conn, owner, source).await?;
    sqlx::query("INSERT INTO source_holds(owner,item,source) VALUES(?,?,?) ON CONFLICT DO NOTHING")
        .bind(owner)
        .bind(item)
        .bind(source)
        .execute(&mut *conn)
        .await?;
    read(conn, owner, item, source).await
}

/// Tell an owner when this source is forgotten, whoever wrote it. The owner is not given its text.
pub(crate) async fn notify(
    conn: &mut SqliteConnection,
    owner: &str,
    item: &str,
    event: i64,
) -> Result<()> {
    let held = sqlx::query(
        "INSERT INTO source_holds(owner,item,source) SELECT o.id,?2,?3 FROM source_owners o WHERE o.id=?1 AND o.enabled
          AND NOT EXISTS(SELECT 1 FROM owner_erasures WHERE owner=o.id AND proof IS NULL)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=?3)
         ON CONFLICT(owner,item,source) DO UPDATE SET source=excluded.source",
    )
    .bind(owner)
    .bind(item)
    .bind(event)
    .execute(conn)
    .await?;
    if held.rows_affected() == 0 {
        return Err("owner, source or erasure watermark prevents publication".into());
    }
    Ok(())
}

pub(crate) async fn retain_self_delivery(
    conn: &mut SqliteConnection,
    owner: &str,
    item: &str,
    event: i64,
) -> Result<()> {
    let available: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM source_owners o JOIN personal_live_deliveries d ON d.event=?1
         WHERE o.id=?2 AND o.enabled AND NOT EXISTS(
           SELECT 1 FROM owner_erasures WHERE owner=o.id AND proof IS NULL))",
    )
    .bind(event)
    .bind(owner)
    .fetch_one(&mut *conn)
    .await?;
    if !available {
        return Err("original SELF owner or delivery unavailable".into());
    }
    sqlx::query("INSERT INTO source_holds(owner,item,source) VALUES(?,?,?) ON CONFLICT DO NOTHING")
        .bind(owner)
        .bind(item)
        .bind(event)
        .execute(conn)
        .await?;
    Ok(())
}

pub fn accounting_only(raw: &str) -> String {
    let usage: Value = serde_json::from_str(raw).unwrap_or(Value::Null);
    if !usage.is_object() {
        return "null".into();
    }
    let mut safe = serde_json::Map::new();
    for field in [
        "input",
        "cache",
        "output",
        "reasoning",
        "total",
        "billed_microusd",
        "credits",
        "uncached_input",
        "cache_creation",
        "cache_creation_5m",
        "cache_creation_1h",
        "server_web_search_requests",
        "tool_search",
        "tool_fetch",
    ] {
        if let Some(count) = usage[field].as_i64().filter(|n| *n >= 0) {
            safe.insert(field.into(), json!(count));
        }
    }
    if !safe.contains_key("input")
        && let Some(input) = usage["input_tokens"].as_i64().filter(|n| *n >= 0)
    {
        safe.insert("input".into(), json!(input));
    }
    Value::Object(safe).to_string()
}

/// Reconcile a physical attempt even after the source fence. Never persist its private body.
pub async fn late_attempt(
    conn: &mut SqliteConnection,
    attempt: &str,
    status: i64,
    usage: &str,
) -> Result<Option<Value>> {
    let row=sqlx::query("SELECT t.state,t.status_code,t.usage_json,
        EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.source OR source IN(SELECT event FROM main_dependencies WHERE execution=e.id))
        OR EXISTS(SELECT 1 FROM plugin_session_redactions WHERE execution=e.id)
        OR EXISTS(SELECT 1 FROM participation_mention_redactions WHERE execution=e.id)
        OR EXISTS(SELECT 1 FROM memory_read_redactions WHERE execution=e.id) AS revoked FROM model_attempts t
        JOIN model_requests r ON r.id=t.logical JOIN activations a ON a.id=r.activation
        JOIN executions e ON e.id=a.execution WHERE t.id=?").bind(attempt).fetch_one(&mut *conn).await?;
    if !row.try_get::<bool, _>("revoked")? {
        return Ok(None);
    }
    let prior: String = row.try_get("state")?;
    let state = if matches!(prior.as_str(), "dispatched" | "unknown") {
        if status == 200 {
            "response_held"
        } else {
            "rejected"
        }
    } else {
        if row.try_get::<Option<i64>, _>("status_code")? != Some(status) {
            return Err("conflicting terminal attempt status".into());
        }
        &prior
    };
    let existing: Option<String> = row.try_get("usage_json")?;
    let known: Value =
        serde_json::from_str(&accounting_only(existing.as_deref().unwrap_or("null")))?;
    let mut fresh: Value = serde_json::from_str(&accounting_only(usage))?;
    if let Some(known) = known.as_object() {
        if !fresh.is_object() {
            fresh = json!({});
        }
        let merged = fresh.as_object_mut().unwrap();
        for (k, v) in known {
            if merged.get(k).is_some_and(|new| new != v) {
                return Err("conflicting original usage".into());
            }
            merged.insert(k.clone(), v.clone());
        }
    }
    sqlx::query("UPDATE model_attempts SET state=?,status_code=?,usage_json=?,response=NULL,hop_request=NULL,partial_bytes=NULL,intents_json=NULL,retry_proof=0,
        diagnostic='source_erased',received_at=coalesce(received_at,CURRENT_TIMESTAMP) WHERE id=?")
        .bind(state).bind(status).bind(fresh.to_string()).bind(attempt).execute(conn).await?;
    Ok(Some(json!({"attempt":attempt,"state":state,"erased":true})))
}

/// Invalidate participation's derived content without erasing another author's event.
pub(super) async fn scrub_participation_mentions(
    db: &mut SqliteConnection,
    watermark: i64,
) -> Result<()> {
    sqlx::query(
        "WITH RECURSIVE forgotten(source) AS (
           SELECT event FROM participation_erased_mentions WHERE watermark=?1
           UNION
           SELECT d.event FROM forgotten f JOIN main_dependencies dep ON dep.event=f.source
           JOIN social_outbound o ON o.namespace=dep.execution JOIN personal_deliveries d ON d.outbound=o.id
           JOIN participation_held_sources h ON h.source=d.event
           UNION
           SELECT d.event FROM forgotten f JOIN executions x ON x.source=f.source
           JOIN social_outbound o ON o.namespace=x.id JOIN personal_deliveries d ON d.outbound=o.id
           JOIN participation_held_sources h ON h.source=d.event
         ), affected(execution) AS (
           SELECT x.execution FROM (
             SELECT execution,plugin FROM host_aux_origins
             UNION ALL
             SELECT execution,plugin FROM participation_proposals WHERE execution IS NOT NULL
           ) x JOIN main_dependencies d ON d.execution=x.execution
           JOIN participation_held_sources h ON h.owner=x.plugin AND h.source=d.event
           JOIN forgotten f ON f.source=d.event
           UNION
           SELECT child.id FROM affected a JOIN main_origins o ON o.parent=a.execution JOIN executions child ON child.origin=o.ref
         )
         INSERT OR IGNORE INTO participation_mention_redactions SELECT execution,?1 FROM affected",
    )
    .bind(watermark)
    .execute(&mut *db)
    .await?;
    for statement in [
        "UPDATE main_turns SET result=NULL,material=NULL,diagnostic='source_erased'
          WHERE execution IN(SELECT execution FROM participation_mention_redactions WHERE watermark=?1)",
        "UPDATE host_aux_requests SET task=NULL WHERE logical IN(
          SELECT r.id FROM model_requests r JOIN activations a ON a.id=r.activation
          JOIN participation_mention_redactions f ON f.execution=a.execution WHERE f.watermark=?1)",
        "UPDATE model_requests SET request_json='{}',ask_json=NULL WHERE activation IN(
          SELECT a.id FROM activations a JOIN participation_mention_redactions f ON f.execution=a.execution
          WHERE f.watermark=?1)",
    ] {
        sqlx::query(statement).bind(watermark).execute(&mut *db).await?;
    }
    let attempts: Vec<(String, Option<String>)> = sqlx::query_as(
        "SELECT t.id,t.usage_json FROM model_attempts t JOIN model_requests r ON r.id=t.logical
         JOIN activations a ON a.id=r.activation JOIN participation_mention_redactions f ON f.execution=a.execution
         WHERE f.watermark=?",
    )
    .bind(watermark)
    .fetch_all(&mut *db)
    .await?;
    for (id, usage) in attempts {
        sqlx::query(
            "UPDATE model_attempts SET response=NULL,hop_request=NULL,partial_bytes=NULL,intents_json=NULL,
            retry_proof=0,usage_json=?,diagnostic='source_erased' WHERE id=?",
        )
        .bind(usage.as_deref().map(accounting_only))
        .bind(id)
        .execute(&mut *db)
        .await?;
    }
    Ok(())
}

/// Clean each execution that showed a fact now erased, however the erasure reached the fact: its source, its
/// person forgotten, or an event its writer came to depend on after the read. Reads are recorded by fact and
/// version (`memory_reads`), not by the events behind the fact when it was read. An execution started from a
/// cleaned one is cleaned with it, as is a later run of its Work, which began from its private summary
/// (`compact_exec::restore_work`), and each stays recorded so a late reply to it is held.
/// So is each execution whose history, whose summary of it, whose talk read on the way or whose look at a Work showed
/// an erased message it did not depend on (`talk`). Upstream drops what such a turn asked, was told and did
/// (`purge_scope`) and leaves what it made, so its drawings stay.
pub(super) async fn redact_memory_reads(db: &mut SqliteConnection) -> Result<()> {
    let shown: Vec<(String, bool)> = sqlx::query_as(
        "WITH RECURSIVE gone(item,event) AS (
           SELECT h.id,h.source_event FROM invalidated_sources i JOIN history_items h ON h.source_event=i.source
         ), folded(job,event) AS (
           SELECT f.job,g.event FROM gone g JOIN compact_fragments f ON f.item=g.item
           UNION SELECT j.id,p.event FROM folded p JOIN compact_jobs j ON j.prior_checkpoint=p.job
         ), viewed(execution,event) AS (
           SELECT v.execution,g.event FROM gone g JOIN compact_view_items v ON v.item=g.item
           UNION SELECT j.execution,p.event FROM folded p JOIN compact_jobs j ON j.id=p.job
           UNION SELECT v.execution,p.event FROM folded p JOIN compact_views v ON v.checkpoint=p.job
           UNION SELECT t.execution,i.source FROM invalidated_sources i JOIN exec_public_tails t ON t.first_event=i.source AND t.last_event=i.source
           UNION SELECT q.execution,i.source FROM invalidated_sources i JOIN quoted_requests q ON q.event=i.source
         ), shown(execution,talk) AS (
           SELECT r.execution,0 FROM memory_reads r JOIN memory_facts f ON f.id=r.fact WHERE f.status='erased'
           UNION
           SELECT v.execution,1 FROM viewed v WHERE NOT EXISTS(
             SELECT 1 FROM main_dependencies d WHERE d.execution=v.execution AND d.event=v.event)
           UNION
           SELECT child.id,s.talk FROM shown s JOIN main_origins o ON o.parent=s.execution JOIN executions child ON child.origin=o.ref
           UNION
           SELECT later.id,s.talk FROM shown s JOIN exec_compacts j ON j.execution=s.execution AND j.state='published'
             JOIN executions here ON here.id=j.execution JOIN executions later ON later.work_id=j.work AND later.rowid>here.rowid
         )
         SELECT execution,min(talk) FROM shown s WHERE NOT EXISTS(
           SELECT 1 FROM memory_read_redactions r WHERE r.execution=s.execution AND r.talk<=s.talk)
         GROUP BY execution ORDER BY execution",
    )
    .fetch_all(&mut *db)
    .await?;
    sqlx::query(
        "DELETE FROM memory_reads WHERE fact IN(SELECT id FROM memory_facts WHERE status='erased')",
    )
    .execute(&mut *db)
    .await?;
    if !shown.is_empty() {
        sqlx::query(
            "INSERT INTO memory_read_redactions(execution,talk)
              SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?1) WHERE true
             ON CONFLICT(execution) DO UPDATE SET talk=excluded.talk",
        )
        .bind(serde_json::to_string(&shown)?)
        .execute(&mut *db)
        .await?;
        let shown: Vec<&String> = shown.iter().map(|(execution, _)| execution).collect();
        redact_executions(db, &serde_json::to_string(&shown)?).await?;
    }
    // Both kinds of erasure end here, when each execution they fenced is recorded.
    crate::memory::embedding::withdraw(db).await
}

/// Clear what these executions, a JSON list, asked, received and did. Their usage and the messages they
/// sent stay. The caller records them, so that a late reply is held.
pub(super) async fn redact_executions(db: &mut SqliteConnection, list: &str) -> Result<()> {
    for statement in [
        "UPDATE main_turns SET result=NULL,material=NULL,diagnostic='source_erased' WHERE execution IN(SELECT value FROM json_each(?1))",
        "DELETE FROM internal_values WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE host_aux_requests SET task=NULL WHERE logical IN(
          SELECT r.id FROM model_requests r JOIN activations a ON a.id=r.activation WHERE a.execution IN(SELECT value FROM json_each(?1)))",
        "UPDATE model_requests SET request_json='{}',ask_json=NULL WHERE activation IN(
          SELECT id FROM activations WHERE execution IN(SELECT value FROM json_each(?1)))",
        "UPDATE model_tool_intents SET paired_receipt='{\"erased\":true}' WHERE paired_receipt IS NOT NULL
          AND execution IN(SELECT value FROM json_each(?1))",
        "UPDATE operations SET payload='{}',target='erased',result=CASE WHEN result IS NULL THEN NULL ELSE '{\"erased\":true}' END
          WHERE namespace IN(SELECT value FROM json_each(?1))",
        "DELETE FROM local_effect_values WHERE source_execution IN(SELECT value FROM json_each(?1))",
        "UPDATE exec_compacts SET base=NULL,selected=NULL,retained=NULL,summary=NULL,state='invalid',diagnostic='source_erased'
          WHERE execution IN(SELECT value FROM json_each(?1))",
    ] {
        sqlx::query(statement).bind(list).execute(&mut *db).await?;
    }
    let attempts: Vec<(String, Option<String>)> = sqlx::query_as(
        "SELECT t.id,t.usage_json FROM model_attempts t JOIN model_requests r ON r.id=t.logical
         JOIN activations a ON a.id=r.activation WHERE a.execution IN(SELECT value FROM json_each(?))",
    )
    .bind(list)
    .fetch_all(&mut *db)
    .await?;
    for (id, usage) in attempts {
        sqlx::query(
            "UPDATE model_attempts SET response=NULL,hop_request=NULL,partial_bytes=NULL,intents_json=NULL,
            retry_proof=0,usage_json=?,diagnostic='source_erased' WHERE id=?",
        )
        .bind(usage.as_deref().map(accounting_only))
        .bind(id)
        .execute(&mut *db)
        .await?;
    }
    Ok(())
}

pub async fn scrub(conn: &mut SqliteConnection, event: i64, family: Option<&str>) -> Result<()> {
    crate::host::plugin_sessions::scrub_inactive(conn).await?;
    crate::social::send::erase(conn, event, family).await?;
    crate::history::query::scrub(conn, event).await?;
    sqlx::query("UPDATE events SET envelope='{}',mentions='[]' WHERE id=?")
        .bind(event)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE main_turns SET result=NULL,material=NULL,diagnostic='source_erased' WHERE execution IN(SELECT execution FROM main_dependencies WHERE event=?)")
        .bind(event).execute(&mut *conn).await?;
    sqlx::query("DELETE FROM internal_values WHERE execution IN(SELECT execution FROM main_dependencies WHERE event=?)").bind(event).execute(&mut *conn).await?;
    let rows=sqlx::query("SELECT t.id,t.usage_json FROM model_attempts t JOIN model_requests r ON r.id=t.logical
        JOIN activations a ON a.id=r.activation JOIN executions e ON e.id=a.execution WHERE e.source=?1 OR e.id IN(SELECT execution FROM main_dependencies WHERE event=?1)")
        .bind(event).fetch_all(&mut *conn).await?;
    for row in rows {
        let raw: Option<String> = row.try_get("usage_json")?;
        sqlx::query("UPDATE model_attempts SET response=NULL,hop_request=NULL,partial_bytes=NULL,intents_json=NULL,retry_proof=0,usage_json=?, diagnostic='source_erased' WHERE id=?")
            .bind(raw.as_deref().map(accounting_only)).bind(row.try_get::<String,_>("id")?).execute(&mut *conn).await?;
    }
    sqlx::query(
        "UPDATE model_requests SET request_json='{}',ask_json=NULL WHERE activation IN
        (SELECT a.id FROM activations a JOIN executions e ON e.id=a.execution WHERE e.source=?1 OR e.id IN(SELECT execution FROM main_dependencies WHERE event=?1))",
    )
    .bind(event)
    .execute(&mut *conn)
    .await?;
    sqlx::query("UPDATE model_tool_intents SET paired_receipt='{\"erased\":true}' WHERE paired_receipt IS NOT NULL
        AND execution IN (SELECT id FROM executions WHERE source=?1 OR id IN(SELECT execution FROM main_dependencies WHERE event=?1))").bind(event).execute(&mut *conn).await?;
    // Snapshots taken by another execution carry their value's source as well as their own.
    // For a migrated read with ambiguous provenance, fence its actor's snapshot conservatively.
    sqlx::query("UPDATE operations SET result='{}' WHERE action='get' AND result IS NOT NULL AND
        (value_source=? OR (value_source IS NULL AND json_extract(result,'$.revision') IS NOT NULL
          AND namespace IN(SELECT x.id FROM executions x JOIN events e ON e.raw_actor=x.original_actor WHERE e.id=?)))")
        .bind(event).bind(event).execute(&mut *conn).await?;
    sqlx::query("UPDATE model_tool_intents SET paired_receipt='{}' WHERE paired_receipt IS NOT NULL AND
        EXISTS(SELECT 1 FROM operations o WHERE o.namespace=model_tool_intents.execution AND o.operation_id=model_tool_intents.operation_id
          AND o.action='get' AND o.result='{}')")
        .execute(&mut *conn).await?;
    sqlx::query("UPDATE operations SET payload='{}',target='erased',result=CASE WHEN result IS NULL THEN NULL ELSE '{\"erased\":true}' END
        WHERE namespace IN (SELECT id FROM executions WHERE source=?1 OR id IN(SELECT execution FROM main_dependencies WHERE event=?1))").bind(event).execute(&mut *conn).await?;
    sqlx::query("DELETE FROM local_effect_values WHERE source=?1 OR source_execution IN(SELECT execution FROM main_dependencies WHERE event=?1)")
        .bind(event)
        .execute(conn)
        .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    #[test]
    fn legacy_embedding_usage_survives_source_erasure() {
        let actual =
            super::accounting_only(r#"{"input_tokens":9,"provider_private_text":"erased"}"#);
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&actual).unwrap(),
            serde_json::json!({"input":9})
        );
    }
}
