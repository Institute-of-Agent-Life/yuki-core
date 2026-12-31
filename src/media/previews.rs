//! The still picture a platform gives with an animated or video sticker (upstream `prepared_preview`). It is what a
//! model sees of one, and it lives exactly as long as the original it belongs to.
use super::{Change, Snapshot, handles, mime, write};
use crate::{Result, host::gateway_media, store::Store};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

/// Takes the previews out of a gateway's segments: which segment, and the platform's name for the picture.
pub(crate) fn take(segments: &mut Value) -> Result<Vec<(i64, String)>> {
    let mut found = Vec::new();
    for (index, segment) in segments.as_array_mut().into_iter().flatten().enumerate() {
        let Some(sticker) = segment.get_mut("sticker").and_then(Value::as_object_mut) else {
            continue;
        };
        if let Some(preview) = sticker.remove("preview") {
            let origin = preview
                .as_str()
                .filter(|s| !s.is_empty() && s.len() <= 4096)
                .ok_or("invalid sticker preview")?;
            found.push((i64::try_from(index)?, origin.to_owned()));
        }
    }
    Ok(found)
}

pub(crate) async fn record(
    conn: &mut SqliteConnection,
    event: i64,
    previews: &[(i64, String)],
) -> Result<()> {
    for (segment, origin) in previews {
        sqlx::query(
            "INSERT INTO sticker_previews(event,slot,origin)
             SELECT s.event,s.slot,? FROM media_sources s JOIN sticker_sources t ON t.event=s.event AND t.slot=s.slot
             WHERE s.event=? AND s.segment=? AND s.state NOT IN('expired','erased')",
        )
        .bind(origin)
        .bind(event)
        .bind(segment)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// Gives a message the attachments its edit has. One that the edit left as it was stays what it is, with its bytes, its
/// still picture and the time they last. Another one, or one with another still picture, is new. What waited to be
/// collected and is gone no longer does. The account that received the edit received the message, from the same sender
/// in the same chat. An edit that says what is quoted (`quotes`) has that quote's attachments, and no earlier one's.
pub(crate) async fn edited(
    conn: &mut SqliteConnection,
    event: i64,
    previews: &[(i64, String)],
    quotes: bool,
) -> Result<()> {
    sqlx::query(
        "UPDATE sticker_sources SET state='erased',summary='' WHERE state='queued' AND event IN(
           SELECT o.id FROM events e JOIN event_locators l ON l.event_id=e.id AND l.receiver=e.bot_stage
           JOIN event_locators p ON p.receiver=l.receiver AND p.native_id=l.native_id AND p.event_id<e.id
           JOIN events o ON o.id=p.event_id AND o.entry_id=e.entry_id AND o.account_id=e.account_id
           WHERE e.id=?1 AND json_extract(e.envelope,'$.kind')='edit')
         AND NOT EXISTS(SELECT 1 FROM media_sources s JOIN events e ON e.id=?1
           JOIN json_each(e.envelope,'$.segments') part ON json_extract(part.value,'$.reference')=s.origin
           WHERE s.event=sticker_sources.event AND s.slot=sticker_sources.slot)",
    )
    .bind(event)
    .execute(&mut *conn)
    .await?;
    let original: Option<i64> = sqlx::query_scalar(
        "SELECT o.id FROM events e JOIN event_locators l ON l.event_id=e.id AND l.receiver=e.bot_stage
         JOIN event_locators p ON p.receiver=l.receiver AND p.native_id=l.native_id AND p.event_id<e.id
         JOIN events o ON o.id=p.event_id AND o.entry_id=e.entry_id AND o.account_id=e.account_id
          AND json_extract(o.envelope,'$.kind')='message'
         WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=o.id) ORDER BY o.id LIMIT 1",
    )
    .bind(event)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(original) = original else {
        return Ok(());
    };
    let answered: Vec<(i64, i64)> = sqlx::query_as(
        "SELECT source,source_slot FROM media_handles h WHERE event=?
         AND NOT EXISTS(SELECT 1 FROM own_media_handles o WHERE o.event=h.event AND o.slot=h.slot)
         AND NOT(? AND EXISTS(SELECT 1 FROM quoted_media q WHERE q.event=h.source AND q.slot=h.source_slot)) ORDER BY slot",
    )
    .bind(original)
    .bind(quotes)
    .fetch_all(&mut *conn)
    .await?;
    // Once an original has expired, only its message still says which one it was. Its still picture went with it.
    let own: Vec<(i64, Option<String>)> = sqlx::query_as(
        "SELECT p.slot,(SELECT found FROM (SELECT json_array(h.source,h.source_slot) AS found,h.slot,h.slot=p.slot AS same
           FROM own_media_handles h
           JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot
           LEFT JOIN sticker_previews v ON v.event=s.event AND v.slot=s.slot
           WHERE h.event=?2 AND s.kind=p.kind AND s.state!='erased'
            AND p.origin=coalesce(s.origin,(SELECT json_extract(e.envelope,'$.segments['||s.segment||'].reference') FROM events e WHERE e.id=s.event)) AND (s.state='expired'
            OR v.origin IS (SELECT json_extract(g.value,'$[1]') FROM json_each(?3) g WHERE json_extract(g.value,'$[0]')=p.segment)))
           ORDER BY same DESC,slot LIMIT 1)
         FROM media_positions p WHERE p.event=?1 AND p.tag='media' AND p.kind IN('image','video','file','record','audio')
         ORDER BY p.slot",
    )
    .bind(event)
    .bind(original)
    .bind(serde_json::to_string(previews)?)
    .fetch_all(&mut *conn)
    .await?;
    let first: i64 =
        sqlx::query_scalar("SELECT coalesce(max(slot)+1,0) FROM media_positions WHERE event=?")
            .bind(event)
            .fetch_one(&mut *conn)
            .await?;
    sqlx::query("INSERT INTO media_edits(event,original) VALUES(?,?)")
        .bind(event)
        .bind(original)
        .execute(&mut *conn)
        .await?;
    let mut now = Vec::new();
    for (slot, same) in own {
        let source = match same {
            Some(same) => serde_json::from_str(&same)?,
            None => {
                sqlx::query(
                    "INSERT INTO media_sources(event,slot,segment,stage,kind,origin)
                     SELECT event,slot,segment,stage,kind,origin FROM media_positions WHERE event=? AND slot=?",
                )
                .bind(event)
                .bind(slot)
                .execute(&mut *conn)
                .await?;
                (event, slot)
            }
        };
        now.push((slot, source));
    }
    now.extend((first..).zip(answered));
    let quoted: Vec<(i64, Option<String>)> = sqlx::query_as(
        "SELECT q.slot,(SELECT json_array(h.source,h.source_slot) FROM media_handles h
           JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot
           JOIN events b ON b.id=s.event JOIN json_each(b.envelope,'$.segments') r ON json_extract(r.value,'$.type')='reply'
           JOIN json_each(r.value,'$.snapshot.media') m
            ON json_extract(m.value,'$.slot')=s.segment-json_array_length(b.envelope,'$.segments')
           WHERE h.event=?2 AND s.kind=q.kind AND s.state!='erased' AND json_extract(m.value,'$.reference')=q.origin ORDER BY h.slot LIMIT 1)
         FROM quoted_media q WHERE ?3 AND q.event=?1 AND q.kind IN('image','video','file','record','audio') ORDER BY q.slot",
    )
    .bind(event)
    .bind(original)
    .bind(quotes)
    .fetch_all(&mut *conn)
    .await?;
    for (slot, same) in quoted {
        let source = match same {
            Some(same) => serde_json::from_str(&same)?,
            None => {
                sqlx::query(
                    "INSERT INTO media_sources(event,slot,segment,stage,kind,origin)
                     SELECT event,slot,segment,stage,kind,origin FROM quoted_media WHERE event=? AND slot=?",
                )
                .bind(event)
                .bind(slot)
                .execute(&mut *conn)
                .await?;
                (event, slot)
            }
        };
        now.push((slot, source));
    }
    record(conn, event, previews).await?;
    sqlx::query("DELETE FROM media_handles WHERE event=?1 OR event IN(SELECT event FROM media_edits WHERE original=?1)")
        .bind(original)
        .execute(&mut *conn)
        .await?;
    for (slot, source) in now {
        sqlx::query(
            "INSERT INTO media_handles(event,slot,source,source_slot)
             SELECT ?1,?2,?3,?4 UNION ALL SELECT event,?2,?3,?4 FROM media_edits WHERE original=?1",
        )
        .bind(original)
        .bind(slot)
        .bind(source.0)
        .bind(source.1)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// The proof of an original, turned into the one of its preview. An error when it has none.
pub(crate) async fn proof(conn: &mut SqliteConnection, original: &Value) -> Result<Value> {
    if !matches!(original["state"].as_str(), Some("unprepared" | "cached")) {
        return Err("original attachment unavailable".into());
    }
    let (origin, digest): (String, Option<String>) = sqlx::query_as(
        "SELECT origin,digest FROM sticker_previews WHERE event=? AND slot=? AND origin IS NOT NULL",
    )
    .bind(original["source"].as_i64())
    .bind(original["slot"].as_i64())
    .fetch_optional(conn)
    .await?
    .ok_or("sticker preview unavailable")?;
    let mut proof = original.clone();
    proof["origin"] = json!(origin);
    proof["kind"] = json!("image");
    proof["digest"] = json!(digest);
    Ok(proof)
}

/// The preview of the sticker at `source`, fetched once. None when the platform gave none.
pub(crate) async fn of(
    store: &Store,
    reader: Option<(String, String)>,
    handle: (i64, i64),
    source: (i64, i64),
) -> Result<Option<Snapshot>> {
    let found: Option<Option<String>> = sqlx::query_scalar(
        "SELECT digest FROM sticker_previews WHERE event=? AND slot=? AND origin IS NOT NULL",
    )
    .bind(source.0)
    .bind(source.1)
    .fetch_optional(store.readers())
    .await?;
    let data = match found {
        None => return Ok(None),
        Some(Some(digest)) => {
            let bytes: Vec<u8> =
                sqlx::query_scalar("SELECT bytes FROM media_objects WHERE digest=?")
                    .bind(&digest)
                    .fetch_one(store.readers())
                    .await?;
            let kept = Snapshot::new(bytes)?;
            if kept.digest != digest {
                return Err("sticker preview changed".into());
            }
            kept
        }
        Some(None) => {
            let (data, gate) =
                gateway_media::fetch_preview(store, reader, handle.0, handle.1).await?;
            let data = data.snapshot().await?;
            if !mime(&data).starts_with("image/") {
                return Err("sticker preview is no picture".into());
            }
            let kept = Snapshot::new(data.data.clone())?;
            let change = Change::Preview { source, gate, data };
            write(store, change).await?;
            kept
        }
    };
    Ok(Some(data))
}

pub(super) async fn keep(
    conn: &mut SqliteConnection,
    (event, slot): (i64, i64),
    gate: &gateway_media::Gate,
    data: &Snapshot,
) -> Result<Value> {
    gate.recheck(conn).await?;
    handles::store_blob(conn, data).await?;
    let digest: Option<String> = sqlx::query_scalar(
        "UPDATE sticker_previews SET digest=coalesce(digest,?),mime=coalesce(mime,?)
         WHERE event=? AND slot=? AND origin IS NOT NULL RETURNING digest",
    )
    .bind(&data.digest)
    .bind(mime(data))
    .bind(event)
    .bind(slot)
    .fetch_one(conn)
    .await?;
    if digest.as_deref() != Some(&data.digest) {
        return Err("immutable cached bytes conflict".into());
    }
    Ok(Value::Null)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_preview_is_taken_from_its_own_segment_only() {
        let mut segments = json!([{"type":"text","text":"x"},
            {"type":"media","kind":"file","reference":"o","sticker":{"summary":"笑","preview":"p"}},
            {"type":"media","kind":"image","reference":"q","sticker":{}}]);
        assert_eq!(take(&mut segments).unwrap(), [(1, "p".to_owned())]);
        assert_eq!(segments[1]["sticker"], json!({"summary":"笑"}));
        let mut wrong = json!([{"sticker":{"preview":7}}]);
        assert!(take(&mut wrong).is_err());
    }
}
