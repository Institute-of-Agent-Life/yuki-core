use super::blob::Snapshot;
use crate::{Result, history::query, identity::new_id, runtime::effects};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
pub const LIFETIME: i64 = 24 * 60 * 60 * 1000;
pub fn now() -> Result<i64> {
    Ok(i64::try_from(
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_millis(),
    )?)
}
/// Upstream `sticker_index_candidate`.
pub(crate) fn sticker_index(platform: &str, digest: &str) -> String {
    let id = crate::model::drawing::url_uuid(&format!("yuki:sticker:{platform}:{digest}"));
    format!("/workspace/stickers/{platform}/index/{id}.json")
}
/// Where the originals of a message are, as the file tools take it (upstream `cache_directory`). The Host keeps them itself:
/// `copy::source` reads such a path as the attachment it names.
pub(crate) const CACHE: &str = "/inputs/media-cache/v1/";
/// Upstream `cache_name`.
pub(crate) fn cache_name(slot: i64, digest: &str, mime: &str) -> String {
    let extension = match mime {
        "image/png" => "png",
        "image/jpeg" => "jpg",
        "image/gif" => "gif",
        "image/webp" => "webp",
        "video/mp4" => "mp4",
        "video/webm" => "webm",
        _ => "bin",
    };
    format!("{slot}-{digest}.{extension}")
}
pub async fn display(conn: &mut SqliteConnection, event: i64) -> Result<Vec<Value>> {
    let rows = sqlx::query(
        "SELECT h.slot,h.source,EXISTS(SELECT 1 FROM own_media_handles o WHERE o.event=h.event AND o.slot=h.slot) AS own,
          s.segment,s.kind,s.state,s.expires,s.digest,t.platform,t.summary
         FROM media_handles h JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot
         LEFT JOIN sticker_sources t ON t.event=s.event AND t.slot=s.slot
         WHERE h.event=? AND s.state!='erased' ORDER BY h.slot",
    )
    .bind(event)
    .fetch_all(conn)
    .await?;
    let at = now()?;
    Ok(rows
        .iter()
        .map(|r| {
            let source: i64 = r.get("source");
            let past = r.get::<Option<i64>, _>("expires").is_some_and(|v| v <= at);
            let mut item = json!({"attachment_index":r.get::<i64,_>("slot"),"source_event":source,
                "segment_index":r.get::<i64,_>("segment"),"type":r.get::<String,_>("kind"),
                "state":if past {"expired"} else {r.get("state")}});
            if let Some(platform) = r.get::<Option<String>, _>("platform") {
                item["is_sticker"] = json!(true);
                let summary: String = r.get("summary");
                if !summary.is_empty() {
                    item["summary"] = json!(summary);
                }
                // Where the collection keeps its tags once it has it. Nothing says that it does yet.
                if r.get::<bool, _>("own")
                    && let Some(digest) = r.get::<Option<String>, _>("digest")
                {
                    item["sticker_index_candidate"] = json!(sticker_index(&platform, &digest));
                }
            }
            item
        })
        .collect())
}
pub async fn original(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    event: i64,
    slot: i64,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, true).await?;
    let scope = query::scope(conn, exec, actor).await?;
    let r=sqlx::query("SELECT s.*,e.entry_id,h.slot AS handle FROM media_handles h JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot
        JOIN events e ON e.id=s.event JOIN events current ON current.id=h.event JOIN assignments stage ON stage.id=s.stage
        WHERE h.event=?1 AND h.slot=?2 AND stage.status='active' AND s.state!='erased' AND current.entry_id=e.entry_id
        AND e.entry_id IN(SELECT value FROM json_each(?3)) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source IN(h.event,s.event))").bind(event).bind(slot).bind(serde_json::to_string(&scope.entries)?).fetch_optional(&mut *conn).await?
        .ok_or_else(crate::tools::copy::no_attachment)?;
    if r.get::<Option<&str>, _>("acquired_via") == Some("gateway.media") {
        crate::host::gateway_media::cached_authority(conn, r.get("event")).await?;
    }
    let expires = r.try_get::<Option<i64>, _>("expires")?;
    let at = now()?;
    let state = r.try_get::<String, _>("state")?;
    Ok(
        json!({"source":r.get::<i64,_>("event"),"slot":r.get::<i64,_>("slot"),"handle":r.get::<i64,_>("handle"),"segment":r.get::<i64,_>("segment"),"stage":r.get::<String,_>("stage"),"kind":r.get::<String,_>("kind"),"origin":r.get::<Option<String>,_>("origin"),"digest":r.get::<Option<String>,_>("digest"),"mime":r.get::<Option<String>,_>("mime"),"expires":expires,"state":if expires.is_some_and(|n|n<=at){"expired"}else{&state}}),
    )
}
pub async fn cache(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    event: i64,
    slot: i64,
    proof: &Value,
    data: &Snapshot,
) -> Result<Value> {
    if let Some(value) = proof.get("gateway_fetch") {
        let gate: crate::host::gateway_media::Gate = serde_json::from_value(value.clone())?;
        gate.recheck(conn).await?;
    }
    let mime = super::mime(data);
    let current = original(conn, exec, actor, event, slot).await?;
    for name in ["source", "slot", "stage", "origin", "kind"] {
        if current[name] != proof[name] {
            return Err("attachment source changed during acquisition".into());
        }
    }
    if current["state"] == "expired" {
        return Err("original attachment expired".into());
    }
    if current["state"] == "cached" {
        if current["digest"] != data.digest {
            return Err("immutable cached bytes conflict".into());
        }
        return Ok(current);
    }
    store_blob(conn, data).await?;
    let changed = sqlx::query("UPDATE media_sources SET digest=?1,mime=?2,expires=min(coalesce(expires,?3),?3),acquired_via=?4,state='cached' WHERE event=?5 AND slot=?6 AND state='unprepared'")
        .bind(&data.digest).bind(mime).bind(now()?.checked_add(LIFETIME).ok_or("media expiry overflow")?).bind(proof["acquired_via"].as_str()).bind(current["source"].as_i64()).bind(current["slot"].as_i64()).execute(&mut *conn).await?.rows_affected();
    if changed != 1 {
        return Err("attachment source changed before storage".into());
    }
    original(conn, exec, actor, event, slot).await
}
pub(super) async fn store_blob(conn: &mut SqliteConnection, data: &Snapshot) -> Result<()> {
    sqlx::query(
        "INSERT INTO media_objects(digest,size,bytes) VALUES(?,?,?) ON CONFLICT(digest) DO NOTHING",
    )
    .bind(&data.digest)
    .bind(i64::try_from(data.data.len())?)
    .bind(&data.data)
    .execute(conn)
    .await?;
    Ok(())
}
/// Keeps a paid picture for the call that drew it, even one cancelled since: the caller has
/// checked that its source was not erased.
pub(crate) async fn keep_drawn(
    conn: &mut SqliteConnection,
    exec: &str,
    op: &str,
    filename: &str,
    data: &Snapshot,
) -> Result<String> {
    let id = new_id(conn).await?;
    store_blob(conn, data).await?;
    sqlx::query("INSERT INTO media_versions VALUES(?,?,?,NULL,NULL,?,?,?,?,'image',?)")
        .bind(&id)
        .bind(exec)
        .bind(op)
        .bind(&data.digest)
        .bind(i64::try_from(data.data.len())?)
        .bind(filename)
        .bind(super::mime(data))
        .bind(op)
        .execute(conn)
        .await?;
    Ok(id)
}
pub struct Version<'a> {
    pub exec: &'a str,
    pub actor: &'a str,
    pub op: &'a str,
    pub requested: Option<&'a str>,
    pub basis: &'a str,
    pub filename: &'a str,
    pub kind: &'a str,
    pub mime: &'a str,
    pub source: Option<(i64, i64)>,
}
pub async fn version(
    conn: &mut SqliteConnection,
    v: &Version<'_>,
    data: &Snapshot,
) -> Result<Value> {
    effects::authorize(conn, v.exec, v.actor, true).await?;
    if !matches!(v.kind, "image" | "file")
        || v.op.trim().is_empty()
        || v.filename.is_empty()
        || v.filename
            .chars()
            .any(|c| c.is_control() || matches!(c, '/' | '\\' | ':'))
        || v.filename == "."
        || v.filename == ".."
    {
        return Err("invalid immutable version name or kind".into());
    }
    if let Some((event, slot)) = v.source {
        let source = original(conn, v.exec, v.actor, event, slot).await?;
        if source["state"] != "cached" || source["digest"] != data.digest {
            return Err("original cached version unavailable".into());
        }
        sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
            .bind(v.exec)
            .bind(event)
            .execute(&mut *conn)
            .await?;
        sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
            .bind(v.exec)
            .bind(source["source"].as_i64())
            .execute(&mut *conn)
            .await?;
    }
    let old=sqlx::query("SELECT id,digest,filename,kind,source,source_slot,basis FROM media_versions WHERE execution=? AND operation=?").bind(v.exec).bind(v.op).fetch_optional(&mut *conn).await?;
    let id = if let Some(r) = old {
        if r.get::<String, _>("basis") != v.basis
            || r.get::<Option<String>, _>("digest").as_deref() != Some(&data.digest)
            || r.get::<String, _>("filename") != v.filename
            || r.get::<String, _>("kind") != v.kind
            || r.get::<Option<i64>, _>("source")
                .zip(r.get::<Option<i64>, _>("source_slot"))
                != v.source
        {
            return Err("immutable operation already selected another version".into());
        }
        r.get::<String, _>("id")
    } else {
        if let Some(id) = v.requested
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT 1 FROM social_media_bindings WHERE id=?)",
            )
            .bind(id)
            .fetch_one(&mut *conn)
            .await?
        {
            return Err(
                "legacy binding has no verified bytes; create a new immutable version".into(),
            );
        }
        let id = match v.requested {
            Some(id) if !id.is_empty() => id.into(),
            Some(_) => return Err("empty version id".into()),
            None => new_id(conn).await?,
        };
        store_blob(conn, data).await?;
        sqlx::query("INSERT INTO media_versions VALUES(?,?,?,?,?,?,?,?,?,?,?)")
            .bind(&id)
            .bind(v.exec)
            .bind(v.op)
            .bind(v.source.map(|s| s.0))
            .bind(v.source.map(|s| s.1))
            .bind(&data.digest)
            .bind(i64::try_from(data.data.len())?)
            .bind(v.filename)
            .bind(v.mime)
            .bind(v.kind)
            .bind(v.basis)
            .execute(conn)
            .await?;
        id
    };
    Ok(
        json!({"artifact_id":id,"sha256":data.digest,"bytes":data.data.len(),"filename":v.filename,"kind":v.kind,"mime":v.mime}),
    )
}
/// How long a protocol object nothing owns is kept, in milliseconds.
const PROTOCOL_GRACE: i64 = 86_400_000;
pub async fn expire(conn: &mut SqliteConnection, at: i64) -> Result<Value> {
    let expired = sqlx::query(
        "UPDATE media_sources SET state='expired',digest=NULL,origin=NULL WHERE state='cached' AND expires<=?",
    )
    .bind(at)
    .execute(&mut *conn)
    .await?
    .rows_affected();
    // A turn keeps what it looked at until it is over, whatever became of the original (upstream archives a Work's
    // pictures). A forgotten one is gone at once.
    sqlx::query(
        "UPDATE media_reads SET digest=NULL WHERE digest IS NOT NULL AND EXISTS(SELECT 1 FROM media_sources s
          WHERE s.event=media_reads.source AND s.slot=media_reads.slot AND (s.state='erased' OR s.state='expired'
           AND NOT EXISTS(SELECT 1 FROM executions x WHERE x.id=media_reads.execution AND x.state IN('pending','running'))))",
    )
    .execute(&mut *conn)
    .await?;
    sqlx::query("UPDATE client_uploads SET digest=NULL WHERE digest IS NOT NULL AND expires<=?")
        .bind(at / 1000)
        .execute(&mut *conn)
        .await?;
    let freed = sqlx::query(
        "DELETE FROM media_objects WHERE digest NOT IN(SELECT digest FROM live_media_digests)",
    )
    .execute(&mut *conn)
    .await?
    .rows_affected();
    // Protocol objects nothing owns: no timeline holds them and no paid request was shown them. They stay for a day
    // after they were last written, the newest first and only while the store's limit has room for them; what came of
    // an erased source goes at once.
    let protocol = sqlx::query(
        "DELETE FROM work_protocol_objects WHERE digest IN(
          WITH free(digest,prepared,upto) AS(
            SELECT o.digest,o.prepared,sum(o.bytes) OVER(ORDER BY o.prepared DESC,o.digest) FROM work_protocol_objects o
            WHERE NOT EXISTS(SELECT 1 FROM work_protocol_refs r WHERE r.object=o.digest)),
          owned(bytes) AS(SELECT coalesce(sum(o.bytes),0) FROM work_protocol_objects o
            WHERE EXISTS(SELECT 1 FROM work_protocol_refs r WHERE r.object=o.digest)),
          gone(execution) AS(SELECT x.id FROM executions x JOIN invalidated_sources i ON i.source=x.source
            UNION SELECT d.execution FROM main_dependencies d JOIN invalidated_sources i ON i.source=d.event)
          SELECT digest FROM free WHERE prepared<?1 OR upto+(SELECT bytes FROM owned)>?2
           OR digest IN(SELECT e.object FROM work_delegation_events e JOIN work_nodes w ON w.id=e.work
             WHERE w.owner_execution IN(SELECT execution FROM gone) OR EXISTS(SELECT 1 FROM work_sources s
              JOIN invalidated_sources i ON i.source=s.event WHERE s.work=w.id)))",
    )
    .bind(at - PROTOCOL_GRACE)
    .bind(crate::settings::get().work.protocol_bytes)
    .execute(conn)
    .await?
    .rows_affected();
    Ok(
        json!({"expired":expired,"unreferenced_blobs_removed":freed,"protocol_objects_removed":protocol}),
    )
}
