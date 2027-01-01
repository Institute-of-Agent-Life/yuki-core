//! The memory upkeep a normal install runs by itself, for the official plugin only. The plugin names a run or an item;
//! the Host chooses the material, keeps its text, reads the paid reply and is the only writer (`memory::upkeep`).
use super::Change;
use crate::{
    Result,
    host::aux_model::{self, Route},
    identity::new_id,
    memory::{
        scope,
        upkeep::{self, Claim, Reply},
    },
    runtime::execution,
    store::Store,
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::BTreeSet;

pub(super) const PREFIX: &str = "maintenance.upkeep.";
/// The method whose grant an item's execution stands on.
pub(super) const NEXT: &str = "maintenance.upkeep.next";
pub(super) const METHODS: [&str; 7] = [
    "maintenance.upkeep.open",
    "maintenance.upkeep.candidates",
    "maintenance.upkeep.queue",
    NEXT,
    "maintenance.upkeep.settle",
    "maintenance.upkeep.finish",
    "maintenance.upkeep.rollback",
];
/// Calls and their fallbacks one item may make: one call and one repair.
const SLOTS: i64 = 8;

/// The deployment as a prompt needs it.
#[derive(Default)]
pub struct Here {
    name: String,
    soul: String,
    zone: String,
    vectors: Option<String>,
    budget: Option<super::ReflectionBudget>,
}
async fn here(store: &Store, method: &str) -> Result<Here> {
    let zone = store
        .main
        .as_ref()
        .and_then(|main| main.timezone.clone())
        .unwrap_or_else(|| crate::settings::get().dream.zone.clone());
    let mut here = Here {
        zone,
        vectors: store.vectors.as_ref().map(|engine| engine.identity()),
        budget: store.reflection_budget.clone(),
        ..Here::default()
    };
    if method == NEXT {
        if let Some(main) = crate::model::profile_store::runtime::current(store).await? {
            here.name.clone_from(&main.name);
        }
        if let Some(hub) = &store.host {
            let file = crate::settings::get().directories.soul_file(&hub.data);
            here.soul = tokio::fs::read_to_string(file)
                .await?
                .replace("{{name}}", &here.name);
        }
    }
    Ok(here)
}

pub(super) async fn callback(store: &Store, change: Change) -> Result<Value> {
    let here = here(store, &change.method).await?;
    if change.method != "maintenance.upkeep.candidates" {
        let change = Change {
            upkeep: Some(here),
            ..change
        };
        return crate::host::write(store, crate::host::Change::Maintenance(Box::new(change))).await;
    }
    let def = crate::host::grants::schema(&change.method, "plugin_to_host", &change.params)?;
    let mut db = store.readers().begin().await?;
    authorize(&mut db, &change).await?;
    let partitions = upkeep::partitions(
        &mut db,
        &change.plugin,
        text(&change.params, "run")?,
        change.params["after"].as_str().unwrap_or_default(),
        here.vectors.as_deref(),
    )
    .await?;
    drop(db);
    // Comparing is work for a processor, not for the writer or a runtime thread.
    let page = tokio::task::spawn_blocking(move || upkeep::page(&partitions)).await?;
    checked(def, page)
}
fn checked(def: &Value, result: Value) -> Result<Value> {
    if !jsonschema::validator_for(&def["result"])?.is_valid(&result) {
        return Err("maintenance response violates public schema".into());
    }
    Ok(result)
}
fn text<'a>(params: &'a Value, name: &str) -> Result<&'a str> {
    params[name]
        .as_str()
        .ok_or_else(|| format!("missing {name}").into())
}

/// The installed revision, when this live instance holds the grant and its installation runs the upkeep.
async fn authorize(db: &mut SqliteConnection, c: &Change) -> Result<String> {
    crate::host::domain::active(db, &c.plugin, &c.generation, &c.method).await?;
    let (revision, body): (String, String) = sqlx::query_as(
        "SELECT p.revision,p.body FROM host_maintenance p JOIN host_installations i ON i.plugin=p.plugin AND i.revision=p.revision WHERE p.plugin=?",
    )
    .bind(&c.plugin)
    .fetch_one(db)
    .await?;
    if !serde_json::from_str::<super::Policy>(&body)?.automatic {
        return Err("this installation keeps no memory by itself".into());
    }
    Ok(revision)
}

pub(super) async fn apply(db: &mut SqliteConnection, c: &Change) -> Result<Value> {
    let def = crate::host::grants::schema(&c.method, "plugin_to_host", &c.params)?;
    let revision = authorize(db, c).await?;
    let here = c.upkeep.as_ref().ok_or("deployment required")?;
    let params = &c.params;
    let result = match c.method.as_str() {
        "maintenance.upkeep.open" => {
            // An answer that came after its run was over is taken note of here: no run asks for it any more.
            for item in upkeep::late(db, &c.plugin).await? {
                settle(db, c, &revision, here, &item).await?;
            }
            open(db, c, text(params, "kind")?, &here.zone).await?
        }
        "maintenance.upkeep.queue" => {
            let clusters: Vec<Vec<i64>> = serde_json::from_value(params["clusters"].clone())?;
            let reviewed: Vec<i64> = serde_json::from_value(params["reviewed"].clone())?;
            upkeep::queue(db, &c.plugin, text(params, "run")?, &clusters, &reviewed).await?
        }
        NEXT => next(db, c, &revision, here).await?,
        "maintenance.upkeep.settle" => {
            settle(db, c, &revision, here, text(params, "item")?).await?
        }
        "maintenance.upkeep.finish" => {
            let (result, new) = upkeep::finish(db, &c.plugin, text(params, "run")?).await?;
            if new {
                super::mark_success(db).await?;
            }
            result
        }
        "maintenance.upkeep.rollback" => {
            let operation = params["operation"].as_i64();
            upkeep::rollback(db, Some(&c.plugin), params["run"].as_str(), operation).await?
        }
        _ => return Err("maintenance method not available".into()),
    };
    checked(def, result)
}

fn name(kind: &str) -> &'static str {
    if matches!(kind, "reflect" | "reflection") {
        "reflect"
    } else {
        "dream"
    }
}
fn purpose(route: &str) -> &'static str {
    if route == "reflect" {
        "reflect"
    } else {
        "dream"
    }
}
/// The installed route of a kind, when a model stands behind it.
async fn route(db: &mut SqliteConnection, plugin: &str, name: &str) -> Result<Option<Route>> {
    let Ok((_, mut route)) = aux_model::scope::route(db, plugin, name, purpose(name)).await else {
        return Ok(None);
    };
    if let Some(task) = route.profile.profile_task.clone() {
        let Ok(profile) =
            crate::model::profile_store::runtime::select(db, &route.profile, &task).await
        else {
            return Ok(None);
        };
        route.profile = profile;
    }
    Ok(Some(route))
}
/// Whether a model stands behind a kind of run.
pub(crate) async fn ready(db: &mut SqliteConnection, plugin: &str, kind: &str) -> Result<bool> {
    Ok(route(db, plugin, name(kind)).await?.is_some())
}
/// How many requests one question of this kind may come to: the first and its one repair, each tried on every model of the
/// route in turn while an execution has places for it.
pub(crate) async fn most(db: &mut SqliteConnection, plugin: &str, kind: &str) -> Result<i64> {
    let Some(route) = route(db, plugin, name(kind)).await? else {
        return Ok(0);
    };
    let models = 1 + route
        .profile
        .profile_binding
        .as_ref()
        .map_or(0, |binding| binding.fallbacks.len());
    Ok(2 * i64::try_from(models)?.min(slots(&route)))
}
fn slots(route: &Route) -> i64 {
    route.profile.root_slots.max(SLOTS)
}
async fn open(db: &mut SqliteConnection, c: &Change, kind: &str, zone: &str) -> Result<Value> {
    let ready = ready(db, &c.plugin, kind).await?;
    if c.params["asked"] == true {
        return upkeep::asked(db, &c.plugin, kind, ready).await;
    }
    upkeep::open(db, &c.plugin, kind, zone, ready).await
}

async fn next(db: &mut SqliteConnection, c: &Change, revision: &str, here: &Here) -> Result<Value> {
    let run = text(&c.params, "run")?;
    let place = upkeep::Place {
        name: &here.name,
        zone: &here.zone,
        vectors: here.vectors.as_deref(),
    };
    loop {
        let claim = upkeep::claim(db, &c.plugin, run, &place).await?;
        let item = match claim {
            Claim::Idle(phase) => return Ok(json!({"item":null,"phase":phase})),
            Claim::Open(item) => *item,
            Claim::New(id, prepared) => {
                sqlx::query("SAVEPOINT upkeep_open")
                    .execute(&mut *db)
                    .await?;
                match begin(db, c, revision, &id, &prepared).await {
                    Ok(item) => {
                        sqlx::query("RELEASE upkeep_open").execute(&mut *db).await?;
                        item
                    }
                    Err(_) => {
                        sqlx::query("ROLLBACK TO upkeep_open")
                            .execute(&mut *db)
                            .await?;
                        sqlx::query("RELEASE upkeep_open").execute(&mut *db).await?;
                        upkeep::unavailable(db, &id).await?;
                        continue;
                    }
                }
            }
        };
        let subject = upkeep::audience(&item);
        return Ok(
            json!({"phase":"items","item":{"id":item.id,"kind":item.kind,"attempt":item.attempt,"self":subject.0,"audience":subject.1,
            "origin":{"maintenance":item.execution},"route":name(&item.kind),"purpose":item.purpose(),"call_id":item.call(),
            "timezone":item.zone,"name":here.name,"persona":here.soul}}),
        );
    }
}
/// Give a new item its own execution, bound to every message it was made from.
async fn begin(
    db: &mut SqliteConnection,
    c: &Change,
    revision: &str,
    id: &str,
    prepared: &upkeep::Prepared,
) -> Result<upkeep::Item> {
    let item = upkeep::item(db, &c.plugin, id).await?;
    run(db, c, revision, &item, &prepared.entry, Some(prepared)).await
}
/// An execution for the item's one call, kept under that call's own key.
async fn run(
    db: &mut SqliteConnection,
    c: &Change,
    revision: &str,
    item: &upkeep::Item,
    entry: &str,
    prepared: Option<&upkeep::Prepared>,
) -> Result<upkeep::Item> {
    let route_name = name(&item.kind);
    let route = route(db, &c.plugin, route_name)
        .await?
        .ok_or("no model for this item")?;
    let execution = new_id(db).await?;
    let origin = format!("maintenance:{execution}");
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'plugin',?)")
        .bind(&origin)
        .bind(entry)
        .execute(&mut *db)
        .await?;
    sqlx::query("INSERT INTO executions(id,origin,state) VALUES(?,?,'running')")
        .bind(&execution)
        .bind(origin)
        .execute(&mut *db)
        .await?;
    let params = json!({"item":item.id,"route":route_name});
    sqlx::query("INSERT INTO maintenance_roots VALUES(?,?,?,'upkeep',?,?,?,?,?)")
        .bind(&execution)
        .bind(&c.plugin)
        .bind(revision)
        .bind(item.purpose())
        .bind(NEXT)
        .bind(item.call())
        .bind(scope::hash(&params))
        .bind(params.to_string())
        .execute(&mut *db)
        .await?;
    // Register the item and its sources first. Budget admission authorizes the
    // maintenance root by looking up its open item under this execution.
    let opened = if let Some(prepared) = prepared {
        upkeep::bind(db, &execution, prepared).await?;
        upkeep::opened(db, &c.plugin, &item.id, &execution, prepared).await?
    } else {
        upkeep::repaired(db, item, &execution).await?;
        upkeep::item(db, &c.plugin, &item.id).await?
    };
    execution::root(
        db,
        &execution,
        slots(&route),
        route.profile.max_input_units,
        Some(0),
    )
    .await?;
    Ok(opened)
}
/// The one repair gets an execution of its own: the first call's keeps a reply that will never be settled.
async fn repair(
    db: &mut SqliteConnection,
    c: &Change,
    revision: &str,
    item: &upkeep::Item,
) -> Result<upkeep::Item> {
    let entry: String = sqlx::query_scalar(
        "SELECT o.conversation FROM executions x JOIN main_origins o ON o.ref=x.origin WHERE x.id=?",
    )
    .bind(&item.execution)
    .fetch_one(&mut *db)
    .await?;
    run(db, c, revision, item, &entry, None).await
}
/// Whether a reflection only waits for people to stop talking, or for the next day.
async fn waits(db: &mut SqliteConnection, c: &Change, here: &Here) -> Result<bool> {
    if super::check_reflection_foreground(db, c.foreground.as_ref())
        .await
        .is_err()
    {
        return Ok(true);
    }
    match &here.budget {
        Some(budget) => budget.spent(db).await,
        None => Ok(false),
    }
}

/// Read what became of the item's own paid call and settle the item with it. The plugin hands in no reply: the call is
/// found by the item's key, so a lost answer is looked up and never bought again. A call without an answer is judged only
/// when its whole walk along the models is over: the walk said so, or the connection that owned it is gone.
async fn settle(
    db: &mut SqliteConnection,
    c: &Change,
    revision: &str,
    here: &Here,
    id: &str,
) -> Result<Value> {
    let item = upkeep::item(db, &c.plugin, id).await?;
    /// The request, whether it waits for the foreground, whether its walk is over, its last attempt's state and whether
    /// every attempt was certainly refused.
    type Sent = (String, bool, bool, Option<String>, bool);
    let row: Option<Sent> = sqlx::query_as(
        "SELECT q.id,q.stopped IS 'deferred',q.ended OR q.dispatched_generation IS NOT ?1,a.state,
          NOT EXISTS(SELECT 1 FROM model_attempts t WHERE t.logical=q.logical AND NOT(t.state='rejected' AND t.not_accepted AND NOT t.ever_unknown))
         FROM host_aux_requests q
         LEFT JOIN model_attempts a ON a.logical=q.logical AND a.ordinal=(SELECT max(ordinal) FROM model_attempts WHERE logical=q.logical)
         WHERE q.plugin=?2 AND q.origin=?3 AND q.original_key=?4",
    )
    .bind(&c.generation)
    .bind(&c.plugin)
    .bind(json!({"maintenance":item.execution}).to_string())
    .bind(item.call())
    .fetch_optional(&mut *db)
    .await?;
    if let Some((_, waits, over, Some(_), true)) = &row
        && (*waits || *over)
    {
        // Nobody read any of it, so it may be sent again, whatever becomes of the item.
        upkeep::refused(db, id).await?;
    }
    if item.state != "open" {
        // Its request is settled all the same: the item changes nothing any more, and what it held is freed or barred.
        match &row {
            // The record of the call went with its sources.
            None => upkeep::heard(db, id, "unknown").await?,
            Some((_, _, _, Some(state), _)) if matches!(state.as_str(), "response" | "paired") => {
                upkeep::heard(db, id, "answered").await?;
            }
            Some((_, false, true, state, _)) => {
                let held = state.as_deref() == Some("response_held");
                upkeep::heard(db, id, if held { "answered" } else { "unknown" }).await?;
            }
            Some(_) => {}
        }
        return Ok(settled(&upkeep::item(db, &c.plugin, id).await?, false));
    }
    let sent = row
        .as_ref()
        .filter(|(_, waits, _, state, _)| state.is_some() && !waits);
    let reply = match sent {
        None if super::background::authorize(db, &item.execution)
            .await
            .is_err() =>
        {
            Reply::Failed("changed")
        }
        // Another call of this night took the last request it may send.
        None if !upkeep::may_leave(db, &item).await? => Reply::Skipped("budget"),
        None if c.params["abandon"] == true
            && !(item.kind == "reflect" && waits(db, c, here).await?) =>
        {
            Reply::Failed("not_sent")
        }
        None => return Ok(settled(&item, false)),
        Some((request, _, over, state, refused)) => match state.as_deref() {
            Some("response" | "paired") => {
                match aux_model::structured_receipt(db, &c.plugin, &c.generation, request).await {
                    Ok(receipt) => Reply::Value(receipt["result"].clone()),
                    Err(_) => Reply::Unusable("changed"),
                }
            }
            _ if !over => return Ok(settled(&item, false)),
            Some("response_held") => Reply::Invalid("unreadable"),
            _ if *refused => Reply::Failed("model_refused"),
            // A refusal that may have been paid for is no refusal.
            _ => Reply::Failed("reply_unknown"),
        },
    };
    let (mut item, again) = upkeep::settle(db, &c.plugin, id, reply).await?;
    if again {
        sqlx::query("SAVEPOINT upkeep_repair")
            .execute(&mut *db)
            .await?;
        match repair(db, c, revision, &item).await {
            Ok(renewed) => {
                sqlx::query("RELEASE upkeep_repair")
                    .execute(&mut *db)
                    .await?;
                item = renewed;
            }
            Err(_) => {
                sqlx::query("ROLLBACK TO upkeep_repair")
                    .execute(&mut *db)
                    .await?;
                sqlx::query("RELEASE upkeep_repair")
                    .execute(&mut *db)
                    .await?;
                upkeep::unavailable(db, id).await?;
                return Ok(settled(&upkeep::item(db, &c.plugin, id).await?, false));
            }
        }
    }
    Ok(settled(&item, again))
}
fn settled(item: &upkeep::Item, repair: bool) -> Value {
    json!({"item":item.id,"state":item.state,"reason":item.reason,"repair":repair})
}

/// What the image's plugin needs of the main model: a route for each kind of call, for upkeep origins only.
pub(crate) fn routes(main: &crate::runtime::main::Config, files: bool) -> Vec<(String, Route)> {
    let route = |task: &str, purposes: &[&str]| {
        let mut profile = main.clone();
        profile.native_web_search = false;
        profile.bridge_search = false;
        profile.bridge_search_limit = None;
        profile.vision_input = false;
        profile.tool_choice = None;
        profile.binding_endpoint = None;
        profile.audio_processor = None;
        profile.attachment_processor = None;
        profile.profile_task = files.then(|| task.into());
        let one = |value: &str| BTreeSet::from([value.to_owned()]);
        Route {
            profile,
            purposes: purposes.iter().map(|p| (*p).to_owned()).collect(),
            origins: one("maintenance"),
            entries: one("*"),
            media: BTreeSet::new(),
            jev: None,
        }
    };
    vec![
        (
            "dream".into(),
            route("memory_dream", &["dream", "distill", "select"]),
        ),
        (
            "reflect".into(),
            route("memory_self_reflection", &["reflect"]),
        ),
    ]
}
