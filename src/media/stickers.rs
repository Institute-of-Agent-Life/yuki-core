//! The original of a sticker somebody sent, for Yuki's own collection. Nobody has to have spoken to
//! her: the picture is fetched from the account that received it and kept as every original is.
use super::{
    Bound, Change, handles, mime_bytes, runtime,
    streamed::{Arrived, Stored},
    write,
};
use crate::{Result, gateway::qq::Hub, store::Store};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::io::Read;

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

pub(crate) async fn original(store: &Store, hub: &Hub, event: i64, slot: i64) -> Result<Stored> {
    let hosted = {
        let mut conn = store.readers().acquire().await?;
        crate::host::gateway_media::hosted(&mut conn, event).await?
    };
    let (_, kept) = known(store, hosted, event, slot).await?;
    if let Some(kept) = kept {
        return Ok(kept);
    }
    let _turn = super::fetching(event, slot).await;
    let (mut found, kept) = known(store, hosted, event, slot).await?;
    if let Some(kept) = kept {
        return Ok(kept);
    }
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
    if !(mime_bytes(&data.head).starts_with("image/") || hosted && animation(&data.head)) {
        return Err("sticker_not_an_image".into());
    }
    let digest = data.digest.clone();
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
    stored(store, &digest).await
}

/// The proof of an original, and its bytes if they are here. Those a gateway fetched are read only while that
/// gateway may still give them (as `handles::original` has it).
async fn known(
    store: &Store,
    hosted: bool,
    event: i64,
    slot: i64,
) -> Result<(Value, Option<Stored>)> {
    let found = {
        let mut conn = store.readers().acquire().await?;
        let found = proof(&mut conn, event, slot).await?;
        if hosted && found["digest"].is_string() {
            crate::host::gateway_media::cached_authority(&mut conn, event).await?;
        }
        found
    };
    let kept = match found["digest"].as_str() {
        Some(digest) => Some(stored(store, digest).await?),
        None => None,
    };
    Ok((found, kept))
}

async fn stored(store: &Store, digest: &str) -> Result<Stored> {
    Stored::find(store, digest)
        .await?
        .ok_or_else(|| "sticker_original_unavailable".into())
}

/// Telegram's animated and video stickers: gzipped Lottie, and WebM.
fn animation(data: &[u8]) -> bool {
    data.starts_with(&[0x1f, 0x8b]) || data.starts_with(&[0x1a, 0x45, 0xdf, 0xa3])
}

/// What a Telegram animation says of itself. None when the bytes are no such animation, whatever they are called.
pub(super) fn lottie(data: &[u8]) -> Option<Value> {
    /// More than any real one unpacks to.
    const MOST: u64 = 16 * 1024 * 1024;
    #[derive(serde::Deserialize)]
    struct Lottie {
        #[serde(rename = "v")]
        _version: serde::de::IgnoredAny,
        #[serde(rename = "layers")]
        _layers: serde::de::IgnoredAny,
        #[serde(default)]
        w: Value,
        #[serde(default)]
        h: Value,
    }
    if !data.starts_with(&[0x1f, 0x8b]) {
        return None;
    }
    let unpacked = flate2::read::GzDecoder::new(data).take(MOST);
    let found: Lottie = serde_json::from_reader(std::io::BufReader::new(unpacked)).ok()?;
    let side = |value: Value| {
        if value.is_number() {
            value
        } else {
            Value::Null
        }
    };
    Some(json!({"format":"TGS","width":side(found.w),"height":side(found.h)}))
}

pub(super) async fn keep(
    conn: &mut SqliteConnection,
    event: i64,
    slot: i64,
    proved: &Value,
    data: &Arrived,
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
    data.store(conn).await?;
    sqlx::query("UPDATE media_sources SET digest=?1,mime=?2,expires=min(coalesce(expires,?3),?3),acquired_via=?6,state='cached' WHERE event=?4 AND slot=?5 AND state='unprepared'")
        .bind(&data.digest)
        .bind(mime_bytes(&data.head))
        .bind(handles::now()?.checked_add(handles::LIFETIME).ok_or("media expiry overflow")?)
        .bind(event)
        .bind(slot)
        .bind(via)
        .execute(conn)
        .await?;
    Ok(Value::Null)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn an_animation_is_known_by_its_content() {
        let packed = |text: &str| {
            let mut gzip = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
            gzip.write_all(text.as_bytes()).unwrap();
            gzip.finish().unwrap()
        };
        let real = packed(r#"{"v":"5","fr":60,"w":512,"h":256,"layers":[{"w":1}]}"#);
        assert_eq!(
            lottie(&real),
            Some(json!({"format":"TGS","width":512,"height":256}))
        );
        for other in [
            packed("a plain log"),
            packed(r#"{"v":"5"}"#),
            b"\x1f\x8b\x08".to_vec(),
            b"plain".to_vec(),
        ] {
            assert_eq!(lottie(&other), None);
        }
    }
}
