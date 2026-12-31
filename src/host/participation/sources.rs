use super::{Change, Policy, mentions, self_source};
use crate::{
    Result,
    ingress::{admit, reply::group_human_reply},
    privacy::source,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};

struct OriginalSource {
    entry_id: String,
    envelope: String,
    raw_actor: String,
    actor_stage: String,
    current_root: String,
    observed_generation: Option<i64>,
    current_generation: i64,
}

pub(super) async fn entry(db: &mut SqliteConnection, policy: &Policy, entry: &str) -> Result<()> {
    if !policy.entries.contains(entry) {
        return Err("entry outside participation scope".into());
    }
    let space: String = sqlx::query_scalar(
        "SELECT space FROM entries WHERE id=? AND scope='group' AND closed_at IS NULL",
    )
    .bind(entry)
    .fetch_one(&mut *db)
    .await?;
    let space: Vec<String> = serde_json::from_str(&space)?;
    if space.len() != 3 {
        return Err("missing original group route".into());
    }
    if space[0] == "qq"
        && super::qq_route(db, &space[1], &space[2])
            .await?
            .is_none_or(|(_, _, enabled)| !enabled)
    {
        return Err("group paused".into());
    }
    Ok(())
}
pub(super) async fn checked(
    db: &mut SqliteConnection,
    plugin: &str,
    policy: &Policy,
    event: i64,
) -> Result<Value> {
    let source = readable(db, plugin, policy, event).await?;
    Ok(serde_json::from_str(&source.envelope)?)
}

/// A message a plugin may read or show a model. One a limit refused is none.
async fn readable(
    db: &mut SqliteConnection,
    plugin: &str,
    policy: &Policy,
    event: i64,
) -> Result<OriginalSource> {
    let refused: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM limited_inputs WHERE event=?)")
            .bind(event)
            .fetch_one(&mut *db)
            .await?;
    if refused {
        return Err("the message was refused by a limit".into());
    }
    original(db, plugin, policy, event).await
}

async fn original(
    db: &mut SqliteConnection,
    plugin: &str,
    policy: &Policy,
    event: i64,
) -> Result<OriginalSource> {
    let row = sqlx::query("SELECT e.entry_id,e.envelope,e.raw_actor,e.actor_stage,
        r.id AS current_root,e.observed_generation,coalesce(w.generation,1) AS current_generation
        FROM events e JOIN persons p ON p.id=e.raw_actor JOIN persons r ON r.id=coalesce(p.current_root,p.id)
        JOIN assignments a ON a.id=e.actor_stage AND a.original_person=e.raw_actor
        JOIN assignments b ON b.id=e.bot_stage LEFT JOIN main_windows w ON w.conversation=e.entry_id
        WHERE e.id=? AND p.enabled AND r.enabled AND a.status='active' AND b.status='active'
        AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
        AND NOT EXISTS(SELECT 1 FROM participation_erased_mentions WHERE event=e.id)")
        .bind(event).fetch_one(&mut *db).await?;
    let entry_id = row.try_get::<String, _>("entry_id")?;
    entry(db, policy, &entry_id).await?;
    source::acquire(db, plugin, &format!("participation:{event}"), event).await?;
    Ok(OriginalSource {
        entry_id,
        envelope: row.try_get("envelope")?,
        raw_actor: row.try_get("raw_actor")?,
        actor_stage: row.try_get("actor_stage")?,
        current_root: row.try_get("current_root")?,
        observed_generation: row.try_get("observed_generation")?,
        current_generation: row.try_get("current_generation")?,
    })
}

pub(in crate::host) async fn authorize_review(
    db: &mut SqliteConnection,
    plugin: &str,
    event: i64,
) -> Result<()> {
    let (_, policy) = super::policy(db, plugin).await?;
    let original = readable(db, plugin, &policy, event).await?;
    let envelope: Value = serde_json::from_str(&original.envelope)?;
    if original.observed_generation != Some(original.current_generation)
        || envelope["kind"] != "message"
    {
        return Err(
            "Jev requires a human observation in the current participation generation".into(),
        );
    }
    Ok(())
}

pub(super) async fn current_generation(db: &mut SqliteConnection, entry: &str) -> Result<i64> {
    Ok(sqlx::query_scalar(
        "SELECT coalesce((SELECT generation FROM main_windows WHERE conversation=?), 1)",
    )
    .bind(entry)
    .fetch_one(db)
    .await?)
}

pub(super) async fn list(db: &mut SqliteConnection, c: &Change, policy: &Policy) -> Result<Value> {
    let target = c.params["entry"].as_str().ok_or("entry required")?;
    entry(db, policy, target).await?;
    let after = c.params["after"].as_i64().unwrap_or(0);
    let generation = if c.params["include_generation"] == true {
        Some(current_generation(db, target).await?)
    } else {
        None
    };
    let ids:Vec<i64>=sqlx::query_scalar("SELECT e.id FROM events e JOIN persons p ON p.id=e.raw_actor JOIN persons r ON r.id=coalesce(p.current_root,p.id)
      JOIN assignments a ON a.id=e.actor_stage AND a.original_person=e.raw_actor JOIN assignments b ON b.id=e.bot_stage
      WHERE e.entry_id=?1 AND e.id>?2 AND (?3 IS NULL OR e.observed_generation=?3)
      AND e.envelope IS NOT NULL AND p.enabled AND r.enabled AND a.status='active' AND b.status='active'
      AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
      AND NOT EXISTS(SELECT 1 FROM participation_erased_mentions WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=e.id) ORDER BY e.id LIMIT 8")
      .bind(target).bind(after).bind(generation).fetch_all(&mut *db).await?;
    let mut items = vec![];
    for id in &ids {
        let frame = checked(db, &c.plugin, policy, *id).await?;
        let raw = serde_json::to_vec(&frame)?;
        let preview = frame["segments"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s["text"].as_str())
            .collect::<Vec<_>>()
            .join(" ")
            .chars()
            .take(512)
            .collect::<String>();
        items.push(
            json!({"event":id,"preview":preview,"version":format!("{:x}",Sha256::digest(&raw))}),
        );
    }
    let mut result =
        json!({"entry":target,"items":items,"next":ids.last().copied().unwrap_or(after)});
    if let Some(generation) = generation {
        result["current_generation"] = json!(generation);
    }
    Ok(result)
}
pub(super) async fn read(db: &mut SqliteConnection, c: &Change, policy: &Policy) -> Result<Value> {
    let id = c.params["event"].as_i64().ok_or("event required")?;
    if c.params["include_self"] == true
        && sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM personal_deliveries WHERE event=?)",
        )
        .bind(id)
        .fetch_one(&mut *db)
        .await?
    {
        return self_source::read(db, c, policy, id).await;
    }
    let original = readable(db, &c.plugin, policy, id).await?;
    let frame: Value = serde_json::from_str(&original.envelope)?;
    let raw = serde_json::to_vec(&frame)?;
    let mut page = page(c, id, &raw)?;
    if c.params["include_origin"] == true {
        page["origin"] = json!({
            "entry":original.entry_id,"original_person":original.raw_actor,
            "actor_assignment":original.actor_stage,"current_person":original.current_root,
            "observed_generation":original.observed_generation,
            "current_generation":original.current_generation
        });
    }
    if let Some(cursor) = c.params["mention_cursor"].as_i64() {
        page["mentions"] = mentions::page(db, id, cursor).await?;
    }
    if c.params["include_reply"] == true {
        page["reply_to"] = match (frame["kind"].as_str(), original.observed_generation) {
            (Some("message"), Some(generation)) => reply_reference(
                db,
                &c.plugin,
                policy,
                id,
                generation,
                c.params["include_self"] == true,
            )
            .await?
            .unwrap_or(Value::Null),
            _ => Value::Null,
        };
    }
    Ok(page)
}

async fn reply_reference(
    db: &mut SqliteConnection,
    plugin: &str,
    policy: &Policy,
    event: i64,
    generation: i64,
    include_self: bool,
) -> Result<Option<Value>> {
    if include_self
        && let Some(delivery) = self_source::anchor(db, plugin, policy, event, generation).await?
    {
        return Ok(Some(delivery));
    }
    let Some(reply) = group_human_reply(db, event).await? else {
        return Ok(None);
    };
    if reply.observed_generation != Some(generation)
        || sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM participation_erased_mentions WHERE event=?1)
              OR EXISTS(SELECT 1 FROM limited_inputs WHERE event=?1)",
        )
        .bind(reply.event)
        .fetch_one(&mut *db)
        .await?
    {
        return Ok(None);
    }
    let held = source::acquire(db, plugin, &format!("participation:{event}"), reply.event).await?;
    Ok(Some(reference(
        reply.event,
        &serde_json::to_vec(&held["envelope"])?,
    )))
}

pub(super) fn reference(event: i64, raw: &[u8]) -> Value {
    json!({"event":event,"version":format!("{:x}",Sha256::digest(raw))})
}

pub(super) fn page(c: &Change, event: i64, raw: &[u8]) -> Result<Value> {
    let mut page = reference(event, raw);
    if c.params["version"]
        .as_str()
        .is_some_and(|v| page["version"] != v)
    {
        return Err("original source version changed".into());
    }
    let start = usize::try_from(c.params["cursor"].as_u64().unwrap_or(0))?;
    if start > raw.len() {
        return Err("invalid source cursor".into());
    }
    let end = raw.len().min(start.saturating_add(8192));
    page["data"] = json!(STANDARD.encode(&raw[start..end]));
    page["next"] = json!(end);
    page["size"] = json!(raw.len());
    page["complete"] = json!(end == raw.len());
    Ok(page)
}

pub(super) async fn context_body(
    db: &mut SqliteConnection,
    plugin: &str,
    policy: &Policy,
    entry: &str,
    generation: i64,
    event: i64,
) -> Result<Value> {
    if let Some(delivery) = self_source::record(db, policy, event).await? {
        if delivery["entry"] != entry || delivery["generation"] != generation {
            return Err("original SELF context is outside the focus".into());
        }
        source::retain_self_delivery(db, plugin, &format!("participation:{event}"), event).await?;
        return Ok(delivery);
    }
    let prior = readable(db, plugin, policy, event).await?;
    let body: Value = serde_json::from_str(&prior.envelope)?;
    if prior.entry_id != entry
        || prior.observed_generation != Some(generation)
        || body["kind"] != "message"
    {
        return Err("original human context is outside the focus".into());
    }
    Ok(body)
}

async fn check_context(
    db: &mut SqliteConnection,
    c: &Change,
    policy: &Policy,
    focus: &OriginalSource,
    event: i64,
    expected: &[Value],
) -> Result<()> {
    if focus.observed_generation != Some(focus.current_generation) {
        return Err("participation context is outside the current generation".into());
    }
    for claimed in expected {
        let id = claimed["event"].as_i64().ok_or("context event required")?;
        if id >= event {
            return Err("participation context must precede the focus".into());
        }
        let observed = context_body(
            db,
            &c.plugin,
            policy,
            &focus.entry_id,
            focus.current_generation,
            id,
        )
        .await?;
        if reference(id, &serde_json::to_vec(&observed)?) != *claimed {
            return Err("original participation context changed before admission".into());
        }
    }
    Ok(())
}

pub(super) async fn promote(
    db: &mut SqliteConnection,
    c: &Change,
    policy: &Policy,
) -> Result<Value> {
    let event = c.params["event"].as_i64().ok_or("event required")?;
    let source = original(db, &c.plugin, policy, event).await?;
    if let Some(expected) = c.params["expected_generation"].as_i64()
        && (source.observed_generation != Some(expected) || source.current_generation != expected)
    {
        return Err("participation observation is outside the expected generation".into());
    }
    if let Some(expected) = c.params.get("expected_reply")
        && (source.observed_generation != Some(source.current_generation)
            || reply_reference(
                db,
                &c.plugin,
                policy,
                event,
                source.current_generation,
                true,
            )
            .await?
            .as_ref()
                != Some(expected))
    {
        return Err("original participation reply changed before admission".into());
    }
    if let Some(expected) = c.params["expected_context"].as_array() {
        check_context(db, c, policy, &source, event, expected).await?;
    }
    let result = admit::promote(db, event).await?;
    sqlx::query("INSERT OR IGNORE INTO participation_promotions VALUES(?,?)")
        .bind(&c.plugin)
        .bind(event)
        .execute(db)
        .await?;
    Ok(result)
}
