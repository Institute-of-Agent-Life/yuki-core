//! What an import brings was kept by the installation it comes from: nothing here asks a model about it.
use super::{facts, slot};
use crate::{Result, identity::new_id, memory::profiles, settings};
use chrono::{DateTime, Utc};
use sqlx::SqliteConnection;

/// How many facts are read at once.
const FACTS: usize = 500;

/// Everything an import brought counts as handled: its messages (those with an id greater than `first_event`), its
/// facts, and the nights and hours the earlier installation used up. What was said here before the import stays as it
/// was. No selector asks about what came along as it came: neither the groups' core sets, nor the directories, nor the
/// profiles. The night and the hour reached by `now`, in Unix milliseconds, count as run, begun there or not. Called once
/// in the import's transaction, after all of its rows are in.
pub(crate) async fn taken_over(
    db: &mut SqliteConnection,
    first_event: i64,
    dream_slots: &[String],
    reflection_slots: &[String],
    now: i64,
) -> Result<()> {
    sqlx::query(
        "INSERT INTO memory_upkeep_taken(after,through) SELECT ?1,max(id) FROM events WHERE id>?1 HAVING max(id) IS NOT NULL
         ON CONFLICT(after) DO UPDATE SET through=max(through,excluded.through)",
    )
    .bind(first_event)
    .execute(&mut *db)
    .await?;
    sqlx::query("INSERT INTO memory_upkeep_brought(fact,revision) SELECT h.fact,h.revision FROM upgrade_vector_holds h JOIN memory_facts f ON f.id=h.fact AND f.revision=h.revision
         WHERE true ON CONFLICT(fact) DO UPDATE SET revision=excluded.revision")
        .execute(&mut *db)
        .await?;
    // Read as they stand, readable now or not: a switch thrown later does not make them new.
    let brought: Vec<i64> = sqlx::query_scalar(
        "SELECT f.number FROM memory_upkeep_brought b JOIN memory_facts f ON f.id=b.fact AND f.revision=b.revision ORDER BY f.number",
    )
    .fetch_all(&mut *db)
    .await?;
    for some in brought.chunks(FACTS) {
        let found = facts::all(db, some).await?;
        facts::checkpoint(db, &found.values().collect::<Vec<_>>()).await?;
    }
    profiles::settled(db, &brought.into_iter().collect()).await?;
    sqlx::query("DELETE FROM memory_distill_unread WHERE fact IN(SELECT h.fact FROM upgrade_vector_holds h JOIN memory_facts f ON f.id=h.fact AND f.revision=h.revision)")
        .execute(&mut *db)
        .await?;
    reached(db, dream_slots, reflection_slots, now).await
}

/// The nights and hours the earlier installation used up, and the ones reached by `now`, count as run.
pub(crate) async fn reached(
    db: &mut SqliteConnection,
    dream_slots: &[String],
    reflection_slots: &[String],
    now: i64,
) -> Result<()> {
    let settings = settings::get();
    let now: DateTime<Utc> = DateTime::from_timestamp_millis(now).ok_or("time outside calendar")?;
    let night = slot(now, &settings.dream.zone, &[settings.dream.hour])?;
    let hour = slot(now, settings.reflection.zone(), &settings.reflection.hours)?;
    for (kind, slots, reached) in [
        ("dream", dream_slots, night),
        ("reflection", reflection_slots, hour),
    ] {
        for slot in slots.iter().chain([&reached]) {
            let id = new_id(db).await?;
            sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,state,phase,completed_at) VALUES(?,'python-upgrade',?,?,'completed','finish',CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING")
                .bind(id).bind(kind).bind(slot).execute(&mut *db).await?;
        }
    }
    Ok(())
}
