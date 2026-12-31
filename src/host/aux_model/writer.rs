use super::{Change, Route, scope};
use crate::host::participation::retained_review_reply;
use crate::{
    Result,
    identity::new_id,
    model::{
        ask::{Ask, Media},
        attempt, chat,
    },
    privacy::source,
    runtime::execution,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};

pub(in crate::host) async fn configure(
    db: &mut SqliteConnection,
    install: &super::super::grants::Install,
) -> Result<()> {
    for (name, route) in &install.aux_routes {
        sqlx::query("INSERT INTO host_aux_routes VALUES(?,?,?,?) ON CONFLICT DO NOTHING")
            .bind(&install.id)
            .bind(install.revision()?)
            .bind(name)
            .bind(serde_json::to_string(route)?)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

fn text<'a>(params: &'a Value, name: &str) -> Result<&'a str> {
    params[name]
        .as_str()
        .ok_or_else(|| format!("missing {name}").into())
}

async fn chat_body(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    params: &Value,
    profile: &crate::runtime::main::Config,
) -> Result<(Value, Option<chat::Task>)> {
    let mut task: Option<chat::Task> = params
        .get("task")
        .map(|v| serde_json::from_value(v.clone()))
        .transpose()?;
    if let Some(task) = &mut task {
        task.mode = crate::model::profile_store::runtime::structured_mode(profile, &task.mode)?;
        jsonschema::validator_for(&task.schema)?;
        if task.validation_retries != 0 {
            return Err("auxiliary route requires explicit new calls after invalid results".into());
        }
    }
    let mut messages = vec![];
    for content in params["context"].as_array().into_iter().flatten() {
        messages.push(json!({"role":"system","content":content}));
    }
    let mut words = text(params, "text")?.to_owned();
    if let Some(root) = params["origin"]["maintenance"].as_str()
        && let Some(input) = crate::memory::upkeep::input(db, root).await?
    {
        // An upkeep item's material goes to the model from here: the plugin only names the item.
        words = [input, words].join("\n\n").trim_end().to_owned();
    }
    messages.push(json!({"role":"user","content":words}));
    if let Some(turn) = params["origin"]["session"].as_str() {
        messages = super::super::plugin_sessions::model_input(db, plugin, generation, turn, params)
            .await?;
    }
    let mut layout = json!({"stream":false,"messages":messages});
    chat::configure(&mut layout, task.as_ref(), vec![]);
    if task.is_none() {
        layout["tool_choice"] = json!("none");
    }
    Ok((layout, task))
}

const REFLECTION_OFF: &str = "self_reflection_disabled";

async fn request(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    params: &Value,
) -> Result<Value> {
    super::super::domain::active(db, plugin, generation, "llm.complete").await?;
    let route_name = text(params, "route")?;
    let purpose = text(params, "purpose")?;
    let (revision, mut route) = scope::route(db, plugin, route_name, purpose).await?;
    let original = params["origin"].to_string();
    let hash = crate::memory::scope::hash(params);
    if let Some(row) = sqlx::query(
        "SELECT id,revision,request_hash FROM host_aux_requests WHERE plugin=? AND origin=? AND original_key=?",
    ).bind(plugin).bind(&original).bind(text(params,"call_id")?).fetch_optional(&mut *db).await? {
        if row.get::<&str,_>("request_hash") != hash || row.get::<&str,_>("revision") != revision {
            return Err("original auxiliary request conflicts".into());
        }
        return Ok(json!({"request":row.get::<&str,_>("id")}));
    }
    if let Some(root) = params["origin"]["maintenance"].as_str()
        && !crate::memory::upkeep::admits(db, root, text(params, "call_id")?, purpose).await?
    {
        return Err("another request than the item's own".into());
    }
    let reflection = purpose == "reflect" && params["origin"]["maintenance"].is_string();
    let settings = &crate::settings::get().reflection;
    if reflection && !settings.enabled {
        return Err(REFLECTION_OFF.into());
    }
    let origin = scope::resolve(
        db,
        plugin,
        generation,
        &params["origin"],
        route_name,
        &route,
        true,
    )
    .await?;
    if let Some(task) = route.profile.profile_task.clone() {
        route.profile =
            crate::model::profile_store::runtime::select(db, &route.profile, &task).await?;
        route.validate()?;
        if params.get("task").is_some()
            && !crate::model::profile_store::runtime::answers(&route.profile, &task)
        {
            return Err("model_profile_capability_unavailable".into());
        }
    }
    let upkeep = match params["origin"]["maintenance"].as_str() {
        Some(root) => crate::memory::upkeep::input(db, root).await?.is_some(),
        None => false,
    };
    if upkeep && !reflection {
        let most = crate::settings::get().dream.output;
        route.profile.max_output = route.profile.max_output.min(most);
        route.validate()?;
    }
    if reflection && let Some(tokens) = settings.max_output {
        // A route takes no more output than its whole input budget.
        route.profile.max_output = tokens.min(route.profile.max_input_units);
        route.validate()?;
    }
    let profile = &route.profile;
    let (jev, layout, task) = match (route.jev.is_some(), params.get("jev")) {
        (true, Some(input)) => (
            Some(
                json!({"model":profile.model,"state":input["state"],"questions":input["questions"]}),
            ),
            Value::Null,
            None,
        ),
        (false, None) => {
            let (layout, task) = chat_body(db, plugin, generation, params, profile).await?;
            (None, layout, task)
        }
        _ => return Err("auxiliary input does not match the installed wire".into()),
    };
    let contract = route.contract();
    let has_media = params["selected_media"] == true || params.get("media").is_some();
    let transcript = if purpose == "transcript" && has_media {
        let handle = text(&params["origin"], "handle")?;
        Some(transcript_source(db, plugin, handle).await?)
    } else {
        None
    };
    let mut media = vec![];
    if has_media {
        media.push(
            selected_media(
                db,
                plugin,
                text(&params["origin"], "handle")?,
                &route,
                purpose,
                params.get("media"),
            )
            .await?,
        );
    }
    // Every hop builds its body from this logical request and admits it by the same rule; a head
    // that does not is the call's local error, before anything is reserved.
    let (body, ask) = match jev {
        Some(body) => (body, None),
        None => {
            let ask = Ask {
                layout,
                task: task.clone(),
                // A structured request never carries native tools (responses::request).
                native: profile.native_web_search && task.is_none(),
                media,
            };
            let (body, _) =
                crate::model::chain::first(profile, &ask, crate::model::chain::finished)?
                    .map_err(crate::model::chain::Refusal::diagnostic)?;
            (body, Some(ask))
        }
    };
    let ask = ask
        .map(|ask| crate::model::chain::keep(profile, &ask))
        .transpose()?
        .flatten();
    let raw = body.to_string();
    let task = task
        .map(|value| serde_json::to_string(&value))
        .transpose()?;
    if let Some((event, segment)) = transcript
        && let Some(row) = sqlx::query(
            "SELECT q.id,q.route,q.revision,q.task,r.request_json,a.profile_contract,o.parent_execution,
                    NOT EXISTS(SELECT 1 FROM json_each(?4) declared WHERE NOT EXISTS(
                        SELECT 1 FROM source_holds h WHERE h.owner=q.plugin
                        AND h.item=q.id AND h.source=declared.value)) AS sources_covered
             FROM host_aux_transcripts t JOIN host_aux_requests q ON q.id=t.request
             JOIN host_aux_origins o ON o.plugin=q.plugin AND o.original=q.origin
             JOIN model_requests r ON r.id=q.logical JOIN activations a ON a.id=r.activation
             WHERE t.plugin=?1 AND t.source=?2 AND t.segment=?3",
        )
        .bind(plugin)
        .bind(event)
        .bind(segment)
        .bind(params.get("sources").map_or_else(|| "[]".into(), Value::to_string))
        .fetch_optional(&mut *db)
        .await?
    {
        if row.get::<&str, _>("route") != route_name
            || row.get::<&str, _>("revision") != revision
            || row.get::<Option<String>, _>("task") != task
            || row.get::<&str, _>("request_json") != raw
            || row.get::<&str, _>("profile_contract") != contract
            || row.get::<Option<String>, _>("parent_execution") != origin.parent
            || !row.get::<bool, _>("sources_covered")
        {
            return Err("original transcript request conflicts".into());
        }
        return Ok(json!({"request":row.get::<&str,_>("id"),"observe_only":true}));
    }
    let exec = scope::execution(db, plugin, &origin, &route).await?;
    if let Some(turn) = params["origin"]["session"].as_str() {
        super::super::plugin_sessions::bind_execution(db, plugin, turn, &exec).await?;
    }
    for reference in params["sources"].as_array().into_iter().flatten() {
        let event = reference.as_i64().ok_or("invalid declared source")?;
        let allowed: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM events e JOIN persons p ON p.id=e.raw_actor
             JOIN persons root ON root.id=coalesce(p.current_root,p.id)
             WHERE e.id=?1 AND p.enabled AND root.enabled
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
             AND NOT EXISTS(SELECT 1 FROM participation_erased_mentions f JOIN participation_held_sources h
                 ON h.source=f.event AND h.owner=?3 WHERE f.event=e.id)
             AND (NOT ?6 OR (e.entry_id=?2 AND e.observed_generation=coalesce(
                 (SELECT generation FROM main_windows WHERE conversation=e.entry_id),1)
                 AND NOT EXISTS(SELECT 1 FROM personal_deliveries d WHERE d.event=e.id)))
             AND (e.id=?5 OR (e.entry_id=?2 AND EXISTS(SELECT 1 FROM source_holds WHERE owner=?3 AND source=e.id))
                 OR e.id IN(SELECT source FROM executions WHERE id=?4 UNION SELECT event FROM main_dependencies WHERE execution=?4)))",
        ).bind(event).bind(&origin.entry).bind(plugin).bind(&origin.parent)
            .bind(origin.event).bind(route.jev.is_some()).fetch_one(&mut *db).await?;
        if !allowed
            && (route.jev.is_none()
                || !retained_review_reply(db, plugin, origin.event, event).await?)
        {
            return Err("declared auxiliary source outside original retained scope".into());
        }
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(&exec)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    let id = new_id(db).await?;
    let logical = format!("plugin-aux:{id}");
    execution::activate(db, &exec, &logical, &contract).await?;
    sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?)")
        .bind(format!("aux-model-profile:{logical}"))
        .bind(serde_json::to_string(profile)?)
        .execute(&mut *db)
        .await?;
    attempt::apply(
        db,
        &attempt::Action::Reserve(attempt::Reservation {
            activation: logical.clone(),
            logical: logical.clone(),
            input: i64::try_from(raw.len())?,
            output: profile.max_output,
            safe_rate_limit_once: false,
            native_tools: false,
            request: raw,
            kind: None,
            chain: None,
            task: profile.profile_task.clone(),
            continuation: None,
            ask,
        }),
    )
    .await?;
    sqlx::query("INSERT INTO host_aux_requests(id,plugin,revision,origin,original_key,route,purpose,logical,request_hash,task) VALUES(?,?,?,?,?,?,?,?,?,?)")
        .bind(&id)
        .bind(plugin)
        .bind(revision)
        .bind(original)
        .bind(text(params, "call_id")?)
        .bind(route_name)
        .bind(purpose)
        .bind(&logical)
        .bind(hash)
        .bind(task)
        .execute(&mut *db)
        .await?;
    if let Some((event, segment)) = transcript {
        sqlx::query("INSERT INTO host_aux_transcripts VALUES(?,?,?,?)")
            .bind(plugin)
            .bind(event)
            .bind(segment)
            .bind(&id)
            .execute(&mut *db)
            .await?;
    }
    let sources: Vec<(i64, bool)> = sqlx::query_as(
        "SELECT dep.event,d.event IS NOT NULL FROM main_dependencies dep
         LEFT JOIN personal_deliveries d ON d.event=dep.event WHERE dep.execution=?",
    )
    .bind(&exec)
    .fetch_all(&mut *db)
    .await?;
    for (event, self_delivery) in sources {
        if upkeep {
            source::notify(db, plugin, &id, event).await?;
        } else if self_delivery && retained_review_reply(db, plugin, origin.event, event).await? {
            source::retain_self_delivery(db, plugin, &id, event).await?;
        } else {
            source::acquire(db, plugin, &id, event).await?;
        }
    }
    Ok(json!({"request":id}))
}

async fn transcript_source(
    db: &mut SqliteConnection,
    plugin: &str,
    handle: &str,
) -> Result<(i64, i64)> {
    let (exec, actor, event, segment): (String, String, i64, i64) = sqlx::query_as(
        "SELECT h.execution,x.original_actor,s.source,s.segment FROM host_calls h
         JOIN executions x ON x.id=h.execution JOIN host_media_selected s ON s.handle=h.handle
         JOIN media_sources m ON m.event=s.source AND m.segment=s.segment AND m.digest=s.digest
         WHERE h.handle=? AND h.plugin=? AND h.method='media.process' AND s.purpose='transcript'
         AND m.kind IN('audio','record') AND m.state='cached' AND m.expires>unixepoch('subsec')*1000",
    )
    .bind(handle)
    .bind(plugin)
    .fetch_one(&mut *db)
    .await?;
    crate::history::authorize_audio_source(db, &exec, &actor, event).await?;
    Ok((event, segment))
}

/// The selected attachment, checked against the route's own media and protocol; each hop
/// encodes it in its own protocol (`ask::attach`).
async fn selected_media(
    db: &mut SqliteConnection,
    plugin: &str,
    handle: &str,
    route: &Route,
    purpose: &str,
    reference: Option<&Value>,
) -> Result<Media> {
    let row = if let Some(reference) = reference {
        sqlx::query(
            "SELECT v.mime,s.purpose,b.bytes FROM host_media_uploads u
             JOIN host_calls c ON c.handle=u.handle JOIN host_media_selected s ON s.handle=c.handle
             JOIN media_versions v ON v.id=u.version JOIN media_objects b ON b.digest=v.digest
             WHERE u.handle=? AND c.plugin=? AND v.id=? AND v.digest=?",
        )
        .bind(handle)
        .bind(plugin)
        .bind(text(reference, "artifact_id")?)
        .bind(text(reference, "version")?)
        .fetch_one(db)
        .await?
    } else {
        sqlx::query(
            "SELECT s.mime,s.purpose,b.bytes FROM host_media_selected s
             JOIN host_calls c ON c.handle=s.handle JOIN media_objects b ON b.digest=s.digest
             WHERE s.handle=? AND c.plugin=?",
        )
        .bind(handle)
        .bind(plugin)
        .fetch_one(db)
        .await?
    };
    let bytes: Vec<u8> = row.get("bytes");
    let declared: &str = row.get("mime");
    let detected = crate::media::mime_bytes(&bytes);
    let mime = if declared == "application/octet-stream" && detected == "audio/wav" {
        detected
    } else {
        declared
    };
    if row.get::<&str, _>("purpose") != purpose {
        return Err("media purpose differs from original selection".into());
    }
    let encoded = STANDARD.encode(&bytes);
    if mime.starts_with("image/") && route.media.contains("image") {
        return Ok(Media {
            mime: mime.into(),
            data: encoded,
        });
    }
    if !mime.starts_with("audio/") || !route.media.contains("audio") {
        return Err("selected media outside route capability".into());
    }
    if !crate::model::ask::carries_audio(route.profile.protocol, mime) {
        return Err("audio MIME unavailable on Chat route".into());
    }
    Ok(Media {
        mime: mime.into(),
        data: encoded,
    })
}

/// Why a walk stopped between its hops, recorded so a replay knows whether it may go on: one
/// stopped for the foreground resumes, one ended by budget is terminal. Before its first hop a
/// call keeps its error, as nothing has ended.
fn stopped(
    between: bool,
    error: &(dyn std::error::Error + Send + Sync + 'static),
) -> Option<&'static str> {
    if !between {
        None
    } else if error.is::<super::super::maintenance::ReflectionDeferred>() {
        Some("deferred")
    } else if error.is::<attempt::BudgetExhausted>() {
        Some("budget")
    } else {
        None
    }
}

async fn stop(
    db: &mut SqliteConnection,
    id: &str,
    between: bool,
    error: Box<dyn std::error::Error + Send + Sync>,
) -> Result<Value> {
    let Some(why) = stopped(between, &*error) else {
        return Err(error);
    };
    sqlx::query("UPDATE host_aux_requests SET stopped=? WHERE id=?")
        .bind(why)
        .bind(id)
        .execute(db)
        .await?;
    Ok(json!({"dispatch_now":false,"stopped":why}))
}

/// The next hop of a call stopped for the foreground whose every attempt was a refusal proven
/// unaccepted, built from its logical request on its frozen chain; None when the call may not
/// move on.
pub(super) async fn deferred(
    db: &mut SqliteConnection,
    logical: &str,
) -> Result<Option<attempt::Hop>> {
    let row = sqlx::query(
        "SELECT r.ask_json,m.value AS profile,(SELECT max(hop) FROM model_attempts WHERE logical=r.id) AS last,
         NOT EXISTS(SELECT 1 FROM model_attempts WHERE logical=r.id AND (state!='rejected' OR NOT not_accepted OR ever_unknown)) AS refused
         FROM model_requests r JOIN core_meta m ON m.key='aux-model-profile:'||r.id
         JOIN host_aux_requests q ON q.logical=r.id AND q.stopped='deferred' WHERE r.id=?",
    )
    .bind(logical)
    .fetch_optional(&mut *db)
    .await?;
    let Some(row) = row else { return Ok(None) };
    let (Some(ask), true) = (
        row.try_get::<Option<String>, _>("ask_json")?,
        row.try_get::<bool, _>("refused")?,
    ) else {
        return Ok(None);
    };
    let head: crate::runtime::main::Config = serde_json::from_str(row.try_get("profile")?)?;
    let last = usize::try_from(row.try_get::<i64, _>("last")?)?;
    let onward = crate::model::chain::next(
        &head,
        last,
        &serde_json::from_str::<Ask>(&ask)?,
        crate::model::chain::finished,
    )?;
    if let Some(record) = onward.record(logical)? {
        attempt::apply(db, &record).await?;
    }
    Ok(onward.hop.map(|(hop, _)| hop))
}

async fn load(
    db: &mut SqliteConnection,
    plugin: &str,
    id: &str,
) -> Result<sqlx::sqlite::SqliteRow> {
    Ok(sqlx::query(
        "SELECT q.*,o.execution,r.root FROM host_aux_requests q
         JOIN host_aux_origins o ON o.plugin=q.plugin AND o.original=q.origin
         JOIN model_requests r ON r.id=q.logical WHERE q.id=? AND q.plugin=?",
    )
    .bind(id)
    .bind(plugin)
    .fetch_one(db)
    .await?)
}

async fn authorized_route(
    db: &mut SqliteConnection,
    row: &sqlx::sqlite::SqliteRow,
    plugin: &str,
    generation: &str,
    dispatch: bool,
) -> Result<Route> {
    let (revision, mut route) =
        scope::route(db, plugin, row.get("route"), row.get("purpose")).await?;
    if revision != row.get::<&str, _>("revision") {
        return Err("original auxiliary route changed".into());
    }
    let origin: Value = serde_json::from_str(row.get("origin"))?;
    let resolved = scope::resolve(
        db,
        plugin,
        generation,
        &origin,
        row.get("route"),
        &route,
        false,
    )
    .await?;
    if route.jev.is_some() {
        let replies: Vec<i64> = sqlx::query_scalar(
            "SELECT h.source FROM source_holds h JOIN personal_deliveries d ON d.event=h.source
             WHERE h.owner=? AND h.item=?",
        )
        .bind(plugin)
        .bind(row.get::<&str, _>("id"))
        .fetch_all(&mut *db)
        .await?;
        for event in replies {
            if !retained_review_reply(db, plugin, resolved.event, event).await? {
                return Err("original SELF reply unavailable for review".into());
            }
        }
    }
    if dispatch && let Some(handle) = origin["handle"].as_str() {
        let closed: bool = sqlx::query_scalar(
            "SELECT state IN('confirmed','failed') FROM host_calls WHERE handle=?",
        )
        .bind(handle)
        .fetch_one(&mut *db)
        .await?;
        if closed {
            return Err("original parent has already settled".into());
        }
    }
    if dispatch {
        execution::eligible(db, row.get("execution")).await?;
    }
    if let Some(value) = sqlx::query_scalar::<_, String>("SELECT value FROM core_meta WHERE key=?")
        .bind(format!(
            "aux-model-profile:{}",
            row.get::<&str, _>("logical")
        ))
        .fetch_optional(&mut *db)
        .await?
    {
        route.profile = serde_json::from_str(&value)?;
        let contract: String = sqlx::query_scalar("SELECT a.profile_contract FROM activations a JOIN model_requests r ON r.activation=a.id WHERE r.id=?")
            .bind(row.get::<&str,_>("logical")).fetch_one(db).await?;
        if route.contract() != contract {
            return Err("original_profile_unavailable".into());
        }
    }
    Ok(route)
}

async fn dispatch(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    id: &str,
    reflection_budget: Option<&crate::host::maintenance::ReflectionBudget>,
    foreground: Option<&(crate::runtime::main::activity::Active, u32)>,
    next: Option<&attempt::Hop>,
) -> Result<Value> {
    super::super::domain::active(db, plugin, generation, "llm.complete").await?;
    let row = load(db, plugin, id).await?;
    let logical: &str = row.get("logical");
    let mut next = next.cloned();
    // A dispatch after the call's first is between its hops, where what stops the walk is
    // recorded (`stopped`).
    let between = next.is_some()
        || sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM model_attempts WHERE logical=?)",
        )
        .bind(logical)
        .fetch_one(&mut *db)
        .await?;
    if next.is_none() && between {
        // The same call after a deferral between hops resumes at the fallback it never sent;
        // authority and the foreground are checked again below, and the dispatch itself
        // checks that every earlier attempt was proven unaccepted. Any other stop is terminal:
        // the call answers with its receipt.
        let Some(hop) = deferred(db, logical).await? else {
            return Ok(json!({"dispatch_now":false}));
        };
        next = Some(hop);
    }
    let route = authorized_route(db, &row, plugin, generation, true).await?;
    if route.jev.is_some()
        && route
            .profile
            .key_env
            .as_ref()
            .is_none_or(|name| !std::env::var(name).is_ok_and(|value| !value.trim().is_empty()))
    {
        return Err("original Jev credential unavailable".into());
    }
    let origin: Value = serde_json::from_str(row.get("origin"))?;
    let mut foreground_generation = None;
    let reflection =
        row.get::<&str, _>("purpose") == "reflect" && origin["maintenance"].is_string();
    if reflection {
        // Off sends nothing, not even what was prepared while it was on.
        if !crate::settings::get().reflection.enabled {
            return Err(REFLECTION_OFF.into());
        }
        foreground_generation = foreground.map(|(active, _)| active.foreground_generation());
        if let Err(error) =
            super::super::maintenance::check_reflection_foreground(db, foreground).await
        {
            return stop(db, id, between, error).await;
        }
    }
    sqlx::query("UPDATE host_aux_requests SET dispatched_generation=? WHERE id=?")
        .bind(generation)
        .bind(id)
        .execute(&mut *db)
        .await?;
    // The first attempt names the route's own frozen profile.
    let hop = match next {
        Some(hop) => hop,
        None => crate::model::chain::route(&route.profile, 0)?,
    };
    let attempt = format!("{logical}:http-{}", hop.key());
    // A budget denial rolls back the dispatch and its debit, and between hops ends the walk.
    sqlx::query("SAVEPOINT aux_hop").execute(&mut *db).await?;
    let granted = async {
        let permit = attempt::apply(
            db,
            &attempt::Action::Dispatch {
                logical: logical.into(),
                attempt: attempt.clone(),
                next: Some(hop),
            },
        )
        .await?;
        if permit["dispatch_now"] == true
            && let Some(root) = origin["maintenance"].as_str()
        {
            crate::memory::upkeep::leaving(db, root).await?;
        }
        // Count the attempt using its recorded timestamp, including when this transaction
        // crosses midnight.
        if permit["dispatch_now"] == true
            && let Some(budget) = reflection_budget
        {
            budget
                .admit(db, &attempt, row.get("purpose"), &origin)
                .await?;
        }
        Ok::<_, Box<dyn std::error::Error + Send + Sync>>(permit)
    }
    .await;
    let mut permit = match granted {
        Ok(permit) => {
            sqlx::query("RELEASE aux_hop").execute(&mut *db).await?;
            permit
        }
        Err(error) => {
            sqlx::query("ROLLBACK TO aux_hop").execute(&mut *db).await?;
            sqlx::query("RELEASE aux_hop").execute(&mut *db).await?;
            return stop(db, id, between, error).await;
        }
    };
    if permit["dispatch_now"] != true {
        return Ok(permit);
    }
    // A resumed walk is under way again.
    sqlx::query("UPDATE host_aux_requests SET stopped=NULL WHERE id=?")
        .bind(id)
        .execute(&mut *db)
        .await?;
    permit["route"] = serde_json::to_value(&route)?;
    permit["reflection"] = json!(reflection);
    permit["upkeep"] = json!(match origin["maintenance"].as_str() {
        Some(root) => crate::memory::upkeep::input(db, root).await?.is_some(),
        None => false,
    });
    permit["transcript"] = json!(row.get::<&str, _>("purpose") == "transcript");
    if let Some(generation) = foreground_generation {
        permit["foreground_generation"] = json!(generation);
    }
    permit["task"] = row
        .get::<Option<&str>, _>("task")
        .map(serde_json::from_str::<Value>)
        .transpose()?
        .unwrap_or(Value::Null);
    Ok(permit)
}

async fn result(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    params: &Value,
    page: bool,
) -> Result<Value> {
    super::super::domain::active(
        db,
        plugin,
        generation,
        if page { "llm.result" } else { "llm.complete" },
    )
    .await?;
    let id = text(params, "request")?;
    let row = load(db, plugin, id).await?;
    if page && serde_json::from_str::<Value>(row.get("origin"))?["session"].is_string() {
        return Err("isolated transcript content requires its original session scope".into());
    }
    let erased = source::execution_erased(db, row.get("execution"), None).await?;
    let route = if erased {
        None
    } else {
        Some(authorized_route(db, &row, plugin, generation, false).await?)
    };
    let attempt=sqlx::query("SELECT t.state,t.response,t.usage_json,t.hop,coalesce(t.hop_request,r.request_json) AS paid
        FROM model_attempts t JOIN model_requests r ON r.id=t.logical WHERE t.logical=? ORDER BY t.ordinal DESC LIMIT 1")
        .bind(row.get::<&str,_>("logical")).fetch_optional(&mut *db).await?;
    let state = attempt
        .as_ref()
        .map_or("reserved", |r| r.get::<&str, _>("state"));
    let usage = attempt
        .as_ref()
        .and_then(|r| r.get::<Option<&str>, _>("usage_json"))
        .map(serde_json::from_str::<Value>)
        .transpose()?
        .unwrap_or(Value::Null);
    let receipt = json!({"request":id,"logical":row.get::<&str,_>("logical"),"root":row.get::<&str,_>("root"),"state":state,"usage":usage,"erased":erased});
    if !page {
        return Ok(receipt);
    }
    let bytes = if let (Some(route), Some(attempt)) = (
        route,
        attempt.filter(|r| matches!(r.get::<&str, _>("state"), "response" | "paired")),
    ) {
        let task: Option<chat::Task> = row
            .get::<Option<&str>, _>("task")
            .map(serde_json::from_str)
            .transpose()?;
        serde_json::to_vec(&decode_result(
            &route,
            attempt.get("response"),
            task.as_ref(),
            attempt.get("paid"),
            attempt.get("hop"),
        )?)?
    } else {
        vec![]
    };
    let offset = usize::try_from(params["offset"].as_u64().unwrap_or(0))?;
    let limit = usize::try_from(params["limit"].as_u64().unwrap_or(12288))?;
    if offset > bytes.len() {
        return Err("original result offset outside content".into());
    }
    let end = offset.saturating_add(limit).min(bytes.len());
    Ok(
        json!({"receipt":receipt,"sha256":if bytes.is_empty(){None}else{Some(format!("{:x}",Sha256::digest(&bytes)))},"size":bytes.len(),"offset":offset,
        "next_offset":if end<bytes.len(){Some(end)}else{None},"bytes":STANDARD.encode(&bytes[offset..end])}),
    )
}

pub(in crate::host) async fn apply(db: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Request {
            plugin,
            generation,
            params,
        } => request(db, plugin, generation, params).await,
        Change::Dispatch {
            plugin,
            generation,
            request,
            reflection_budget,
            foreground,
            next,
        } => {
            dispatch(
                db,
                plugin,
                generation,
                request,
                reflection_budget.as_ref(),
                foreground.as_ref(),
                next.as_deref(),
            )
            .await
        }
        Change::Ended { request } => {
            sqlx::query(
                "UPDATE host_aux_requests SET ended=1 WHERE id=? AND stopped IS NOT 'deferred'",
            )
            .bind(request)
            .execute(db)
            .await?;
            Ok(Value::Null)
        }
        Change::Result {
            plugin,
            generation,
            params,
            page,
        } => result(db, plugin, generation, params, *page).await,
    }
}

/// A maintenance preview can consume only the original successfully decoded structured result.
pub(in crate::host) async fn structured_receipt(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    id: &str,
) -> Result<Value> {
    decoded_receipt(db, plugin, generation, id, true).await
}
pub(in crate::host) async fn visible_receipt(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    id: &str,
) -> Result<Value> {
    decoded_receipt(db, plugin, generation, id, false).await
}
async fn decoded_receipt(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    id: &str,
    structured: bool,
) -> Result<Value> {
    super::super::domain::active(db, plugin, generation, "llm.result").await?;
    let row = load(db, plugin, id).await?;
    if source::execution_erased(db, row.get("execution"), None).await? {
        return Err("original paid sources erased".into());
    }
    let route = authorized_route(db, &row, plugin, generation, false).await?;
    let task: Option<chat::Task> = row
        .get::<Option<&str>, _>("task")
        .map(serde_json::from_str)
        .transpose()?;
    if structured && task.is_none() {
        return Err("structured paid result required".into());
    }
    let (response,request,hop):(String,String,i64)=sqlx::query_as("SELECT t.response,coalesce(t.hop_request,r.request_json),t.hop
        FROM model_attempts t JOIN model_requests r ON r.id=t.logical WHERE t.logical=? AND t.state IN('response','paired') ORDER BY t.ordinal DESC LIMIT 1")
        .bind(row.get::<&str,_>("logical")).fetch_one(&mut *db).await?;
    let decoded = decode_result(&route, &response, task.as_ref(), &request, hop)?;
    let result = if serde_json::from_str::<Value>(row.get("origin"))?["session"].is_string() {
        json!(super::super::plugin_sessions::visible_text(&decoded))
    } else {
        decoded
    };
    Ok(
        json!({"result":result,"execution":row.get::<String,_>("execution"),"logical":row.get::<String,_>("logical"),"route":row.get::<String,_>("route"),"purpose":row.get::<String,_>("purpose")}),
    )
}

/// A paid answer, read as the hop that was sent it against the bytes it was sent.
fn decode_result(
    route: &Route,
    response: &str,
    task: Option<&chat::Task>,
    paid: &str,
    hop: i64,
) -> Result<Value> {
    if let Some(jev) = &route.jev {
        return jev.result(response);
    }
    let answering = crate::model::chain::hop(&route.profile, usize::try_from(hop)?)?;
    Ok(answering
        .protocol
        .decode(response, task, &answering, &serde_json::from_str(paid)?)?
        .result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;

    fn profile(id: &str, port: u16, fallbacks: Vec<Value>) -> Value {
        json!({"endpoint":format!("http://127.0.0.1:{port}/v1/chat/completions"),"model":format!("{id}-model"),
            "name":"Yuki","merge_ms":0,"root_slots":4,"max_input_units":10000,"max_output":100,
            "profile_binding":{"id":id,"credential_hash":id,"fallbacks":fallbacks,
                "profile":{"id":id,"provider":"fixture","timeout_seconds":10.0}}})
    }

    #[test]
    fn a_walk_stops_for_the_foreground_or_the_budget_only_between_hops() {
        use crate::host::maintenance::ReflectionDeferred;
        type Error = Box<dyn std::error::Error + Send + Sync>;
        let deferred = || -> Error { ReflectionDeferred.into() };
        let budget =
            || -> Error { attempt::BudgetExhausted("reflection_daily_limit_reached").into() };
        let other = || -> Error { "original parent has already settled".into() };
        assert_eq!(stopped(true, &*deferred()), Some("deferred"));
        assert_eq!(stopped(true, &*budget()), Some("budget"));
        assert_eq!(stopped(true, &*other()), None);
        // Before its first hop a call keeps its error: nothing was sent, so nothing ends.
        assert_eq!(stopped(false, &*deferred()), None);
        assert_eq!(stopped(false, &*budget()), None);
    }

    #[tokio::test]
    async fn a_deferred_call_resumes_at_its_unsent_fallback_only_after_proven_refusals() {
        let mut db = SqliteConnection::connect("sqlite::memory:").await.unwrap();
        sqlx::raw_sql(
            "CREATE TABLE model_requests(id TEXT PRIMARY KEY,ask_json TEXT);
             CREATE TABLE model_attempts(logical TEXT,hop INTEGER,state TEXT,not_accepted INTEGER,ever_unknown INTEGER);
             CREATE TABLE core_meta(key TEXT PRIMARY KEY,value TEXT);
             CREATE TABLE host_aux_requests(id TEXT PRIMARY KEY,logical TEXT,stopped TEXT);
             INSERT INTO host_aux_requests VALUES('request','call','deferred');",
        )
        .execute(&mut db)
        .await
        .unwrap();
        let head = profile("head", 8, vec![profile("backup", 9, vec![])]);
        let ask = Ask {
            layout: json!({"stream":false,"messages":[{"role":"user","content":"reflect"}]}),
            task: None,
            native: false,
            media: vec![],
        };
        sqlx::query("INSERT INTO model_requests VALUES('call',?)")
            .bind(serde_json::to_string(&ask).unwrap())
            .execute(&mut db)
            .await
            .unwrap();
        sqlx::query("INSERT INTO core_meta VALUES('aux-model-profile:call',?)")
            .bind(head.to_string())
            .execute(&mut db)
            .await
            .unwrap();
        sqlx::query("INSERT INTO model_attempts VALUES('call',0,'rejected',1,0)")
            .execute(&mut db)
            .await
            .unwrap();
        let hop = deferred(&mut db, "call").await.unwrap().unwrap();
        assert_eq!((hop.index, hop.profile_id.as_deref()), (1, Some("backup")));
        // It is the fallback's own body, built from the logical request.
        let sent: Value = serde_json::from_str(hop.request.as_deref().unwrap()).unwrap();
        assert_eq!(sent["model"], "backup-model");
        // A refusal the provider may have accepted, or a cut that was once unknown, never moves on.
        for (accepted, unknown) in [(1, 0), (0, 1)] {
            sqlx::query("UPDATE model_attempts SET not_accepted=?,ever_unknown=?")
                .bind(1 - accepted)
                .bind(unknown)
                .execute(&mut db)
                .await
                .unwrap();
            assert!(deferred(&mut db, "call").await.unwrap().is_none());
        }
        sqlx::query("UPDATE model_attempts SET not_accepted=1,ever_unknown=0")
            .execute(&mut db)
            .await
            .unwrap();
        // The fallback itself refused: nothing is left to send.
        sqlx::query("INSERT INTO model_attempts VALUES('call',1,'rejected',1,0)")
            .execute(&mut db)
            .await
            .unwrap();
        assert!(deferred(&mut db, "call").await.unwrap().is_none());
        sqlx::query("DELETE FROM model_attempts WHERE hop=1")
            .execute(&mut db)
            .await
            .unwrap();
        // A call ended by budget is terminal, and so is one whose walk stopped for no recorded
        // reason: a replay answers with its receipt, the next day too.
        for stopped in [Some("budget"), None] {
            sqlx::query("UPDATE host_aux_requests SET stopped=?")
                .bind(stopped)
                .execute(&mut db)
                .await
                .unwrap();
            assert!(deferred(&mut db, "call").await.unwrap().is_none());
        }
        sqlx::query("UPDATE host_aux_requests SET stopped='deferred'")
            .execute(&mut db)
            .await
            .unwrap();
        assert!(deferred(&mut db, "call").await.unwrap().is_some());
        // A call that may not walk its chain keeps no logical request.
        sqlx::query("UPDATE model_requests SET ask_json=NULL")
            .execute(&mut db)
            .await
            .unwrap();
        assert!(deferred(&mut db, "call").await.unwrap().is_none());
    }
}
