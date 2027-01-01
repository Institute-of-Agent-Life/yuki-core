use super::{Hub, calls};
use crate::{Result, runtime::effects, social::destination::Refused, store::Store};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(super) async fn original_reply(
    conn: &mut SqliteConnection,
    entry: &str,
    stage: &str,
    event: i64,
) -> Result<Value> {
    let native: String = sqlx::query_scalar(
        "SELECT l.native_id FROM event_locators l JOIN events e ON e.id=l.event_id
         JOIN entries d ON d.id=e.entry_id AND d.closed_at IS NULL
         JOIN assignments s ON s.id=l.receiver AND s.status='active' AND s.kind='self'
         WHERE e.id=? AND e.entry_id=? AND l.receiver=?
         AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(event)
    .bind(entry)
    .bind(stage)
    .fetch_optional(conn)
    .await?
    .ok_or(Refused("gateway_reply_unavailable"))?;
    Ok(json!({"event_id":event,"native_id":native}))
}

pub(super) async fn check_reply(
    conn: &mut SqliteConnection,
    plugin: &str,
    args: &Value,
) -> Result<()> {
    let Some(reply) = args.get("reply") else {
        return Ok(());
    };
    let event = reply["event_id"].as_i64().ok_or("invalid reply source")?;
    let entry = args["route"]["entry"]
        .as_str()
        .ok_or("missing reply entry")?;
    let stage: String =
        sqlx::query_scalar("SELECT bot_stage FROM host_installations WHERE plugin=?")
            .bind(plugin)
            .fetch_one(&mut *conn)
            .await?;
    if *reply != original_reply(conn, entry, &stage, event).await? {
        return Err("original gateway reply changed".into());
    }
    Ok(())
}

impl Hub {
    pub async fn deliver(
        &self,
        store: &Store,
        exec: &str,
        actor: &str,
        operation: &str,
    ) -> Result<Option<Value>> {
        let mut tx = store.readers().begin().await?;
        effects::authorize(&mut tx, exec, actor, true).await?;
        let self_scene = match super::participation::self_binding(&mut tx, exec).await? {
            Some(scene) => Some(scene),
            None => super::notification::binding(&mut tx, exec).await?,
        };
        let moved = super::personal::delivery::route(&mut tx, exec, operation).await?;
        if moved.as_ref().is_some_and(|m| m.platform == "qq") {
            return Ok(None);
        }
        let self_entry = self_scene.as_ref().map(|(_, entry, _)| entry.as_str());
        let self_stage = self_scene.as_ref().map(|(_, _, stage)| stage.as_str());
        let route=sqlx::query("SELECT i.platform,i.plugin,i.revision,i.enabled,i.online,i.grants,e.entry_id,e.bot_stage,d.scope,d.space,d.topic,a.native AS sender,b.native AS bot,o.payload,e.raw_actor AS recipient
            FROM executions x JOIN events e ON e.id=x.source JOIN entries d ON d.id=e.entry_id JOIN accounts a ON a.id=e.account_id
            JOIN assignments s ON s.id=e.bot_stage JOIN accounts b ON b.id=s.account_id
            JOIN host_installations i ON i.platform=b.platform AND i.namespace=b.namespace AND i.bot_stage=e.bot_stage
            JOIN operations o ON o.namespace=x.id AND o.operation_id=? AND o.target='send' WHERE x.id=?2 AND ?5 IS NULL
            UNION ALL
            SELECT i.platform,i.plugin,i.revision,i.enabled,i.online,i.grants,d.id,s.id,d.scope,d.space,d.topic,coalesce(person_account.native,'') AS sender,b.native AS bot,o.payload,person.original_person AS recipient
            FROM entries d JOIN assignments s ON s.id=?4 JOIN accounts b ON b.id=s.account_id
            JOIN host_installations i ON i.platform=b.platform AND i.namespace=b.namespace AND i.bot_stage=s.id
            JOIN operations o ON o.namespace=?2 AND o.operation_id=?1 AND o.target='send'
            LEFT JOIN assignments person ON person.id=d.actor_stage LEFT JOIN accounts person_account ON person_account.id=person.account_id
            JOIN main_windows w ON w.conversation=d.id AND w.generation=coalesce(
                (SELECT window FROM main_turns WHERE execution=?2),
                (SELECT window FROM notification_publications WHERE delivery_execution=?2))
            WHERE d.id=?3 AND d.closed_at IS NULL
            UNION ALL
            SELECT i.platform,i.plugin,i.revision,i.enabled,i.online,i.grants,d.id,s.id,d.scope,d.space,d.topic,
                coalesce(person_account.native,''),b.native,o.payload,person.original_person
            FROM entries d JOIN assignments s ON s.id=?6 JOIN accounts b ON b.id=s.account_id
            JOIN host_installations i ON i.platform=b.platform AND i.namespace=b.namespace AND i.bot_stage=s.id
            JOIN operations o ON o.namespace=?2 AND o.operation_id=?1 AND o.target='send'
            LEFT JOIN assignments person ON person.id=d.actor_stage LEFT JOIN accounts person_account ON person_account.id=person.account_id
            WHERE d.id=?5 AND d.closed_at IS NULL")
            .bind(operation).bind(exec).bind(self_entry).bind(self_stage).bind(moved.as_ref().map(|m| m.entry.as_str())).bind(moved.as_ref().map(|m| m.stage.as_str())).fetch_optional(&mut *tx).await?;
        let Some(row) = route else { return Ok(None) };
        let parent = effects::receipt(&mut tx, exec, operation).await?;
        if matches!(
            parent["state"].as_str(),
            Some("confirmed" | "failed" | "unknown")
        ) {
            return Ok(Some(parent));
        }
        if !row.try_get::<bool, _>("enabled")? || !row.try_get::<bool, _>("online")? {
            return Err("original gateway delivery unavailable".into());
        }
        let grants: Vec<String> = serde_json::from_str(row.try_get("grants")?)?;
        if !grants.iter().any(|g| g == "gateway.send") {
            return Err(Refused("gateway_send_not_granted").into());
        }
        let call = crate::social::content::Message::delivered(
            &mut tx,
            exec,
            operation,
            row.try_get("payload")?,
        )
        .await?;
        // The gateway plugin keeps the message shape its protocol was frozen with.
        let mut message = json!({"text":call.text});
        if let Some(event) = call.reply_to {
            message["reply_to_event_id"] = json!(event);
        }
        if let Some(name) = call.name() {
            message["name"] = json!(name);
        }
        let reply = match message.get("reply_to_event_id").filter(|v| !v.is_null()) {
            Some(event) => Some(
                original_reply(
                    &mut tx,
                    row.get("entry_id"),
                    row.get("bot_stage"),
                    event.as_i64().ok_or(Refused("gateway_reply_unavailable"))?,
                )
                .await?,
            ),
            None => None,
        };
        let group: Option<String> = row.try_get("space")?;
        let native_group = group
            .as_deref()
            .map(serde_json::from_str::<(String, String, String)>)
            .transpose()?
            .map(|(_, _, native)| native);
        use crate::social::content::{Canonical, Stored, stored_target};
        let valid = match stored_target(call.target.as_ref())? {
            None => true,
            Some(Stored::Target(target)) => {
                Canonical::resolve(&mut tx, target)
                    .await?
                    .matches(&mut tx, row.get("entry_id"))
                    .await?
            }
            Some(Stored::Canonical(target)) => target.matches(&mut tx, row.get("entry_id")).await?,
            Some(Stored::Legacy { kind, id }) => match (group.as_deref(), kind.as_str()) {
                (None, "person") => row.get::<Option<&str>, _>("recipient") == Some(&id),
                (Some(space), "space") => space == id || native_group.as_deref() == Some(&id),
                _ => false,
            },
        };
        if !valid {
            return Err(Refused("target_entry_mismatch").into());
        }
        // File/media references belong to their owning handle subsystem, not the plugin filesystem.
        let telegram = row.try_get::<&str, _>("platform")? == "telegram";
        if telegram && let Some(mime) = super::stickers::format(&mut tx, exec, operation).await? {
            message["sticker"] = json!(mime);
        }
        // The sticker a send asks for is chosen and sent after its text, as on QQ.
        let spoken = !call.text.is_empty() || call.artifact().is_some();
        let window = match &moved {
            Some(moved) => moved.generation,
            None => {
                sqlx::query_scalar(
                    "SELECT coalesce((SELECT window FROM main_turns WHERE execution=?1),
                    (SELECT window FROM notification_publications WHERE delivery_execution=?1),
                    (SELECT generation FROM main_windows WHERE conversation=?2),1)",
                )
                .bind(exec)
                .bind(row.try_get::<&str, _>("entry_id")?)
                .fetch_one(&mut *tx)
                .await?
            }
        };
        let place = crate::social::send::Place {
            stage: row.try_get("bot_stage")?,
            entry: row.try_get("entry_id")?,
            recipient: moved.as_ref().and_then(|m| m.binding.clone()),
            native: match &native_group {
                Some(group) => group.clone(),
                None => row.try_get("sender")?,
            },
            group: row.try_get::<&str, _>("scope")? == "group",
            window,
        };
        crate::social::send::follows(
            &mut tx,
            exec,
            operation,
            (&place.stage, &place.entry, place.window),
            place.recipient.as_deref(),
            &place.native,
            None,
        )
        .await?;
        let selected = if let Some(id) = call.artifact().map(String::as_str) {
            if !grants.iter().any(|g| g == "media.open") {
                return Err(Refused("gateway_media_read_not_granted").into());
            }
            let (digest, kind, filename): (String, String, String) = sqlx::query_as(
                "SELECT v.digest,v.kind,v.filename FROM media_versions v JOIN media_version_readers r ON r.version=v.id WHERE v.id=? AND r.reader=?",
            )
            .bind(id)
            .bind(exec)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or(Refused("gateway_artifact_unavailable"))?;
            message["artifact_id"] = json!(id);
            if !call.kind_authorized(&kind) {
                return Err(Refused("gateway_attachment_kind_mismatch").into());
            }
            message["attachment_kind"] = json!(call.kind(&kind));
            let selected = json!({"artifact_id":id,"version":digest});
            if message["name"].is_null() {
                message["name"] = json!(filename);
            }
            Some(selected)
        } else {
            None
        };
        let mut address = json!({"scope":row.try_get::<String,_>("scope")?,"entry":row.try_get::<String,_>("entry_id")?,"bot":row.try_get::<String,_>("bot")?,"chat":native_group.as_deref().unwrap_or(row.try_get("sender")?),"topic":row.try_get::<Option<String>,_>("topic")?});
        let plugin: String = row.try_get("plugin")?;
        if let Some(root) =
            super::native_route::original(&mut tx, &plugin, exec, row.get("entry_id")).await?
        {
            address["topic_root"] = root;
        }
        // These two bind a mention to its place in the text; another gateway may send the names as they are written.
        let binds = matches!(row.try_get::<&str, _>("platform")?, "feishu" | "lark");
        let (rendered, mut mentions) = crate::social::native_content::prepare(
            &mut tx,
            &plugin,
            row.get("entry_id"),
            exec,
            message["text"].as_str().unwrap_or_default(),
        )
        .await?;
        if message.get("text").is_some() {
            message["text"] = json!(rendered);
        }
        let revision: String = row.try_get("revision")?;
        drop(tx);
        if let Some(img) = call.sticker {
            let change = super::stickers::Change::Asked(
                exec.into(),
                operation.into(),
                actor.into(),
                place,
                img,
                spoken,
            );
            super::write(store, super::Change::Sticker(change)).await?;
        }
        let request = |ordinal: i64, method: &str, name: &str, args: Value| calls::Request {
            vision: false,
            plugin: plugin.clone(),
            revision: revision.clone(),
            execution: exec.into(),
            operation: format!("{operation}:gateway:{ordinal}"),
            parent: Some(operation.into()),
            ordinal: Some(ordinal),
            method: method.into(),
            name: name.into(),
            args,
        };
        effects::invoke(
            store,
            effects::Action::Dispatch {
                execution: exec.into(),
                id: operation.into(),
                actor: actor.into(),
            },
        )
        .await?;
        // A send already planned keeps its plan and its children's IDs: main froze text and image
        // in one plan before images were sent alone, and resuming it must not change that plan.
        let frozen: Option<String> = sqlx::query_scalar(
            "SELECT payload FROM operations WHERE namespace=? AND operation_id=?",
        )
        .bind(exec)
        .bind(format!("{operation}:gateway:0"))
        .fetch_optional(store.readers())
        .await?;
        let frozen = frozen
            .as_deref()
            .map(serde_json::from_str::<Value>)
            .transpose()?;
        // Whom it names was settled then too, whatever they are called now.
        if let Some(plan) = &frozen
            && let Some(text) = plan["message"].get("text")
        {
            message["text"] = text.clone();
            mentions = crate::social::native_content::decode(plan)?;
        }
        let merged = frozen.is_some_and(|plan| plan.get("media").is_some());
        // An image is its own effect on every platform, as on QQ: text with its quote and mentions
        // is planned and sent first, then the image alone. A file, or an image sent as a file,
        // keeps its caption.
        let split = !merged
            && selected.is_some()
            && message["attachment_kind"] == "image"
            && message["text"]
                .as_str()
                .is_some_and(|text| !text.is_empty());
        let mut pieces = Vec::new();
        if split {
            let mut text = json!({"text":message["text"]});
            if let Some(event) = message.get("reply_to_event_id") {
                text["reply_to_event_id"] = event.clone();
            }
            let mut image = message;
            if let Some(fields) = image.as_object_mut() {
                fields.remove("text");
                fields.remove("reply_to_event_id");
            }
            pieces.push((text, None, reply, mentions));
            pieces.push((image, selected, None, Vec::new()));
        } else if spoken {
            pieces.push((message, selected, reply, mentions));
        }
        let mut ordinal = 0;
        let mut receipts = Vec::new();
        let mut planned_parts = 0;
        let mut state = "confirmed";
        let mut unplanned = None;
        for (message, selected, reply, mentions) in &pieces {
            let mut planner = request(
                ordinal,
                "gateway.plan_send",
                "gateway.plan_send",
                json!({"route":address,"message":message}),
            );
            ordinal += 1;
            if !mentions.is_empty() {
                planner.args["mentions"] = serde_json::to_value(mentions)?;
            }
            if let Some(media) = selected {
                planner.args["media"] = media.clone();
            }
            if let Some(reply) = reply {
                planner.args["reply"] = reply.clone();
            }
            let planned = self.execute(store, planner.clone()).await?;
            if planned["state"] != "confirmed" {
                if !matches!(planned["state"].as_str(), Some("failed" | "unknown")) {
                    return Err("original gateway plan pending".into());
                }
                state = if planned["state"] == "failed" {
                    "failed"
                } else {
                    "unknown"
                };
                unplanned = Some(planned);
                break;
            }
            let stored = effects::invoke(
                store,
                effects::Action::Read {
                    execution: exec.into(),
                    actor: actor.into(),
                    id: planner.operation,
                },
            )
            .await?;
            let parts = stored["result"]["parts"]
                .as_array()
                .filter(|items| !items.is_empty() && items.len() <= 64)
                .ok_or("invalid original send plan")?;
            let media_parts: Vec<_> = parts.iter().filter_map(|part| part.get("media")).collect();
            let mut visible = parts.iter().filter(|p| p["preparation"] != true);
            let reply_matches = visible.next().and_then(|p| p.get("reply")) == reply.as_ref()
                && visible.all(|p| p.get("reply").is_none());
            let preparations_match = super::preparation::validate(parts);
            // An image planned alone leaves alone: no part of its plan may carry text. A plan whose
            // first part already exists was sent under the rules it was planned with, as main
            // planned text beside a picture, and settles from its parts' receipts.
            let sent: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM operations WHERE namespace=? AND operation_id=?)",
            )
            .bind(exec)
            .bind(format!("{operation}:gateway:{ordinal}"))
            .fetch_one(store.readers())
            .await?;
            let alone = !sent
                && selected.is_some()
                && message["attachment_kind"] == "image"
                && message["text"].as_str().is_none_or(str::is_empty);
            let text_matches = super::gateway_text::validate(parts, message["text"].as_str())
                .is_ok()
                && (!binds && super::gateway_mentions::written(parts)
                    || super::gateway_mentions::validate(parts, mentions).is_ok())
                && !(alone
                    && parts.iter().any(|p| {
                        p.get("text_range").is_some()
                            || p.get("text").is_some_and(|t| !t.is_null() && *t != "")
                    }));
            if !text_matches
                || !preparations_match
                || !reply_matches
                || media_parts.len() != usize::from(selected.is_some())
                || media_parts
                    .first()
                    .is_some_and(|p| Some(*p) != selected.as_ref())
            {
                let failure = json!({"state":"failed","error":if !text_matches {
                    "gateway_plan_text_mismatch"
                } else if !preparations_match {
                    "gateway_plan_preparation_mismatch"
                } else if reply_matches {
                    "gateway_plan_media_mismatch"
                } else { "gateway_plan_reply_mismatch" },"receipts":receipts});
                return Ok(Some(
                    effects::invoke(
                        store,
                        effects::Action::Settle {
                            execution: exec.into(),
                            id: operation.into(),
                            outcome: effects::Outcome::Failed,
                            result: failure.to_string(),
                        },
                    )
                    .await?,
                ));
            }
            planned_parts += parts.len();
            let places = super::gateway_mentions::places(
                parts,
                message["text"].as_str().unwrap_or_default(),
            );
            for (i, part) in parts.iter().enumerate() {
                let method = if part["preparation"] == true {
                    "gateway.prepare_part"
                } else {
                    "gateway.dispatch_part"
                };
                let mut child = request(
                    ordinal,
                    method,
                    method,
                    json!({"route":address,"part":part,"part_ordinal":i}),
                );
                ordinal += 1;
                super::gateway_mentions::attach(&mut child.args, mentions, places[i])?;
                if let Some(media) = part.get("media") {
                    child.args["media"] = media.clone();
                    child.args["purpose"] = json!("deliver");
                }
                if let Some(reply) = part.get("reply") {
                    child.args["reply"] = reply.clone();
                }
                {
                    let mut reader = store.readers().begin().await?;
                    super::preparation::attach(&mut reader, &mut child).await?;
                }
                let outcome = self.execute(store, child.clone()).await?;
                if !matches!(
                    outcome["state"].as_str(),
                    Some("confirmed" | "failed" | "unknown")
                ) {
                    return Err("original gateway dispatch pending".into());
                }
                let receipt = effects::invoke(
                    store,
                    effects::Action::Read {
                        execution: exec.into(),
                        actor: actor.into(),
                        id: child.operation,
                    },
                )
                .await?;
                if receipt["state"] != "confirmed" {
                    state = if receipt["state"] == "failed" {
                        "failed"
                    } else {
                        "unknown"
                    };
                }
                receipts.push(receipt);
                if state != "confirmed" {
                    break;
                }
            }
            if state != "confirmed" {
                break;
            }
        }
        let mut result = match unplanned {
            Some(planned) if receipts.is_empty() => json!({"plan":planned}),
            Some(planned) => json!({"parts":receipts,"planned":planned_parts,"plan":planned}),
            None => json!({"parts":receipts,"planned":planned_parts}),
        };
        let sticker =
            crate::social::send::sticker(&mut *store.readers().acquire().await?, exec, operation)
                .await?;
        if let Some(sticker) = sticker {
            result["sticker"] = sticker;
        }
        let outcome = match state {
            "confirmed" => effects::Outcome::Confirmed,
            "failed" => effects::Outcome::Failed,
            _ => effects::Outcome::Unknown,
        };
        effects::invoke(
            store,
            effects::Action::Settle {
                execution: exec.into(),
                id: operation.into(),
                outcome,
                result: result.to_string(),
            },
        )
        .await?;
        Ok(Some(json!({"state":state,"result":result})))
    }
}
