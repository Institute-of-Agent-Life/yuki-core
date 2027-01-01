//! Files seen inside a merged forward (upstream `conversation/media_index.py`, `observe_media_slots`): numbered after
//! every attachment the outer message has, so that view_file and copy_file can name them. Nothing is fetched here.
use crate::Result;
use serde::{Deserialize, Serialize};
use sqlx::{Row, SqliteConnection};

#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Observed {
    /// Where the forward it is in stands in the message.
    pub outer: i64,
    pub kind: String,
    /// The same file on every read: the platform signs its address anew each time.
    pub identity: String,
    /// What it is fetched by, or None when the platform gave nothing of the kind.
    pub origin: Option<String>,
    pub onebot: Option<String>,
}

/// The number of each file, in the order given. A file that was not fetched yet keeps the newest address; one that was
/// keeps the one its bytes came from.
pub(crate) async fn observe(
    conn: &mut SqliteConnection,
    event: i64,
    found: &[Observed],
) -> Result<Vec<i64>> {
    let place = sqlx::query(
        "SELECT bot_stage,json_array_length(envelope,'$.segments') AS parts,
          max(coalesce((SELECT max(slot)+1 FROM media_positions WHERE event=?1),0),
              coalesce((SELECT max(slot)+1 FROM media_handles WHERE event=?1),0),
              coalesce((SELECT max(slot)+1 FROM media_sources WHERE event=?1),0)) AS next
         FROM events WHERE id=?1",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    let stage: String = place.try_get("bot_stage")?;
    let parts: i64 = place.try_get("parts")?;
    let mut next: i64 = place.try_get("next")?;
    let mut slots = Vec::with_capacity(found.len());
    for file in found {
        let known: Option<i64> =
            sqlx::query_scalar("SELECT slot FROM forward_media WHERE event=? AND identity=?")
                .bind(event)
                .bind(&file.identity)
                .fetch_optional(&mut *conn)
                .await?;
        if let Some(slot) = known {
            let renewed = sqlx::query(
                "UPDATE media_sources SET origin=? WHERE event=? AND slot=? AND state='unprepared'",
            )
            .bind(&file.origin)
            .bind(event)
            .bind(slot)
            .execute(&mut *conn)
            .await?
            .rows_affected();
            if renewed == 1 {
                sqlx::query("UPDATE forward_media SET onebot=? WHERE event=? AND slot=?")
                    .bind(&file.onebot)
                    .bind(event)
                    .bind(slot)
                    .execute(&mut *conn)
                    .await?;
            }
            slots.push(slot);
            continue;
        }
        sqlx::query(
            "INSERT INTO media_sources(event,slot,segment,stage,kind,origin) VALUES(?,?,?,?,?,?)",
        )
        .bind(event)
        .bind(next)
        .bind(parts + next)
        .bind(&stage)
        .bind(&file.kind)
        .bind(&file.origin)
        .execute(&mut *conn)
        .await?;
        sqlx::query(
            "INSERT INTO forward_media(event,slot,outer_segment,identity,onebot) VALUES(?,?,?,?,?)",
        )
        .bind(event)
        .bind(next)
        .bind(file.outer)
        .bind(&file.identity)
        .bind(&file.onebot)
        .execute(&mut *conn)
        .await?;
        sqlx::query("INSERT INTO media_handles(event,slot,source,source_slot) VALUES(?1,?2,?1,?2)")
            .bind(event)
            .bind(next)
            .execute(&mut *conn)
            .await?;
        slots.push(next);
        next += 1;
    }
    Ok(slots)
}
