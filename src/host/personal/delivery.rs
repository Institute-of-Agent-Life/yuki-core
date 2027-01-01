//! A Work move is a destination choice, never a replacement for the source or its authority.
use crate::{
    Result,
    identity::entry,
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
    /// For another person's conversation, the message by which Yuki knows them.
    pub known: Option<i64>,
}
/// Where a send goes, and what to open first where nothing was said there yet.
struct Place {
    route: Route,
    opens: Option<entry::Action>,
}
impl From<Route> for Place {
    fn from(route: Route) -> Self {
        Place { route, opens: None }
    }
}

pub(crate) async fn route(
    db: &mut SqliteConnection,
    exec: &str,
    op: &str,
) -> Result<Option<Route>> {
    match place(db, exec, op).await? {
        Some(place) if place.opens.is_some() => {
            Err(Refused("conversation_entry_unavailable").into())
        }
        place => Ok(place.map(|place| place.route)),
    }
}

/// Settle where a send goes before it is delivered: the conversation it opens, and the message by which Yuki knows
/// whom she writes to, so that the turn is erased with them.
pub(crate) async fn settled(
    store: &crate::store::Store,
    exec: &str,
    actor: &str,
    op: &str,
) -> Result<Option<Route>> {
    let found = place(&mut *store.readers().acquire().await?, exec, op).await?;
    if found
        .as_ref()
        .is_some_and(|p| p.opens.is_some() || p.route.known.is_some())
    {
        super::write(
            store,
            super::Request::OpenSend(exec.into(), actor.into(), op.into()),
        )
        .await?;
        return route(&mut *store.readers().acquire().await?, exec, op).await;
    }
    Ok(found.map(|place| place.route))
}
pub(super) async fn open(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
) -> Result<Value> {
    effects::authorize(db, exec, actor, true).await?;
    let Some(place) = place(db, exec, op).await? else {
        return Ok(Value::Null);
    };
    if let Some(action) = &place.opens {
        entry::apply(db, action).await?;
    }
    if let Some(event) = place.route.known {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(exec)
            .bind(event)
            .execute(db)
            .await?;
    }
    Ok(Value::Null)
}

/// Refuses what a subtask would send to the account it was asked from once somebody else holds that account. The
/// oracle asks nobody and sends (`social/service.py`, `route`); what was asked in private is not for the new holder.
async fn kept(db: &mut SqliteConnection, exec: &str, binding: Option<&str>) -> Result<()> {
    if let Some(binding) = binding
        && let Some(gone) = effects::handed_on(db, exec).await?
        && sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM assignments there JOIN assignments gone ON gone.account_id=there.account_id
             WHERE there.id=? AND gone.id=?)",
        )
        .bind(binding)
        .bind(&gone)
        .fetch_one(db)
        .await?
    {
        return Err(Refused("conversation_entry_unavailable").into());
    }
    Ok(())
}
/// The same for something done in a conversation, such as a recall.
pub(crate) async fn withheld(db: &mut SqliteConnection, exec: &str, entry: &str) -> Result<()> {
    let holder: Option<String> = sqlx::query_scalar(
        "SELECT actor_stage FROM entries WHERE id=? AND actor_stage IS NOT NULL",
    )
    .bind(entry)
    .fetch_optional(&mut *db)
    .await?;
    kept(db, exec, holder.as_deref()).await
}

async fn place(db: &mut SqliteConnection, exec: &str, op: &str) -> Result<Option<Place>> {
    let found = named(db, exec, op).await?;
    if let Some(place) = &found {
        kept(db, exec, place.route.binding.as_deref()).await?;
    } else if let Some((home, _)) = home(db, exec).await? {
        withheld(db, exec, &home).await?;
    }
    Ok(found)
}

async fn named(db: &mut SqliteConnection, exec: &str, op: &str) -> Result<Option<Place>> {
    let location: Option<String> = sqlx::query_scalar(
        "SELECT location FROM personal_send_moves WHERE execution=? AND operation=?",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *db)
    .await?;
    let Some(location) = location else {
        let Some(home) = conversation(db, exec).await? else {
            let told = match crate::host::notification::binding(db, exec).await? {
                Some((_, entry, receiver)) => notice(db, &entry, &receiver).await?,
                None => None,
            };
            let named = elsewhere(db, exec, op).await?;
            return Ok(named.or(told.map(Place::from)));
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
    Ok(Some(
        Route {
            entry: r.get("id"),
            platform: r.get("platform"),
            stage: r.get("bot_stage"),
            binding: r.get("actor_stage"),
            native: r.get("native"),
            bot: r.get("bot"),
            generation: r.get("generation"),
            revision: None,
            known: None,
        }
        .into(),
    ))
}

/// Where a turn of an App or ACP conversation answers: there. No gateway carries it. Yuki's own notice to a person
/// goes to the place they set, also through a gateway other than QQ's.
async fn conversation(db: &mut SqliteConnection, exec: &str) -> Result<Option<Route>> {
    let r = sqlx::query(
        "SELECT d.id,d.actor_stage,d.bot_stage,c.native,c.platform,b.native AS bot,coalesce(w.generation,1) AS generation
         FROM executions x LEFT JOIN events e ON e.id=x.source
         LEFT JOIN proactive_turns p ON p.origin=x.origin AND x.source IS NULL
         JOIN entries d ON d.id=coalesce(e.entry_id,p.entry) AND d.scope='private' AND d.closed_at IS NULL
         JOIN assignments a ON a.id=d.actor_stage AND a.status='active' AND a.kind='person'
         JOIN accounts c ON c.id=a.account_id AND (c.platform IN('app','acp') OR (p.id IS NOT NULL AND c.platform<>'qq'))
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
        known: None,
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
        known: None,
    }))
}

/// Where a send of an App or ACP turn goes: home, or the one conversation or binding that it names. A person alone
/// names none here, as they may be reached in several places: the model is told which there are.
async fn chosen(db: &mut SqliteConnection, exec: &str, op: &str, home: Route) -> Result<Place> {
    let Some((raw, quotes)) = asked(db, exec, op).await? else {
        return Ok(home.into());
    };
    let target = match stored_target(Some(&raw))? {
        None => return Ok(home.into()),
        Some(_) if report(db, exec).await? => return Err(Refused("permission_denied").into()),
        Some(Stored::Target(Target::Person(id))) => return Err(bindings(db, &id).await),
        Some(Stored::Target(target)) => Canonical::resolve(db, target).await?,
        Some(Stored::Canonical(target)) => target,
        Some(Stored::Legacy { .. }) => return Err(Refused("target_entry_mismatch").into()),
    };
    let alone = target.conversation_id.is_none() && target.binding_id.is_none();
    if target.matches(db, &home.entry).await? {
        if target.kind == "person" && alone {
            return Err(bindings(db, &target.target_id).await);
        }
        return Ok(home.into());
    }
    if quotes {
        // Only what was said where the message goes can be quoted there.
        return Err(Refused("reply_event_unavailable").into());
    }
    if target.kind == "space" {
        return group(db, &target).await;
    }
    if alone {
        return Err(bindings(db, &target.target_id).await);
    }
    person(db, &home.stage, &target).await
}

/// Whether this turn is Yuki's own report, which speaks only in the conversation it was given.
async fn report(db: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM executions x JOIN proactive_turns p ON p.origin=x.origin WHERE x.id=?)",
    )
    .bind(exec)
    .fetch_one(db)
    .await?)
}

/// The target a send names, and whether it quotes a message.
async fn asked(db: &mut SqliteConnection, exec: &str, op: &str) -> Result<Option<(Value, bool)>> {
    let asked: Option<(Option<String>, bool)> = sqlx::query_as(
        "SELECT json_extract(payload,'$.target'),coalesce(json_extract(payload,'$.reply_to'),json_extract(payload,'$.reply_to_event_id')) IS NOT NULL
         FROM operations WHERE namespace=? AND operation_id=? AND target='send'",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(db)
    .await?;
    Ok(match asked {
        Some((Some(raw), quotes)) => Some((serde_json::from_str(&raw)?, quotes)),
        _ => None,
    })
}

/// Where a send goes that names another conversation than the turn's own; None for one that stays there. Yuki
/// writes to any enabled person who has written to her, and to any group that is open to her, whoever's turn it is
/// (upstream `social/service.py`, `send_target`, `check_target`, `route`). A report and a plugin's notice speak
/// only where they are (`social/agent_adapter.py`, `require_notification_recipient`).
async fn elsewhere(db: &mut SqliteConnection, exec: &str, op: &str) -> Result<Option<Place>> {
    let Some((raw, _)) = asked(db, exec, op).await? else {
        return Ok(None);
    };
    let stored = stored_target(Some(&raw))?;
    if stored.is_none() {
        return Ok(None);
    }
    if report(db, exec).await? {
        return Err(Refused("permission_denied").into());
    }
    let notice = crate::host::notification::binding(db, exec).await?;
    if let Some((_, home, _)) = &notice {
        let group: bool = sqlx::query_scalar("SELECT scope='group' FROM entries WHERE id=?")
            .bind(home)
            .fetch_one(&mut *db)
            .await?;
        if group {
            return Err(Refused("permission_denied").into());
        }
    }
    let target = match stored {
        Some(Stored::Target(target)) => Canonical::resolve(db, target).await?,
        Some(Stored::Canonical(target)) => target,
        // `destination::select` reads these: they only ever named the turn's own conversation.
        _ => return Ok(None),
    };
    let Some((home, near)) = home(db, exec).await? else {
        return Ok(None);
    };
    if target.matches(db, &home).await? {
        return Ok(None);
    }
    if notice.is_some() {
        let own = Canonical {
            kind: target.kind.clone(),
            target_id: target.target_id.clone(),
            conversation_id: None,
            binding_id: None,
        };
        if target.kind != "person" || !own.matches(db, &home).await? {
            return Err(Refused("permission_denied").into());
        }
    }
    Ok(Some(match target.kind.as_str() {
        "space" => group(db, &target).await?,
        _ => person(db, &near, &target).await?,
    }))
}

/// The turn's own conversation, and the Bot it is held with.
async fn home(db: &mut SqliteConnection, exec: &str) -> Result<Option<(String, String)>> {
    let found: Option<(String, Option<String>)> = sqlx::query_as(
        "WITH RECURSIVE up(id) AS(SELECT ?1 UNION SELECT o.parent FROM up JOIN executions x ON x.id=up.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
         SELECT t.conversation,coalesce(d.bot_stage,
           (SELECT e.bot_stage FROM up JOIN executions x ON x.id=up.id JOIN events e ON e.id=x.source LIMIT 1),
           (SELECT e.bot_stage FROM events e WHERE e.entry_id=d.id AND e.bot_stage IS NOT NULL ORDER BY e.id DESC LIMIT 1))
         FROM main_turns t JOIN entries d ON d.id=t.conversation WHERE t.execution=?1",
    )
    .bind(exec)
    .fetch_optional(db)
    .await?;
    Ok(found.map(|(entry, near)| (entry, near.unwrap_or_default())))
}

/// One conversation of a person: the one the call names, or by their account beside the Bot of this turn, or by
/// the only account they can be reached at. Nothing is guessed between several.
async fn person(db: &mut SqliteConnection, near: &str, target: &Canonical) -> Result<Place> {
    let Some(known) = known(db, &target.target_id, None).await? else {
        return Err(Refused("contact_not_allowed").into());
    };
    let named = target.conversation_id.is_some();
    let binding = target.binding_id.as_ref().filter(|_| !named);
    let rows = sqlx::query(
        "SELECT a.id AS actor_stage,c.native,c.platform,s.id AS bot_stage,b.native AS bot,d.id AS entry,coalesce(w.generation,1) AS generation,
           CASE WHEN c.platform IN('app','acp') THEN 2 WHEN s.id=?4 THEN 0 ELSE 1 END AS distance
         FROM persons t JOIN persons root ON root.id=coalesce(t.current_root,t.id) AND root.enabled
         JOIN persons p ON coalesce(p.current_root,p.id)=root.id
         JOIN assignments a ON a.original_person=p.id AND a.kind='person' AND a.status='active'
         JOIN accounts c ON c.id=a.account_id
         JOIN accounts b ON b.platform=c.platform AND b.namespace=c.namespace
         JOIN assignments s ON s.account_id=b.id AND s.kind='self' AND s.status='active'
         LEFT JOIN entries d ON d.scope='private' AND d.actor_stage=a.id AND d.bot_stage=s.id AND d.closed_at IS NULL AND (d.topic IS NULL OR d.id=lower(?2))
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE t.id=lower(?1) AND (?2 IS NULL OR d.id=lower(?2)) AND (?3 IS NULL OR a.id=lower(?3))
           AND CASE WHEN c.platform IN('app','acp') THEN d.id IS NOT NULL
             WHEN c.platform='qq' THEN EXISTS(SELECT 1 FROM participation_qq_receivers r WHERE r.stage=s.id)
             ELSE EXISTS(SELECT 1 FROM host_installations i WHERE i.bot_stage=s.id AND i.platform=b.platform AND i.enabled) END
         ORDER BY distance,a.id,s.id",
    )
    .bind(&target.target_id)
    .bind(&target.conversation_id)
    .bind(binding)
    .bind(near)
    .fetch_all(&mut *db)
    .await?;
    let nearest = rows.first().map(|r| r.get::<i64, _>("distance"));
    let mut close = rows
        .iter()
        .filter(|r| Some(r.get::<i64, _>("distance")) == nearest);
    let r = match (close.next(), close.next()) {
        (Some(r), None) => r,
        (None, _) if named => return Err(Refused("conversation_entry_unavailable").into()),
        (None, _) if binding.is_some() => return Err(Refused("binding_unavailable").into()),
        (None, _) => return Err(Refused("route_paused").into()),
        (Some(_), Some(_)) if binding.is_some() => return Err(Refused("ambiguous").into()),
        (Some(_), Some(_)) => return Err(bindings(db, &target.target_id).await),
    };
    let (actor, stage): (String, String) = (r.get("actor_stage"), r.get("bot_stage"));
    let there: Option<String> = r.get("entry");
    let known = match &there {
        Some(entry) => self::known(db, &target.target_id, Some(entry)).await?,
        None => Some(known),
    };
    Ok(Place {
        opens: there.is_none().then(|| entry::Action::Private {
            actor: actor.clone(),
            bot: stage.clone(),
            topic: None,
        }),
        route: Route {
            entry: there.unwrap_or_default(),
            platform: r.get("platform"),
            stage,
            binding: Some(actor),
            native: r.get("native"),
            bot: r.get("bot"),
            generation: r.get("generation"),
            revision: None,
            known,
        },
    })
}

/// The message by which Yuki may write to this person: they are not paused, and have written to her. The newest one,
/// in the conversation `there` if they wrote in it.
pub(crate) async fn known(
    db: &mut SqliteConnection,
    person: &str,
    there: Option<&str>,
) -> Result<Option<i64>> {
    Ok(sqlx::query_scalar(
        "SELECT e.id FROM persons t JOIN persons root ON root.id=coalesce(t.current_root,t.id) AND root.enabled
           JOIN persons p ON coalesce(p.current_root,p.id)=root.id JOIN events e ON e.raw_actor=p.id
           WHERE t.id=lower(?1) AND json_extract(e.envelope,'$.kind')='message'
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
           ORDER BY e.entry_id IS ?2 DESC,e.id DESC LIMIT 1",
    )
    .bind(person)
    .bind(there)
    .fetch_optional(db)
    .await?)
}

/// The refusal of a send that names only a person, with the bindings to choose from.
async fn bindings(db: &mut SqliteConnection, person: &str) -> crate::Error {
    let found: Result<Vec<(String, String, String)>> = async {
        if known(db, person, None).await?.is_none() {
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

/// The group a send names, by the route it has now. The group itself is meant unless the call names one of its
/// topics' conversations.
async fn group(db: &mut SqliteConnection, target: &Canonical) -> Result<Place> {
    let rows = sqlx::query(
        "SELECT d.id,d.space,d.topic,coalesce(w.generation,1) AS generation
         FROM contact_spaces s JOIN entries d ON s.space_key=d.space OR s.id=lower(d.space)
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE s.id=lower(?1) AND d.scope='group' AND d.closed_at IS NULL AND (?2 IS NULL OR d.id=lower(?2))
         ORDER BY d.topic IS NOT NULL,d.id",
    )
    .bind(&target.target_id)
    .bind(&target.conversation_id)
    .fetch_all(&mut *db)
    .await?;
    let mut found = None;
    for row in rows {
        if target.matches(db, row.get("id")).await? {
            found = Some(row);
            break;
        }
    }
    let row = found.ok_or(Refused("space_not_allowed"))?;
    let space: String = row.get("space");
    let (platform, namespace, native): (String, String, String) =
        serde_json::from_str(&space).map_err(|_| Refused("space_not_allowed"))?;
    let reached: Option<(String, Option<i64>)> = if platform == "qq" {
        crate::host::participation::qq_route(db, &namespace, &native)
            .await?
            .filter(|(_, _, enabled)| *enabled)
            .map(|(stage, revision, _)| (stage, Some(revision)))
    } else {
        sqlx::query_scalar(
            "SELECT i.bot_stage FROM host_installations i JOIN assignments s ON s.id=i.bot_stage AND s.kind='self' AND s.status='active'
             WHERE i.platform=? AND i.namespace=? AND i.enabled",
        )
        .bind(&platform)
        .bind(&namespace)
        .fetch_optional(&mut *db)
        .await?
        .map(|stage| (stage, None))
    };
    let (stage, revision) = reached.ok_or(Refused("space_not_allowed"))?;
    let bot: String = sqlx::query_scalar(
        "SELECT a.native FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.id=?",
    )
    .bind(&stage)
    .fetch_one(&mut *db)
    .await?;
    let opens = target.conversation_id.is_none() && row.get::<Option<String>, _>("topic").is_some();
    Ok(Place {
        route: Route {
            entry: if opens { String::new() } else { row.get("id") },
            platform,
            stage,
            binding: None,
            native,
            bot,
            generation: if opens { 1 } else { row.get("generation") },
            revision,
            known: None,
        },
        opens: opens.then_some(entry::Action::Group { space, topic: None }),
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
