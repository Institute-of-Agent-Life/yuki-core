//! A Work move is a destination choice, never a replacement for the source or its authority.
use crate::{
    Result,
    runtime::effects,
    social::{
        content::{Canonical, Message, Stored, stored_target},
        destination::Refused,
    },
    tools::contract::{Refusal, Target},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(crate) struct Route {
    pub entry: String,
    pub platform: String,
    pub stage: String,
    /// The recipient's binding; a group has none.
    pub binding: Option<String>,
    pub native: String,
    pub bot: String,
    pub generation: i64,
    /// A group's route as it was chosen.
    pub revision: Option<i64>,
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
        let home = match conversation(db, exec).await? {
            Some(home) => home,
            None => match crate::host::notification::binding(db, exec).await? {
                Some((_, entry, receiver)) => match notice(db, &entry, &receiver).await? {
                    Some(home) => home,
                    None => return Ok(None),
                },
                None => return Ok(None),
            },
        };
        return Ok(Some(chosen(db, exec, op, home).await?));
    };
    let r = sqlx::query(
        "SELECT d.id,d.actor_stage,d.bot_stage,c.native,c.platform,b.native AS bot,m.generation
         FROM personal_work_moves m JOIN entries d ON d.id=m.destination AND d.scope='private' AND d.closed_at IS NULL
         JOIN work_nodes n ON n.id=m.work AND n.parent IS NULL
         JOIN persons owner ON owner.id=n.principal AND owner.enabled
         JOIN persons root ON root.id=coalesce(owner.current_root,owner.id) AND root.enabled
         JOIN assignments a ON a.id=d.actor_stage AND a.status='active' AND a.kind='person'
         JOIN persons recipient ON recipient.id=a.original_person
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
        revision: None,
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
        revision: None,
    }))
}

/// Where a plugin's notification to an App or ACP conversation is told, and what Yuki makes of it: there.
async fn notice(db: &mut SqliteConnection, entry: &str, receiver: &str) -> Result<Option<Route>> {
    let r = sqlx::query(
        "SELECT d.id,d.actor_stage,d.bot_stage,c.native,c.platform,b.native AS bot,coalesce(w.generation,1) AS generation
         FROM entries d JOIN assignments a ON a.id=d.actor_stage AND a.status='active' AND a.kind='person'
         JOIN accounts c ON c.id=a.account_id AND c.platform IN('app','acp')
         JOIN assignments s ON s.id=d.bot_stage AND s.status='active' AND s.kind='self'
         JOIN accounts b ON b.id=s.account_id AND b.platform=c.platform AND b.namespace=c.namespace
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE d.id=? AND d.bot_stage=? AND d.scope='private' AND d.closed_at IS NULL",
    )
    .bind(entry)
    .bind(receiver)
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
        revision: None,
    }))
}

/// Where a send of an App or ACP turn goes: home, or the one conversation or binding that it names. A person alone
/// names none here, as they may be reached in several places: the model is told which there are.
async fn chosen(db: &mut SqliteConnection, exec: &str, op: &str, home: Route) -> Result<Route> {
    let asked: Option<(Option<String>, bool)> = sqlx::query_as(
        "SELECT json_extract(payload,'$.target'),coalesce(json_extract(payload,'$.reply_to'),json_extract(payload,'$.reply_to_event_id')) IS NOT NULL
         FROM operations WHERE namespace=? AND operation_id=? AND target='send'",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *db)
    .await?;
    let Some((Some(raw), quotes)) = asked else {
        return Ok(home);
    };
    let target = match stored_target(Some(&serde_json::from_str(&raw)?))? {
        None => return Ok(home),
        Some(Stored::Target(Target::Person(id))) => return Err(bindings(db, &id).await),
        Some(Stored::Target(target)) => Canonical::resolve(db, target).await?,
        Some(Stored::Canonical(target)) => target,
        Some(Stored::Legacy { .. }) => return Err(Refused("target_entry_mismatch").into()),
    };
    if target.matches(db, &home.entry).await? {
        if target.kind == "person"
            && target.conversation_id.is_none()
            && target.binding_id.is_none()
        {
            return Err(bindings(db, &target.target_id).await);
        }
        return Ok(home);
    }
    if quotes {
        // Only what was said where the message goes can be quoted there.
        return Err(Refused("reply_event_unavailable").into());
    }
    if target.kind == "space" {
        return group(db, &target).await;
    }
    if target.conversation_id.is_none() && target.binding_id.is_none() {
        return Err(bindings(db, &target.target_id).await);
    }
    if !known(db, &target.target_id).await? {
        return Err(Refused("contact_not_allowed").into());
    }
    let rows = sqlx::query(
        "SELECT d.id,d.actor_stage,d.bot_stage,c.native,c.platform,b.native AS bot,coalesce(w.generation,1) AS generation
         FROM entries d JOIN assignments a ON a.id=d.actor_stage AND a.status='active' AND a.kind='person'
         JOIN persons p ON p.id=a.original_person JOIN persons t ON t.id=lower(?1)
         JOIN accounts c ON c.id=a.account_id
         JOIN assignments s ON s.id=d.bot_stage AND s.status='active' AND s.kind='self'
         JOIN accounts b ON b.id=s.account_id AND b.platform=c.platform AND b.namespace=c.namespace
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE d.scope='private' AND d.closed_at IS NULL
           AND coalesce(p.current_root,p.id)=coalesce(t.current_root,t.id)
           AND (?2 IS NULL OR d.id=lower(?2)) AND (?3 IS NULL OR a.id=lower(?3)) ORDER BY d.id LIMIT 2",
    )
    .bind(&target.target_id)
    .bind(&target.conversation_id)
    .bind(target.binding_id.as_ref().filter(|_| target.conversation_id.is_none()))
    .fetch_all(db)
    .await?;
    let r = match rows.as_slice() {
        [r] => r,
        [] => return Err(Refused("binding_unavailable").into()),
        _ => return Err(Refused("conversation_required").into()),
    };
    Ok(Route {
        entry: r.get("id"),
        platform: r.get("platform"),
        stage: r.get("bot_stage"),
        binding: r.get("actor_stage"),
        native: r.get("native"),
        bot: r.get("bot"),
        generation: r.get("generation"),
        revision: None,
    })
}

/// Whether Yuki may write to this person: they are not paused, and have written to her.
async fn known(db: &mut SqliteConnection, person: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM persons t JOIN persons root ON root.id=coalesce(t.current_root,t.id) AND root.enabled
           JOIN persons p ON coalesce(p.current_root,p.id)=root.id JOIN events e ON e.raw_actor=p.id
           WHERE t.id=lower(?) AND json_extract(e.envelope,'$.kind')='message')",
    )
    .bind(person)
    .fetch_one(db)
    .await?)
}

/// The refusal of a send that names only a person, with the bindings to choose from.
async fn bindings(db: &mut SqliteConnection, person: &str) -> crate::Error {
    let found: Result<Vec<(String, String, String)>> = async {
        if !known(db, person).await? {
            return Err(Refused("contact_not_allowed").into());
        }
        Ok(sqlx::query_as(
            "SELECT a.id,c.platform,coalesce(a.display_name,'') FROM persons t
             JOIN persons p ON coalesce(p.current_root,p.id)=coalesce(t.current_root,t.id)
             JOIN assignments a ON a.original_person=p.id AND a.kind='person' AND a.status='active'
             JOIN accounts c ON c.id=a.account_id WHERE t.id=lower(?) ORDER BY a.id",
        )
        .bind(person)
        .fetch_all(&mut *db)
        .await?)
    }
    .await;
    match found {
        Ok(rows) => {
            let mut refusal = Refusal::new(
                "binding_required",
                "请从 bindings 里选一个入口，用 binding_id 再发；未发送。",
            );
            refusal.choices = json!({"bindings":rows.into_iter().map(|(id, platform, name)|
                json!({"binding_id":id,"platform":platform,"display_name":name})).collect::<Vec<_>>()});
            refusal.into()
        }
        Err(error) => error,
    }
}

/// The one group a send names, by the route it has now, on whichever platform it is. As upstream's
/// `SocialService.check_target` and `route` have it, any group Yuki stands in may be written to: the
/// person whose turn it is need not have been heard there.
async fn group(db: &mut SqliteConnection, target: &Canonical) -> Result<Route> {
    let rows: Vec<(String, String, i64)> = sqlx::query_as(
        "SELECT d.id,d.space,coalesce(w.generation,1) FROM contact_spaces s
         JOIN entries d ON d.scope='group' AND d.closed_at IS NULL AND (s.space_key=d.space OR s.id=lower(d.space))
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE s.id=lower(?1) AND (?2 IS NOT NULL OR d.topic IS NULL) ORDER BY d.id",
    )
    .bind(&target.target_id)
    .bind(&target.conversation_id)
    .fetch_all(&mut *db)
    .await?;
    let mut refused = "space_not_allowed";
    let mut found = None;
    for (entry, space, generation) in rows {
        if !target.matches(db, &entry).await? {
            continue;
        }
        let Ok((platform, namespace, native)) =
            serde_json::from_str::<(String, String, String)>(&space)
        else {
            continue;
        };
        let (stage, revision, open) = if platform == "qq" {
            match crate::host::participation::qq_route(db, &namespace, &native).await? {
                Some((stage, revision, open)) => (stage, Some(revision), open),
                None => {
                    refused = "group_unavailable";
                    continue;
                }
            }
        } else {
            let Some(stage) = receiver(db, &platform, &namespace, &entry).await? else {
                refused = "group_unavailable";
                continue;
            };
            let closed = crate::ingress::group_recovery::closed(db, Some(&space), &stage).await?;
            (stage, None, !closed)
        };
        if !open {
            refused = "route_paused";
            continue;
        }
        if found.is_some() {
            return Err(Refused("conversation_required").into());
        }
        let bot: String = sqlx::query_scalar(
            "SELECT a.native FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.id=?",
        )
        .bind(&stage)
        .fetch_one(&mut *db)
        .await?;
        found = Some(Route {
            entry,
            platform,
            stage,
            binding: None,
            native,
            bot,
            generation,
            revision,
        });
    }
    found.ok_or_else(|| Refused(refused).into())
}

/// The one Bot of a gateway plugin that has heard a group, while that gateway is on.
async fn receiver(
    db: &mut SqliteConnection,
    platform: &str,
    namespace: &str,
    entry: &str,
) -> Result<Option<String>> {
    let stages: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT i.bot_stage FROM host_installations i
         JOIN assignments s ON s.id=i.bot_stage AND s.status='active' AND s.kind='self'
         WHERE i.platform=? AND i.namespace=? AND i.enabled
           AND EXISTS(SELECT 1 FROM events e WHERE e.entry_id=? AND e.bot_stage=i.bot_stage) LIMIT 2",
    )
    .bind(platform)
    .bind(namespace)
    .bind(entry)
    .fetch_all(db)
    .await?;
    Ok(match stages.as_slice() {
        [stage] => Some(stage.clone()),
        _ => None,
    })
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
        || address["scope"]
            != if dest.binding.is_some() {
                "private"
            } else {
                "group"
            }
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
    if let Some(event) = message.reply_to {
        // An App shows no quote, so the answer just follows; what it answers must still stand there.
        let there: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM events e WHERE e.id=? AND e.entry_id=? AND json_extract(e.envelope,'$.kind')='message'
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id))",
        )
        .bind(event)
        .bind(&dest.entry)
        .fetch_one(&mut *db)
        .await?;
        if !there {
            return Err(Refused("reply_event_unavailable").into());
        }
    }
    let at = (dest.stage.as_str(), dest.entry.as_str(), dest.generation);
    crate::social::send::follows(
        db,
        exec,
        op,
        at,
        dest.binding.as_deref(),
        &dest.native,
        None,
    )
    .await?;
    let text = crate::social::content::outbound_text(&message.text);
    let spoken = !text.is_empty() || message.artifact().is_some();
    if let Some(img) = &message.sticker {
        let at = crate::social::send::Place {
            stage: dest.stage.clone(),
            entry: dest.entry.clone(),
            recipient: dest.binding.clone(),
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
