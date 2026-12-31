//! The original of a sticker somebody sent, for Yuki's own collection. Nobody has to have spoken to
//! her: the picture is fetched from the account that received it and kept as every original is.
use super::{Bound, Change, Snapshot, handles, mime, runtime, write};
use crate::{Result, gateway::qq::Hub, store::Store};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// The original as it stands now, readable only while its message, its receiving account and its
/// conversation are.
pub(crate) async fn proof(conn: &mut SqliteConnection, event: i64, slot: i64) -> Result<Value> {
    let r = sqlx::query(
        "SELECT s.stage,s.segment,s.kind,s.origin,s.state,s.digest,s.expires FROM media_sources s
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
        "segment":r.try_get::<i64,_>("segment")?,"state":r.try_get::<String,_>("state")?,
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
        let kept = Snapshot::new(bytes)?;
        if kept.digest != digest {
            return Err("sticker_original_changed".into());
        }
        return Ok(kept);
    }
    let mut found = found;
    let data = if hosted {
        // A gateway that did not say which application received it hands out no original, ever.
        let bound: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM gateway_media_origins WHERE event=?)")
                .bind(event)
                .fetch_one(store.readers())
                .await?;
        if !bound {
            return Err("sticker_original_unbound".into());
        }
        let (data, gate) = crate::host::gateway_media::fetch(store, None, event, slot).await?;
        found["gateway_fetch"] = serde_json::to_value(gate)?;
        data
    } else {
        // The cap on what a vision model reads does not keep a sticker out of the collection.
        let bound = Bound::of("sticker");
        runtime(store)?.receive(store, hub, &found, bound).await?
    };
    if !mime(&data).starts_with("image/") && !(hosted && animation(&data.data)) {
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

/// Telegram's animated and video stickers: gzipped Lottie, and WebM.
fn animation(data: &[u8]) -> bool {
    data.starts_with(&[0x1f, 0x8b]) || data.starts_with(&[0x1a, 0x45, 0xdf, 0xa3])
}

pub(super) async fn keep(
    conn: &mut SqliteConnection,
    event: i64,
    slot: i64,
    proved: &Value,
    data: &Snapshot,
) -> Result<Value> {
    let mut proved = proved.clone();
    let gate = proved
        .as_object_mut()
        .and_then(|proved| proved.remove("gateway_fetch"));
    let mut via = "original_receiver";
    if let Some(gate) = gate {
        let gate: crate::host::gateway_media::Gate = serde_json::from_value(gate)?;
        gate.recheck(conn).await?;
        via = "gateway.media";
    }
    let current = proof(conn, event, slot).await?;
    if let Some(digest) = current["digest"].as_str() {
        // A turn looked at it meanwhile.
        return if digest == data.digest {
            Ok(Value::Null)
        } else {
            Err("immutable cached bytes conflict".into())
        };
    }
    if current != proved {
        return Err("sticker_source_changed".into());
    }
    handles::store_blob(conn, data).await?;
    sqlx::query("UPDATE media_sources SET digest=?1,mime=?2,expires=min(coalesce(expires,?3),?3),acquired_via=?6,state='cached' WHERE event=?4 AND slot=?5 AND state='unprepared'")
        .bind(&data.digest)
        .bind(mime(data))
        .bind(handles::now()?.checked_add(handles::LIFETIME).ok_or("media expiry overflow")?)
        .bind(event)
        .bind(slot)
        .bind(via)
        .execute(conn)
        .await?;
    Ok(Value::Null)
}
