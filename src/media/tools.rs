use super::{Change, Snapshot, acquire, handles, write};
use crate::{
    Result,
    gateway::qq::Hub,
    model::wire::Protocol,
    runtime::{effects, main::Config as Profile},
    store::Store,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::HashMap;

/// What a model that takes no pictures is told of one (upstream services/agent_runner.py:484-486).
fn unseen() -> Value {
    json!({"ok":false,"error":UNSEEN,"read":false})
}
pub(crate) const UNSEEN: &str = "image_capability_unavailable";
pub(crate) fn material(data: &Snapshot, content_type: &str, vision: bool) -> Value {
    if content_type == "text/plain" {
        let text = std::str::from_utf8(&data.data).expect("verified text");
        let mut chars = text.chars();
        let page: String = chars.by_ref().take(8192).collect();
        json!({"state":"text","text":page,"truncated":chars.next().is_some()})
    } else if content_type.starts_with("image/") && vision {
        json!({"state":"native_image"})
    } else {
        json!({"state":"unread","reason":"codec_unavailable"})
    }
}
/// An animation is told by what it is, and by its still picture or that there is none.
fn animated(out: &mut Value, facts: Value) {
    out["format"] = facts["format"].clone();
    if out["shown"] == "static_preview" {
        out["preview"] = json!("platform_static_thumbnail");
    } else {
        out["mode"] = json!("sticker_metadata");
        out["status"] = json!("preview_unavailable");
        out["width"] = facts["width"].clone();
        out["height"] = facts["height"].clone();
    }
}
/// The one file view_file reads.
#[derive(Clone, Debug, PartialEq)]
pub enum View {
    /// A path in Yuki's own workspace or inputs.
    Path(String),
    /// A published or sent file snapshot.
    Artifact(String),
    /// One attachment of a chat message.
    Attachment { event: i64, slot: i64 },
}
async fn inspect(
    store: &Store,
    ctx: &Call<'_>,
    view: &View,
) -> Result<Option<(Value, Option<Value>)>> {
    let Call {
        cfg,
        exec,
        actor,
        op,
        hub,
    } = *ctx;
    effects::authorize(&mut *store.readers().acquire().await?, exec, actor, true).await?;
    if let View::Attachment { event, slot } = *view {
        let original = handles::original(
            &mut *store.readers().acquire().await?,
            exec,
            actor,
            event,
            slot,
        )
        .await?;
        if original["state"] == "expired" {
            return Ok(Some((
                json!({"event_id":event,"attachment_index":slot,"state":"unread","reason":"expired"}),
                None,
            )));
        }
        if original["kind"] == "image" && !cfg.vision_input {
            return Ok(Some((unseen(), None)));
        }
        let mut proof = acquire(store, hub, exec, actor, event, slot, None).await?;
        if crate::host::selected_processor::configured(&mut *store.readers().acquire().await?, exec)
            .await?
        {
            let purpose = if original["kind"] == "video" && cfg.vision_input {
                Some("frames")
            } else if proof["mime"] == "application/pdf" {
                Some("inspect")
            } else {
                None
            };
            if let Some(purpose) = purpose {
                crate::host::selected_processor::process(
                    store,
                    exec,
                    op,
                    (event, slot),
                    purpose,
                    cfg.vision_input,
                )
                .await?;
                return Ok(None);
            }
        }
        let bytes: Vec<u8> = sqlx::query_scalar("SELECT bytes FROM media_objects WHERE digest=?")
            .bind(proof["digest"].as_str())
            .fetch_one(store.readers())
            .await?;
        let data = Snapshot::new(bytes)?;
        let kind = proof["mime"]
            .as_str()
            .ok_or("missing media type")?
            .to_owned();
        if kind.starts_with("image/") && !cfg.vision_input {
            return Ok(Some((unseen(), None)));
        }
        let mut out = material(&data, &kind, cfg.vision_input);
        let animation = super::stickers::lottie(&data.data);
        // An animated sticker is no picture a model reads: the platform's still one is shown, and said to be one.
        if cfg.vision_input && out["reason"] == "codec_unavailable" {
            let source = proof["source"].as_i64().zip(proof["slot"].as_i64());
            let reader = Some((exec.to_owned(), actor.to_owned()));
            let still = super::previews::of(
                store,
                reader,
                (event, slot),
                source.ok_or("missing attachment source")?,
            )
            .await
            .map_err(|_| "resource_unavailable")?;
            if let Some(still) = still {
                out = json!({"state":"native_image","shown":"static_preview"});
                proof["shown"] = json!({"digest":still.digest,"mime":super::mime(&still)});
            }
        }
        if let Some(facts) = animation {
            let summary: Option<String> =
                sqlx::query_scalar("SELECT summary FROM sticker_sources WHERE event=? AND slot=?")
                    .bind(proof["source"].as_i64())
                    .bind(proof["slot"].as_i64())
                    .fetch_optional(store.readers())
                    .await?;
            animated(&mut out, facts);
            out["summary"] = json!(summary);
        }
        out["event_id"] = json!(event);
        out["attachment_index"] = json!(slot);
        out["sha256"] = json!(data.digest);
        out["mime"] = json!(kind);
        proof["event"] = json!(event);
        proof["handle"] = json!(slot);
        return Ok(Some((out, Some(proof))));
    }
    let id = if let View::Path(path) = view {
        // The basis keeps the fingerprint earlier operations were stored under.
        let basis = super::fingerprint(&json!(["workspace_inspect", {"path":path}]));
        let v = if let Some(v) = super::existing(store, exec, op, &basis).await? {
            v
        } else {
            let data = super::environment_snapshot(store, path).await?;
            let kind = if super::mime(&data).starts_with("image/") {
                "image"
            } else {
                "file"
            };
            write(
                store,
                Change::Version {
                    exec: exec.into(),
                    actor: actor.into(),
                    op: op.into(),
                    requested: None,
                    basis,
                    filename: path.rsplit('/').next().ok_or("missing filename")?.into(),
                    kind: kind.into(),
                    data,
                    source: None,
                },
            )
            .await?
        };
        super::bind(store, exec, actor, &v).await?;
        v["artifact_id"]
            .as_str()
            .ok_or("missing snapshot")?
            .to_owned()
    } else if let View::Artifact(id) = view {
        id.clone()
    } else {
        unreachable!("attachments return above")
    };
    let row=sqlx::query("SELECT v.digest,v.mime,v.filename,b.bytes FROM media_versions v JOIN media_objects b ON b.digest=v.digest JOIN media_version_readers r ON r.version=v.id WHERE v.id=? AND r.reader=?").bind(&id).bind(exec).fetch_one(store.readers()).await?;
    let data = Snapshot::new(row.get("bytes"))?;
    if row.get::<&str, _>("mime").starts_with("image/") && !cfg.vision_input {
        return Ok(Some((unseen(), None)));
    }
    let mut out = material(&data, row.get("mime"), cfg.vision_input);
    if let Some(facts) = super::stickers::lottie(&data.data) {
        animated(&mut out, facts);
    }
    out["artifact_id"] = json!(id);
    out["sha256"] = json!(data.digest);
    out["mime"] = json!(row.get::<String, _>("mime"));
    Ok(Some((
        out,
        Some(json!({"artifact_id":id,"digest":data.digest,"mime":row.get::<String,_>("mime")})),
    )))
}
struct Call<'a> {
    cfg: &'a Profile,
    exec: &'a str,
    actor: &'a str,
    op: &'a str,
    hub: &'a Hub,
}
pub async fn perform(
    store: &Store,
    cfg: &Profile,
    hub: &Hub,
    exec: &str,
    actor: &str,
    op: &str,
) -> Result<()> {
    let row=sqlx::query("SELECT target,payload,state FROM operations WHERE namespace=? AND operation_id=? AND action='external'").bind(exec).bind(op).fetch_one(store.readers()).await?;
    if row.get::<String, _>("state") != "intent" {
        return Ok(());
    }
    let crate::tools::lower::Request::View(view) =
        crate::tools::lower::stored(row.get("target"), row.get("payload"))?
    else {
        return Err("operation is not a view_file call".into());
    };
    let (value, proof, success) = match inspect(
        store,
        &Call {
            cfg,
            hub,
            exec,
            actor,
            op,
        },
        &view,
    )
    .await
    {
        Ok(None) => return Ok(()),
        Ok(Some((out, proof))) => (out, proof, true),
        Err(e) => {
            let refused = e.downcast_ref::<crate::tools::contract::Refusal>();
            let told = refused.map_or_else(|| json!({"error":e.to_string()}), |r| r.result());
            (told, None, false)
        }
    };
    write(
        store,
        Change::Result {
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
            value,
            proof,
            success,
        },
    )
    .await?;
    Ok(())
}
pub(super) async fn finish(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
    value: &Value,
    proof: Option<&Value>,
    success: bool,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, true).await?;
    if let Some(p) = proof {
        if let Some(event) = p["event"].as_i64() {
            let slot = p["handle"].as_i64().ok_or("missing original attachment")?;
            let original = handles::original(conn, exec, actor, event, slot).await?;
            if original["state"] != "cached" || original["digest"] != p["digest"] {
                return Err("attachment changed before presentation".into());
            }
            for id in [event, original["source"].as_i64().ok_or("missing source")?] {
                sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
                    .bind(exec)
                    .bind(id)
                    .execute(&mut *conn)
                    .await?;
            }
            if value["state"] == "native_image" {
                let shown = if p["shown"].is_object() {
                    &p["shown"]
                } else {
                    p
                };
                sqlx::query("INSERT OR IGNORE INTO media_reads VALUES(?,?,?,?,?,?)")
                    .bind(exec)
                    .bind(op)
                    .bind(original["source"].as_i64())
                    .bind(original["slot"].as_i64())
                    .bind(shown["digest"].as_str())
                    .bind(shown["mime"].as_str())
                    .execute(&mut *conn)
                    .await?;
            }
        } else {
            let version = p["artifact_id"]
                .as_str()
                .ok_or("original version required")?;
            super::bind_version_sources(conn, exec, version).await?;
            if value["state"] == "native_image" {
                sqlx::query_scalar::<_,String>("INSERT INTO media_version_reads SELECT ?,?,id FROM media_versions WHERE id=? AND digest=? RETURNING version")
                    .bind(exec).bind(op).bind(version).bind(p["digest"].as_str()).fetch_one(&mut *conn).await?;
            }
        }
    }
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=? AND state='intent'").bind(if success{"confirmed"}else{"failed"}).bind(value.to_string()).bind(exec).bind(op).execute(conn).await?;
    Ok(Value::Null)
}
pub async fn append_image(
    conn: &mut SqliteConnection,
    cfg: &Profile,
    exec: &str,
    op: &str,
    call: &str,
    body: &mut Value,
) -> Result<()> {
    if !cfg.vision_input || !crate::host::selected_processor::presentable(conn, exec, op).await? {
        return Ok(());
    }
    // A picture an edit has replaced since it was looked at is no longer shown (upstream `attachment_source_changed`).
    // One whose original has expired since is (upstream test_archived_work_pixels_survive_raw_cache_expiry).
    // `named` is what the picture is read again by; `tool` is a picture a tool gave, not one of the conversation or of
    // Yuki's own files.
    let rows=sqlx::query("SELECT r.mime,b.bytes,0 AS n,
         (SELECT 'event_id='||h.event||'，attachment='||h.slot FROM media_handles h WHERE h.source=s.event AND h.source_slot=s.slot
          AND h.event=coalesce((SELECT original FROM media_edits WHERE event=s.event),s.event) ORDER BY h.slot LIMIT 1) AS named,0 AS tool
        FROM media_reads r JOIN media_sources s ON s.event=r.source AND s.slot=r.slot JOIN media_objects b ON b.digest=r.digest WHERE r.execution=?1 AND r.operation=?2 AND s.state IN('cached','expired')
        AND EXISTS(SELECT 1 FROM media_handles h WHERE h.source=s.event AND h.source_slot=s.slot
         AND h.event=coalesce((SELECT original FROM media_edits WHERE event=s.event),s.event))
       UNION ALL SELECT v.mime,b.bytes,0,CASE WHEN json_valid(o.payload) AND json_type(o.payload,'$.path')='text'
         THEN 'path='||json_extract(o.payload,'$.path') ELSE 'artifact_id='||v.id END,json_valid(o.payload) AND json_type(o.payload,'$.device') IS 'text'
        FROM media_version_reads r JOIN operations o ON o.namespace=r.execution AND o.operation_id=r.operation JOIN media_versions v ON v.id=r.version JOIN media_objects b ON b.digest=v.digest WHERE r.execution=?1 AND r.operation=?2
       UNION ALL SELECT v.mime,b.bytes,p.ordinal,(SELECT 'media_artifact_handle='||a.handle FROM tool_artifacts a
         WHERE a.execution=h.execution AND a.operation=h.operation AND a.body IS NOT NULL),1 FROM host_calls h JOIN host_media_presentations p ON p.handle=h.handle AND p.status='ready' JOIN media_versions v ON v.id=p.version JOIN media_objects b ON b.digest=v.digest WHERE h.execution=?1 AND h.operation=?2
       UNION ALL SELECT v.mime,b.bytes,p.ordinal,(SELECT 'media_artifact_handle='||a.handle FROM tool_artifacts a
         JOIN host_calls h ON h.execution=a.execution AND h.operation=a.operation WHERE h.handle=r.handle AND a.body IS NOT NULL),1 FROM result_image_reads r JOIN host_media_presentations p ON p.handle=r.handle AND p.ordinal=r.ordinal AND p.status='ready' JOIN media_versions v ON v.id=p.version JOIN media_objects b ON b.digest=v.digest WHERE r.execution=?1 AND r.operation=?2
       UNION ALL SELECT v.mime,b.bytes,p.ordinal,'artifact_id='||v.id,1 FROM drawing_views r JOIN drawing_images p ON p.run=r.run JOIN media_versions v ON v.id=p.version JOIN media_objects b ON b.digest=v.digest WHERE r.execution=?1 AND r.operation=?2 ORDER BY n")
        .bind(exec).bind(op).fetch_all(&mut *conn).await?;
    let mut references: Vec<String> = Vec::new();
    let mut images = Vec::with_capacity(rows.len());
    for row in rows {
        let content_type: String = row.try_get("mime")?;
        let encoded = STANDARD.encode(row.try_get::<Vec<u8>, _>("bytes")?);
        let mut image = image_block(cfg.protocol, &content_type, &encoded);
        if row.try_get::<bool, _>("tool")? {
            crate::model::profile_store::wire::tool_image(cfg, &mut image);
        }
        images.push(image);
        if let Some(named) = row.try_get::<Option<String>, _>("named")?
            && !references.contains(&named)
        {
            references.push(named);
        }
    }
    use crate::context::request_media;
    let title = request_media::header(call, op, &references);
    if images.is_empty() && replaced(conn, exec, op).await? {
        return request_media::append_withheld(cfg.protocol, body, &title, REPLACED);
    }
    request_media::append(cfg.protocol, body, &title, images)
}
/// The operations of this Work whose pictures a tool made though their titles do not say so: a file of a device, and
/// a drawing (`append_image`).
pub(crate) async fn made(conn: &mut SqliteConnection, exec: &str) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "WITH runs(id) AS(SELECT ?1 UNION SELECT b.execution FROM work_runs a JOIN work_runs b ON b.work=a.work WHERE a.execution=?1)
         SELECT o.operation_id FROM media_version_reads r JOIN operations o ON o.namespace=r.execution AND o.operation_id=r.operation
          WHERE r.execution IN(SELECT id FROM runs) AND json_valid(o.payload) AND json_type(o.payload,'$.device') IS 'text'
         UNION SELECT operation FROM drawing_views WHERE execution IN(SELECT id FROM runs)",
    )
    .bind(exec)
    .fetch_all(conn)
    .await?)
}
/// The pictures of the last calls a Work made before this run, which no request has carried yet: they follow the
/// evidence of those calls once (upstream `turn_transcript.py` on a root's wake). What each is known by.
pub(crate) async fn append_unobserved(
    conn: &mut SqliteConnection,
    cfg: &Profile,
    exec: &str,
    round: &Value,
    body: &mut Value,
) -> Result<Vec<String>> {
    let mut known = Vec::new();
    for call in round["calls"].as_array().into_iter().flatten() {
        let (Some(op), Some(id)) = (call["effect_key"].as_str(), call["call_id"].as_str()) else {
            continue;
        };
        let earlier: Option<String> = sqlx::query_scalar(&format!(
            "SELECT o.namespace FROM operations o WHERE o.operation_id=?2 AND o.namespace!=?1
              AND o.namespace IN({RUNS}) ORDER BY o.rowid DESC LIMIT 1"
        ))
        .bind(exec)
        .bind(op)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some(earlier) = earlier {
            append_image(conn, cfg, &earlier, op, id, body).await?;
            known.push(crate::context::request_media::identity(id, op));
        }
    }
    Ok(known)
}
/// SQL: this execution and the run of its Work that was answered last before it, whose last pictures it may carry.
const RUNS: &str = "SELECT ?1 UNION SELECT execution FROM(SELECT b.execution FROM work_runs a
  JOIN work_runs b ON b.work=a.work AND b.rowid<a.rowid JOIN model_requests q ON q.activation='main:'||b.execution
  JOIN model_attempts t ON t.logical=q.id AND t.state IN('response','paired')
  WHERE a.execution=?1 ORDER BY q.rowid DESC LIMIT 1)";
/// Whether an edit has replaced what this operation looked at.
async fn replaced(conn: &mut SqliteConnection, exec: &str, op: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(&format!(
        "SELECT EXISTS(SELECT 1 FROM media_reads r WHERE r.execution IN({RUNS}) AND r.operation=?2 AND r.digest IS NOT NULL
         AND NOT EXISTS(SELECT 1 FROM media_handles h WHERE h.source=r.source AND h.source_slot=r.slot
          AND h.event=coalesce((SELECT original FROM media_edits WHERE event=r.source),r.source)))"
    ))
    .bind(exec)
    .bind(op)
    .fetch_one(conn)
    .await?)
}
const REPLACED: &str = "attachment_source_changed";

/// What a request still carries of files and attachments that are no longer what was looked at leaves it, with the
/// reason in its place (upstream turn_execution.py `_withheld_observations`). `files` are those of `changed_files`.
/// Whether anything left.
pub(crate) async fn withhold(
    conn: &mut SqliteConnection,
    exec: &str,
    p: Protocol,
    body: &mut Value,
    files: &HashMap<String, String>,
) -> Result<bool> {
    use crate::context::request_media;
    let mut reasons = HashMap::new();
    for op in request_media::carried(p, body) {
        if let Some(reason) = files.get(&op) {
            reasons.insert(op, reason.clone());
        } else if replaced(conn, exec, &op).await? {
            reasons.insert(op, REPLACED.into());
        }
    }
    if !reasons.is_empty() {
        request_media::withhold(p, body, &reasons);
    }
    Ok(!reasons.is_empty())
}

/// The same for a request made before and not sent yet: one a restart left, or one made again after a wait. What was
/// reserved for it stays.
pub(crate) async fn recheck(
    conn: &mut SqliteConnection,
    cfg: &Profile,
    exec: &str,
    logical: &str,
    files: &HashMap<String, String>,
) -> Result<()> {
    let (request, ask, hop): (String, Option<String>, Option<i64>) =
        sqlx::query_as("SELECT request_json,ask_json,continuation FROM model_requests WHERE id=?")
            .bind(logical)
            .fetch_one(&mut *conn)
            .await?;
    let hop = usize::try_from(hop.unwrap_or_default())?;
    let protocol = crate::model::chain::carried(cfg, hop)?.protocol;
    let mut body: Value = serde_json::from_str(&request)?;
    if withhold(conn, exec, protocol, &mut body, files).await? {
        sqlx::query("UPDATE model_requests SET request_json=? WHERE id=?")
            .bind(body.to_string())
            .bind(logical)
            .execute(&mut *conn)
            .await?;
    }
    // What another hop of its route would be sent is made from this.
    if let Some(ask) = ask {
        let mut ask: Value = serde_json::from_str(&ask)?;
        if withhold(conn, exec, Protocol::Chat, &mut ask["layout"], files).await? {
            sqlx::query("UPDATE model_requests SET ask_json=? WHERE id=?")
                .bind(ask.to_string())
                .bind(logical)
                .execute(conn)
                .await?;
        }
    }
    Ok(())
}

/// What one of Yuki's own files is now, or why that cannot be told. Her environment's Manager reads it itself, and
/// its own word for a file it cannot read is kept (upstream workspace/service.py `_workspace_image_failure`).
async fn version_now(store: &Store, path: &str) -> std::result::Result<String, String> {
    use crate::host::personal::devices_api;
    if !devices_api::managed() {
        return super::environment_snapshot(store, path)
            .await
            .map(|file| file.digest)
            .map_err(|error| super::blob::unreadable(error.as_ref()));
    }
    let answer = devices_api::rpc(
        "workspace_media_validate",
        json!({"path":path}),
        "media-validate",
    )
    .await
    .map_err(|_| "sandbox_unavailable")?;
    match (&answer["error"], &answer["version"]) {
        (Value::Null, Value::String(version)) => Ok(version.clone()),
        (error, _) => Err(error.as_str().unwrap_or("source_file_unavailable").into()),
    }
}

/// Adds Yuki's own files this turn looked at by path and that are gone, changed or out of reach now: operation and
/// reason. A look already known to show nothing any more is not checked again.
pub(crate) async fn changed_files(
    store: &Store,
    exec: &str,
    changed: &mut HashMap<String, String>,
) -> Result<()> {
    let rows: Vec<(String, String, String, String)> = sqlx::query_as(&format!(
        "SELECT r.operation,o.target,o.payload,v.digest FROM media_version_reads r
         JOIN operations o ON o.namespace=r.execution AND o.operation_id=r.operation
         JOIN media_versions v ON v.id=r.version
         WHERE r.execution IN({RUNS}) AND o.action='external' AND v.digest IS NOT NULL"
    ))
    .bind(exec)
    .fetch_all(store.readers())
    .await?;
    let mut now: HashMap<String, std::result::Result<String, String>> = HashMap::new();
    for (op, target, payload, digest) in rows {
        if changed.contains_key(&op) {
            continue;
        }
        let Ok(crate::tools::lower::Request::View(View::Path(path))) =
            crate::tools::lower::stored(&target, &payload)
        else {
            continue;
        };
        let found = match now.get(&path) {
            Some(found) => found.clone(),
            None => {
                let found = version_now(store, &path).await;
                now.insert(path, found.clone());
                found
            }
        };
        match found {
            Ok(found) if found == digest => {}
            Ok(_) => {
                changed.insert(op, "version_conflict".into());
            }
            Err(reason) => {
                changed.insert(op, reason);
            }
        }
    }
    Ok(())
}
pub(crate) fn image_block(p: Protocol, mime: &str, encoded: &str) -> Value {
    if p.is_messages() {
        json!({"type":"image","source":{"type":"base64","media_type":mime,"data":encoded}})
    } else if p.is_gemini() {
        json!({"inlineData":{"mimeType":mime,"data":encoded}})
    } else {
        let uri = format!("data:{mime};base64,{encoded}");
        if p.is_chat() {
            json!({"type":"image_url","image_url":{"url":uri}})
        } else {
            json!({"type":"input_image","image_url":uri})
        }
    }
}
pub(crate) fn native_image(p: Protocol, body: &mut Value, mime: &str, encoded: &str) -> Result<()> {
    push_image(p, body, image_block(p, mime, encoded))
}
pub(crate) fn push_image(p: Protocol, body: &mut Value, image: Value) -> Result<()> {
    let (key, part) = if p.is_chat() {
        ("messages", json!({"role":"user","content":[image]}))
    } else if p.is_gemini() {
        ("contents", json!({"role":"user","parts":[image]}))
    } else if p.is_messages() {
        if let Some(v) = body["messages"]
            .as_array_mut()
            .and_then(|msgs| msgs.last_mut())
            .filter(|m| m["role"] == "user")
        {
            v["content"]
                .as_array_mut()
                .ok_or("Messages content missing")?
                .push(image);
            return Ok(());
        }
        ("messages", json!({"role":"user","content":[image]}))
    } else {
        ("input", json!({"role":"user","content":[image]}))
    };
    body[key]
        .as_array_mut()
        .ok_or("original provider inputs missing")?
        .push(part);
    Ok(())
}
