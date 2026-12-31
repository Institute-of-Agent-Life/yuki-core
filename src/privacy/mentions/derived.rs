//! What was made from the cleaned messages: who read them, their search index, and the copies kept beside a request.
use super::text::Names;
use crate::Result;
use sqlx::SqliteConnection;
use std::collections::BTreeMap;

pub(super) fn json_keys<K: serde::Serialize, V>(map: &BTreeMap<K, V>) -> Result<String> {
    Ok(serde_json::to_string(&map.keys().collect::<Vec<_>>())?)
}

/// Every execution that read one of these messages, each with the names that left what it read. Yuki's own
/// messages are read without an event of their own: through an extraction, a history page, a Compact or a
/// delivery. An execution started from a reader read what its parent did.
pub(super) async fn readers(
    db: &mut SqliteConnection,
    events: &BTreeMap<i64, Names>,
    sent: &BTreeMap<i64, Names>,
) -> Result<BTreeMap<String, Names>> {
    let rows: Vec<(String, Option<i64>, Option<i64>)> = sqlx::query_as(
        "WITH RECURSIVE item(id,event,outbound) AS (
           SELECT id,source_event,outbound FROM history_items WHERE source_event IN(SELECT value FROM json_each(?1))
             OR outbound IN(SELECT value FROM json_each(?2))
         ), folded(job,event,outbound) AS (
           SELECT f.job,i.event,i.outbound FROM item i JOIN compact_fragments f ON f.item=i.id
           UNION SELECT j.id,p.event,p.outbound FROM folded p JOIN compact_jobs j ON j.prior_checkpoint=p.job
         ), reader(execution,event,outbound) AS (
           SELECT id,source,NULL FROM executions WHERE source IN(SELECT value FROM json_each(?1))
           UNION SELECT execution,event,NULL FROM main_dependencies WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT execution,event,NULL FROM main_inputs WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT namespace,NULL,id FROM social_outbound WHERE id IN(SELECT value FROM json_each(?2))
           UNION SELECT b.execution,NULL,o.outbound FROM extraction_outbound o JOIN extraction_batches b ON b.id=o.batch
             WHERE o.outbound IN(SELECT value FROM json_each(?2))
           UNION SELECT d.execution,NULL,p.outbound FROM personal_deliveries p JOIN main_dependencies d ON d.event=p.event
             WHERE p.outbound IN(SELECT value FROM json_each(?2))
           UNION SELECT d.execution,NULL,o.id FROM social_outbound o JOIN main_dependencies d ON d.event=o.echo_event
             WHERE o.id IN(SELECT value FROM json_each(?2))
           UNION SELECT r.execution,i.event,i.outbound FROM item i JOIN history_anchor_rows r ON r.item=i.id
           UNION SELECT r.execution,i.event,i.outbound FROM item i JOIN history_public_rows r ON r.item=i.id
           UNION SELECT v.execution,i.event,i.outbound FROM item i JOIN compact_view_items v ON v.item=i.id
           UNION SELECT j.execution,p.event,p.outbound FROM folded p JOIN compact_jobs j ON j.id=p.job
           UNION SELECT v.execution,p.event,p.outbound FROM folded p JOIN compact_views v ON v.checkpoint=p.job
           UNION SELECT child.id,r.event,r.outbound FROM reader r JOIN main_origins o ON o.parent=r.execution
             JOIN executions child ON child.origin=o.ref
         ) SELECT execution,event,outbound FROM reader",
    )
    .bind(json_keys(events)?)
    .bind(json_keys(sent)?)
    .fetch_all(db)
    .await?;
    let mut found: BTreeMap<String, Names> = BTreeMap::new();
    for (execution, event, outbound) in rows {
        let names = event
            .and_then(|id| events.get(&id))
            .or_else(|| outbound.and_then(|id| sent.get(&id)));
        found
            .entry(execution)
            .or_default()
            .extend(names.into_iter().flatten().cloned());
    }
    Ok(found)
}

/// A new revision rebuilds the search index and closes every Compact made from the old text.
pub(super) async fn reindex(db: &mut SqliteConnection, events: &str, sent: &str) -> Result<()> {
    let items: Vec<i64> = sqlx::query_scalar(
        "SELECT id FROM history_items WHERE source_event IN(SELECT value FROM json_each(?1))
         OR outbound IN(SELECT value FROM json_each(?2)) ORDER BY id",
    )
    .bind(events)
    .bind(sent)
    .fetch_all(&mut *db)
    .await?;
    let items = serde_json::to_string(&items)?;
    for statement in [
        "DELETE FROM history_fields WHERE item IN(SELECT value FROM json_each(?1))",
        "DELETE FROM history_fts WHERE rowid IN(SELECT value FROM json_each(?1))",
        "UPDATE history_items SET revision=revision+1 WHERE visible AND id IN(SELECT value FROM json_each(?1))",
        "UPDATE history_anchor_rows SET projection=NULL WHERE item IN(SELECT value FROM json_each(?1))",
        "UPDATE history_public_rows SET body=NULL WHERE item IN(SELECT value FROM json_each(?1))",
    ] {
        sqlx::query(statement)
            .bind(&items)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

/// What `invalidated_sources` triggers clear for an erased event, for a message that itself stays.
pub(super) async fn scrub_copies(
    db: &mut SqliteConnection,
    shown: &str,
    events: &str,
) -> Result<()> {
    for statement in [
        "UPDATE exec_public_tails SET message=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE compact_jobs SET state='invalid',summary=NULL,focus=NULL,diagnostic='source_erased'
          WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE compact_fragments SET message=NULL WHERE job IN(
          SELECT id FROM compact_jobs WHERE execution IN(SELECT value FROM json_each(?1)))",
        "UPDATE history_anchors SET query='{}' WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE history_anchor_rows SET projection=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE history_public_anchors SET args='{}',blueprint='{}' WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE history_public_rows SET body=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE tool_artifacts SET body=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE short_state SET text='' WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE host_calls SET args='{}',result=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE host_late_receipts SET body=NULL WHERE handle IN(
          SELECT handle FROM host_calls WHERE execution IN(SELECT value FROM json_each(?1)))",
        "UPDATE social_parts SET params='{}' WHERE namespace IN(SELECT value FROM json_each(?1))
          AND NOT EXISTS(SELECT 1 FROM social_outbound o WHERE o.namespace=social_parts.namespace AND o.child=social_parts.child)",
        "UPDATE work_proposals SET summary=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE work_progress SET latest=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE work_nodes SET goal=NULL,note=NULL,summary=NULL WHERE owner_execution IN(SELECT value FROM json_each(?1))
          OR id IN(SELECT work FROM work_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE work_mail SET body=NULL WHERE origin_execution IN(SELECT value FROM json_each(?1))
          OR id IN(SELECT mail FROM work_wait_mail WHERE source_event IN(SELECT value FROM json_each(?2)))",
        "UPDATE exec_compacts SET base=NULL,selected=NULL,retained=NULL,summary=NULL,state='invalid',diagnostic='source_erased'
          WHERE execution IN(SELECT value FROM json_each(?1))
          OR work IN(SELECT work FROM work_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        // A trigger gives the messages of a batch that was never sent back to the queue.
        "UPDATE extraction_batches SET state=CASE WHEN state='committed' THEN state ELSE 'invalid' END,task='{}',
          diagnostic='selected_source_erased' WHERE execution IN(SELECT value FROM json_each(?1))
          OR id IN(SELECT batch FROM extraction_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE extraction_sources SET subjects=NULL WHERE batch IN(
          SELECT id FROM extraction_batches WHERE execution IN(SELECT value FROM json_each(?1)))
          OR event IN(SELECT value FROM json_each(?2))",
        "UPDATE embedding_query_hits SET cache_key=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE compact_manual SET focus=NULL WHERE event IN(SELECT value FROM json_each(?2))",
        "UPDATE work_native_controls SET body='{}' WHERE event IN(SELECT value FROM json_each(?2))",
        "UPDATE maintenance_previews SET actions=NULL,state='erased' WHERE id IN(
          SELECT preview FROM maintenance_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE maintenance_evidence SET source=NULL WHERE preview IN(
          SELECT preview FROM maintenance_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE maintenance_extraction_details SET body=NULL WHERE preview IN(
          SELECT preview FROM maintenance_sources WHERE event IN(SELECT value FROM json_each(?2)))",
    ] {
        let mut query = sqlx::query(statement).bind(shown);
        if statement.contains("?2") {
            query = query.bind(events);
        }
        query.execute(&mut *db).await?;
    }
    Ok(())
}
