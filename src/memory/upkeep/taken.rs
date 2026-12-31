//! What an import brings was kept by the installation it comes from: nothing here asks a model about it.
use super::facts;
use crate::{Result, identity::new_id};
use sqlx::SqliteConnection;

/// Everything an import brought counts as handled: its messages (those with an id greater than `first_event`), its
/// facts, and the nights and hours the earlier installation used up. What was said here before the import stays as it
/// was. Called once in the import's transaction, after all of its rows are in.
pub(crate) async fn taken_over(
    db: &mut SqliteConnection,
    first_event: i64,
    dream_slots: &[String],
    reflection_slots: &[String],
) -> Result<()> {
    sqlx::query(
        "INSERT INTO memory_upkeep_taken(after,through) SELECT ?1,max(id) FROM events WHERE id>?1 HAVING max(id) IS NOT NULL
         ON CONFLICT(after) DO UPDATE SET through=max(through,excluded.through)",
    )
    .bind(first_event)
    .execute(&mut *db)
    .await?;
    // Read as they stand, readable now or not: a switch thrown later does not make them new.
    let brought: Vec<i64> = sqlx::query_scalar(
        "SELECT f.number FROM upgrade_vector_holds h JOIN memory_facts f ON f.id=h.fact AND f.revision=h.revision",
    )
    .fetch_all(&mut *db)
    .await?;
    // Some at a time: together they can be more text than there is memory for.
    for some in brought.chunks(500) {
        let found = facts::all(db, some).await?;
        facts::checkpoint(db, found.values()).await?;
    }
    sqlx::query("DELETE FROM memory_distill_unread WHERE fact IN(SELECT h.fact FROM upgrade_vector_holds h JOIN memory_facts f ON f.id=h.fact AND f.revision=h.revision)")
        .execute(&mut *db)
        .await?;
    for (kind, slots) in [("dream", dream_slots), ("reflection", reflection_slots)] {
        for slot in slots {
            let id = new_id(db).await?;
            sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,state,phase,completed_at) VALUES(?,'python-upgrade',?,?,'completed','finish',CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING")
                .bind(id).bind(kind).bind(slot).execute(&mut *db).await?;
        }
    }
    Ok(())
}
