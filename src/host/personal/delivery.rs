//! A Work move is a destination choice, never a replacement for the source or its authority.
use crate::{
    Result,
    runtime::effects,
    social::{content::Message, destination::Refused},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(crate) struct Route {
    pub entry: String,
    pub platform: String,
    pub stage: String,
    pub binding: String,
    pub native: String,
    pub bot: String,
    pub generation: i64,
}

pub(crate) async fn route(
    db: &mut SqliteConnection,
    exec: &str,
    op: &str,
) -> Result<Option<Route>> {
    let location: Option<String> = sqlx::query_scalar(
        "SELECT location FROM personal_send_moves WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *db)
    .await?;
    let Some(location) = location else {
        return conversation(db, exec).await;
    };
    let r = sqlx::query(
        "SELECT d.id,d.actor_stage,d.bot_stage,c.native,c.platform,b.native AS bot,m.generation
         FROM personal_work_moves m JOIN entries d ON d.id=m.destination AND d.scope='private' AND d.closed_at IS NULL
         JOIN work_nodes n ON n.id=m.work AND n.parent IS NULL
         JOIN persons owner ON owner.id=n.principal AND owner.enabled
         JOIN persons root ON root.id=coalesce(owner.current_root,owner.id) AND root.enabled
         JOIN assignments a ON a.id=d.actor_stage AND a.status='active' AND a.kind='person'
         JOIN persons recipient ON recipient.id=a.original_person AND recipient.enabled
         JOIN assignments s ON s.id=d.bot_stage AND s.status='active' AND s.kind='self'
         JOIN accounts c ON c.id=a.account_id
         JOIN accounts b ON b.id=s.account_id AND b.platform=c.platform AND b.namespace=c.namespace
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE m.id=? AND m.generation=coalesce(w.generation,1)
           AND root.id=coalesce(recipient.current_root,recipient.id)
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=m.event)
           AND NOT EXISTS(SELECT 1 FROM work_sources ws JOIN invalidated_sources i ON i.source=ws.event WHERE ws.work=n.id)",
    ).bind(location).fetch_optional(db).await?.ok_or(Refused("work_destination_unavailable"))?;
    Ok(Some(Route {
        entry: r.get("id"),
        platform: r.get("platform"),
        stage: r.get("bot_stage"),
        binding: r.get("actor_stage"),
        native: r.get("native"),
        bot: r.get("bot"),
        generation: r.get("generation"),
    }))
}

/// Where a turn of an App or ACP conversation answers: there. No gateway carries it.
async fn conversation(db: &mut SqliteConnection, exec: &str) -> Result<Option<Route>> {
    let r = sqlx::query(
        "SELECT d.id,d.actor_stage,d.bot_stage,c.native,c.platform,b.native AS bot,coalesce(w.generation,1) AS generation
         FROM executions x JOIN events e ON e.id=x.source
         JOIN entries d ON d.id=e.entry_id AND d.scope='private' AND d.closed_at IS NULL
         JOIN assignments a ON a.id=d.actor_stage AND a.status='active' AND a.kind='person'
         JOIN accounts c ON c.id=a.account_id AND c.platform IN('app','acp')
         JOIN assignments s ON s.id=d.bot_stage AND s.status='active' AND s.kind='self'
         JOIN accounts b ON b.id=s.account_id AND b.platform=c.platform AND b.namespace=c.namespace
         LEFT JOIN main_turns t ON t.execution=x.id LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE x.id=? AND coalesce(t.window,w.generation,1)=coalesce(w.generation,1)",
    )
    .bind(exec)
    .fetch_optional(db)
    .await?;
    Ok(r.map(|r| Route {
        entry: r.get("id"),
        platform: r.get("platform"),
        stage: r.get("bot_stage"),
        binding: r.get("actor_stage"),
        native: r.get("native"),
        bot: r.get("bot"),
        generation: r.get("generation"),
    }))
}

pub(crate) async fn gateway(
    db: &mut SqliteConnection,
    exec: &str,
    parent: Option<&str>,
    plugin: &str,
    args: &Value,
) -> Result<bool> {
    let Some(parent) = parent else {
        return Ok(false);
    };
    let Some(dest) = route(db, exec, parent).await? else {
        return Ok(false);
    };
    let address = &args["route"];
    let bound: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM host_installations WHERE plugin=? AND platform=? AND bot_stage=? AND enabled)",
    ).bind(plugin).bind(&dest.platform).bind(&dest.stage).fetch_one(db).await?;
    if !bound
        || address["scope"] != "private"
        || address["entry"] != dest.entry
        || address["bot"] != dest.bot
        || address["chat"] != dest.native
    {
        return Err(Refused("work_destination_unavailable").into());
    }
    Ok(true)
}

/// App and ACP conversation delivery has no external transport. Publish the
/// outbound row, immutable media references and operation receipt atomically.
pub(super) async fn publish(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
) -> Result<Value> {
    effects::authorize(db, exec, actor, true).await?;
    let dest = route(db, exec, op)
        .await?
        .ok_or(Refused("work_destination_unavailable"))?;
    if !matches!(dest.platform.as_str(), "app" | "acp") {
        return Err(Refused("work_destination_unavailable").into());
    }
    let payload: String = sqlx::query_scalar(
        "SELECT payload FROM operations WHERE namespace=? AND operation_id=? AND target='send'",
    )
    .bind(exec)
    .bind(op)
    .fetch_one(&mut *db)
    .await?;
    let message = Message::delivered(db, exec, op, &payload).await?;
    if message.target.is_some() || message.reply_to.is_some() {
        return Err(Refused("work_destination_unavailable").into());
    }
    let at = (dest.stage.as_str(), dest.entry.as_str(), dest.generation);
    crate::social::send::follows(db, exec, op, at, Some(&dest.binding), &dest.native, None).await?;
    let text = crate::social::content::outbound_text(&message.text);
    let spoken = !text.is_empty() || message.artifact().is_some();
    if let Some(img) = &message.sticker {
        let at = crate::social::send::Place {
            stage: dest.stage.clone(),
            entry: dest.entry.clone(),
            recipient: Some(dest.binding.clone()),
            native: dest.native.clone(),
            group: false,
            window: dest.generation,
        };
        crate::social::send::picture_elsewhere(db, (exec, op, actor), &at, img, spoken).await?;
    }
    let mut part = json!({"text":text});
    if message.is_sticker {
        part = crate::host::stickers::labelled(db, exec, op, &part.to_string()).await?;
    }
    if let Some(id) = message.artifact() {
        let (kind,name): (String,String) = sqlx::query_as(
            "SELECT v.kind,v.filename FROM media_versions v JOIN media_version_readers r ON r.version=v.id
             WHERE r.reader=? AND v.id=? AND v.digest IS NOT NULL",
        ).bind(exec).bind(id).fetch_optional(&mut *db).await?.ok_or(Refused("work_artifact_unavailable"))?;
        if !message.kind_authorized(&kind) {
            return Err(Refused("work_attachment_kind_mismatch").into());
        }
        part["name"] = json!(message.name().unwrap_or(&name));
        part["artifact_id"] = json!(id);
    }
    let dispatch = effects::apply(
        db,
        &effects::Action::Dispatch {
            execution: exec.into(),
            actor: actor.into(),
            id: op.into(),
        },
    )
    .await?;
    if dispatch["dispatch_now"] != true {
        return effects::receipt(db, exec, op).await;
    }
    let mut receipt = json!({"conversation_id":dest.entry,"status":"sent"});
    if let Some(sticker) = crate::social::send::sticker(db, exec, op).await? {
        receipt["sticker"] = sticker;
    }
    if !spoken {
        // A sticker asked for alone: nothing is said until it is its own message.
        receipt["status"] = json!("accepted");
        return settle(db, exec, op, &receipt).await;
    }
    if let Some(id) = message.artifact() {
        sqlx::query("INSERT INTO social_part_versions VALUES(?,?,?)")
            .bind(exec)
            .bind(op)
            .bind(id)
            .execute(&mut *db)
            .await?;
    }
    let outbound: i64 = sqlx::query_scalar(
        "INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,observed_at)
         VALUES(?,?,?,?,?,?,?,CAST(unixepoch('subsec')*1000 AS INTEGER)) RETURNING id",
    ).bind(dest.stage).bind(&dest.entry).bind(format!("personal:{exec}:{op}")).bind(exec).bind(op)
        .bind(actor).bind(part.to_string()).fetch_one(&mut *db).await?;
    let event: i64 = sqlx::query_scalar("SELECT event FROM personal_live_deliveries WHERE id=?")
        .bind(outbound)
        .fetch_one(&mut *db)
        .await?;
    receipt["event_id"] = json!(event);
    settle(db, exec, op, &receipt).await
}

async fn settle(db: &mut SqliteConnection, exec: &str, op: &str, receipt: &Value) -> Result<Value> {
    effects::apply(
        db,
        &effects::Action::Settle {
            execution: exec.into(),
            id: op.into(),
            outcome: effects::Outcome::Confirmed,
            result: receipt.to_string(),
        },
    )
    .await
}
