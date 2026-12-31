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
        "maintenance.upkeep.open" => open(db, c, text(params, "kind")?).await?,
        "maintenance.upkeep.queue" => {
            let clusters: Vec<Vec<i64>> = serde_json::from_value(params["clusters"].clone())?;
            let reviewed: Vec<i64> = serde_json::from_value(params["reviewed"].clone())?;
            upkeep::queue(db, &c.plugin, text(params, "run")?, &clusters, &reviewed).await?
        }
        NEXT => next(db, c, &revision, here).await?,
        "maintenance.upkeep.settle" => settle(db, c).await?,
        "maintenance.upkeep.finish" => {
            let (result, new) = upkeep::finish(db, &c.plugin, text(params, "run")?).await?;
            if new {
                super::mark_success(db).await?;
            }
            result
        }
        "maintenance.upkeep.rollback" => {
            upkeep::rollback(db, params["run"].as_str(), params["operation"].as_i64()).await?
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
async fn open(db: &mut SqliteConnection, c: &Change, kind: &str) -> Result<Value> {
    // Nobody to ask: the slot stays open until a model is configured.
    if upkeep::enabled(kind) && route(db, &c.plugin, name(kind)).await?.is_none() {
        return Ok(json!({"run":null,"phase":null,"reason":"no_model"}));
    }
    upkeep::open(db, &c.plugin, kind).await
}

async fn next(db: &mut SqliteConnection, c: &Change, revision: &str, here: &Here) -> Result<Value> {
    let run = text(&c.params, "run")?;
    loop {
        let vectors = here.vectors.as_deref();
        let claim = upkeep::claim(db, &c.plugin, run, &here.name, &here.zone, vectors).await?;
        let item = match claim {
            Claim::Idle(phase) => return Ok(json!({"item":null,"phase":phase})),
            Claim::Open(item) => item,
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
        let zone = if item.kind == "reflect" {
            crate::settings::get().reflection.zone()
        } else {
            crate::settings::get().dream.zone.as_str()
        };
        let subject = upkeep::audience(&item);
        return Ok(
            json!({"phase":"items","item":{"id":item.id,"kind":item.kind,"attempt":item.attempt,"self":subject.0,"audience":subject.1,
            "origin":{"maintenance":item.execution},"route":name(&item.kind),"purpose":item.purpose(),"call_id":item.call(),
            "timezone":zone,"name":here.name,"persona":here.soul}}),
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
    let kind = upkeep::item(db, &c.plugin, id).await?;
    let route_name = name(&kind.kind);
    let route = route(db, &c.plugin, route_name)
        .await?
        .ok_or("no model for this item")?;
    let execution = new_id(db).await?;
    let origin = format!("maintenance:{execution}");
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'plugin',?)")
        .bind(&origin)
        .bind(&prepared.entry)
        .execute(&mut *db)
        .await?;
    sqlx::query("INSERT INTO executions(id,origin,state) VALUES(?,?,'running')")
        .bind(&execution)
        .bind(origin)
        .execute(&mut *db)
        .await?;
    let params = json!({"item":id,"route":route_name});
    sqlx::query("INSERT INTO maintenance_roots VALUES(?,?,?,'upkeep',?,?,?,?,?)")
        .bind(&execution)
        .bind(&c.plugin)
        .bind(revision)
        .bind(kind.purpose())
        .bind(NEXT)
        .bind(id)
        .bind(scope::hash(&params))
        .bind(params.to_string())
        .execute(&mut *db)
        .await?;
    upkeep::bind(db, &execution, prepared).await?;
    let item = upkeep::opened(db, &c.plugin, id, &execution, prepared).await?;
    execution::root(
        db,
        &execution,
        route.profile.root_slots.max(SLOTS),
        route.profile.max_input_units,
        Some(0),
    )
    .await?;
    Ok(item)
}

/// Read what became of the item's own paid call and settle the item with it. The plugin hands in no reply: the call is
/// found by the item's key, so a lost answer is looked up and never bought again.
async fn settle(db: &mut SqliteConnection, c: &Change) -> Result<Value> {
    let id = text(&c.params, "item")?;
    let item = upkeep::item(db, &c.plugin, id).await?;
    if item.state != "open" {
        return Ok(settled(&item, false));
    }
    let row: Option<(String, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT q.id,q.stopped,(SELECT state FROM model_attempts WHERE logical=q.logical ORDER BY ordinal DESC LIMIT 1)
         FROM host_aux_requests q WHERE q.plugin=? AND q.origin=? AND q.original_key=?",
    )
    .bind(&c.plugin)
    .bind(json!({"maintenance":item.execution}).to_string())
    .bind(item.call())
    .fetch_optional(&mut *db)
    .await?;
    let sent = row
        .as_ref()
        .filter(|(_, stopped, state)| state.is_some() && stopped.as_deref() != Some("deferred"));
    let reply = match sent {
        None if super::background::authorize(db, &item.execution)
            .await
            .is_err() =>
        {
            Reply::Failed("changed")
        }
        None if c.params["abandon"] == true => Reply::Failed("not_sent"),
        None => return Ok(settled(&item, false)),
        Some((request, _, state)) => match state.as_deref() {
            Some("response" | "paired") => {
                match aux_model::structured_receipt(db, &c.plugin, &c.generation, request).await {
                    Ok(receipt) => Reply::Value(receipt["result"].clone()),
                    Err(_) => Reply::Failed("changed"),
                }
            }
            Some("response_held") => Reply::Invalid("unreadable"),
            Some("rejected") => Reply::Failed("model_refused"),
            _ => Reply::Failed("reply_unknown"),
        },
    };
    let (item, repair) = upkeep::settle(db, &c.plugin, id, reply).await?;
    Ok(settled(&item, repair))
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
