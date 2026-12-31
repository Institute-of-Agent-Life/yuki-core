//! The original of a sticker somebody sent, for Yuki's own collection. Nobody has to have spoken to
//! her: the picture is fetched from the account that received it and kept as every original is.
use super::{Change, Snapshot, handles, mime, runtime, write};
use crate::{Result, gateway::qq::Hub, store::Store};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// The original as it stands now, readable only while its message, its receiving account and its
/// conversation are.
async fn proof(conn: &mut SqliteConnection, event: i64, slot: i64) -> Result<Value> {
    let r = sqlx::query(
        "SELECT s.stage,s.kind,s.origin,s.state,s.digest,s.expires FROM media_sources s
         JOIN events e ON e.id=s.event JOIN entries d ON d.id=e.entry_id AND d.closed_at IS NULL
         JOIN assignments b ON b.id=s.stage AND b.status='active'
         WHERE s.event=? AND s.slot=? AND s.state!='erased'
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=s.event)",
    )
    .bind(event)
    .bind(slot)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("sticker_source_removed")?;
    let past = r
        .try_get::<Option<i64>, _>("expires")?
        .is_some_and(|at| handles::now().is_ok_and(|now| at <= now));
    if past || r.try_get::<&str, _>("state")? == "expired" {
        return Err("sticker_original_expired".into());
    }
    Ok(
        json!({"source":event,"slot":slot,"stage":r.try_get::<String,_>("stage")?,"kind":r.try_get::<String,_>("kind")?,
        "origin":r.try_get::<Option<String>,_>("origin")?,"digest":r.try_get::<Option<String>,_>("digest")?}),
    )
}

pub(crate) async fn original(store: &Store, hub: &Hub, event: i64, slot: i64) -> Result<Snapshot> {
    let (found, hosted) = {
        let mut conn = store.readers().acquire().await?;
        (
            proof(&mut conn, event, slot).await?,
            crate::host::gateway_media::hosted(&mut conn, event).await?,
        )
    };
    if let Some(digest) = found["digest"].as_str() {
        let bytes: Vec<u8> = sqlx::query_scalar("SELECT bytes FROM media_objects WHERE digest=?")
            .bind(digest)
            .fetch_one(store.readers())
            .await?;
        return Snapshot::new(bytes);
    }
    if hosted {
        // An installed gateway hands its originals to a turn only.
        return Err("sticker_original_unavailable".into());
    }
    let data = runtime(store)?.receive(store, hub, &found).await?;
    if !mime(&data).starts_with("image/") {
        return Err("sticker_not_an_image".into());
    }
    let kept = Snapshot::new(data.data.clone())?;
    write(
        store,
        Change::Original {
            event,
            slot,
            proof: found,
            data,
        },
    )
    .await?;
    Ok(kept)
}

pub(super) async fn keep(
    conn: &mut SqliteConnection,
    event: i64,
    slot: i64,
    proved: &Value,
    data: &Snapshot,
) -> Result<Value> {
    let current = proof(conn, event, slot).await?;
    if let Some(digest) = current["digest"].as_str() {
        // A turn looked at it meanwhile.
        return if digest == data.digest {
            Ok(Value::Null)
        } else {
            Err("immutable cached bytes conflict".into())
        };
    }
    if current != *proved {
        return Err("sticker_source_changed".into());
    }
    handles::store_blob(conn, data).await?;
    sqlx::query("UPDATE media_sources SET digest=?1,mime=?2,expires=min(coalesce(expires,?3),?3),acquired_via='original_receiver',state='cached' WHERE event=?4 AND slot=?5 AND state='unprepared'")
        .bind(&data.digest)
        .bind(mime(data))
        .bind(handles::now()?.checked_add(handles::LIFETIME).ok_or("media expiry overflow")?)
        .bind(event)
        .bind(slot)
        .execute(conn)
        .await?;
    Ok(Value::Null)
}
