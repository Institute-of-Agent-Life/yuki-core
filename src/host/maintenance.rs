mod background;
mod content;
mod dream;
mod fact_sources;
mod preview;
mod quality;
mod reads;
mod reembed;
mod reflection_budget;
mod scope;
mod tools;
mod upkeep;
use crate::{Result, store::Store};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};

pub(crate) use reembed::profiles as embedding_profiles;
pub(crate) use reflection_budget::ReflectionBudget;
pub(crate) use upkeep::{most as upkeep_most, ready as upkeep_ready};

#[derive(Debug)]
pub(crate) struct ReflectionDeferred;

impl std::fmt::Display for ReflectionDeferred {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("reflection_deferred_for_foreground")
    }
}

impl std::error::Error for ReflectionDeferred {}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scope {
    pub actor: String,
    pub entry: String,
    pub methods: BTreeSet<String>,
    pub purposes: BTreeSet<String>,
    #[serde(default)]
    pub routes: BTreeSet<String>,
    #[serde(default)]
    pub embedding_routes: BTreeSet<String>,
    pub write_subject: Option<crate::memory::facts::Subject>,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    #[serde(default)]
    pub scopes: BTreeMap<String, Scope>,
    /// The Host's own memory upkeep, which reads every scope: for an official plugin alone.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub automatic: bool,
    #[serde(default)]
    pub embedding_routes: BTreeMap<String, crate::memory::embedding::profile::Profile>,
}
impl Policy {
    pub(super) fn validate(&self, install: &super::Install) -> Result<()> {
        if (self.scopes.is_empty() && !self.automatic) || !install.grants.contains("forget.owner") {
            return Err("maintenance requires installed scopes and erasure support".into());
        }
        if self.automatic
            && (!install.namespace.starts_with("official.")
                || !upkeep::METHODS.iter().all(|m| install.grants.contains(*m)))
        {
            return Err("automatic upkeep is for an official plugin with all its grants".into());
        }
        for profile in self.embedding_routes.values() {
            crate::memory::embedding::Config {
                mode: crate::memory::embedding::Mode::Hybrid,
                embedding: Some(profile.clone()),
            }
            .validate()?;
        }
        for (name, scope) in &self.scopes {
            if name.is_empty()
                || name.len() > 128
                || scope.actor.is_empty()
                || scope.entry.is_empty()
                || scope.methods.is_empty()
                || scope.purposes.is_empty()
                || scope
                    .methods
                    .iter()
                    .any(|m| !m.starts_with("maintenance.") || !install.grants.contains(m))
                || scope
                    .embedding_routes
                    .iter()
                    .any(|route| !self.embedding_routes.contains_key(route))
                || scope
                    .routes
                    .iter()
                    .any(|route| !install.aux_routes.contains_key(route))
            {
                return Err("invalid installed maintenance authority".into());
            }
        }
        Ok(())
    }
}
pub struct Change {
    pub plugin: String,
    pub generation: String,
    pub method: String,
    pub params: Value,
    pub paid_request: Option<String>,
    pub foreground: Option<(crate::runtime::main::activity::Active, u32)>,
    pub upkeep: Option<upkeep::Here>,
}
pub(super) async fn configure(db: &mut SqliteConnection, install: &super::Install) -> Result<()> {
    if let Some(policy) = &install.maintenance {
        sqlx::query("INSERT OR IGNORE INTO host_maintenance VALUES(?,?,?)")
            .bind(&install.id)
            .bind(install.revision()?)
            .bind(serde_json::to_string(policy)?)
            .execute(db)
            .await?;
    }
    Ok(())
}
pub(super) async fn callback(
    store: &Store,
    plugin: &str,
    generation: &str,
    method: &str,
    params: Value,
) -> Result<Value> {
    let change = || Change {
        plugin: plugin.into(),
        generation: generation.into(),
        method: method.into(),
        params: params.clone(),
        paid_request: None,
        foreground: reflection_foreground(store),
        upkeep: None,
    };
    if method.starts_with(upkeep::PREFIX) {
        return upkeep::callback(store, change()).await;
    }
    let first = super::write(store, super::Change::Maintenance(Box::new(change()))).await?;
    if method == "maintenance.extract.preview" && params.get("request").is_none() {
        let receipt = super::aux_model::callback(
            store,
            plugin,
            generation,
            "llm.complete",
            first["model_params"].clone(),
        )
        .await?;
        if !matches!(receipt["state"].as_str(), Some("response" | "paired")) {
            return Ok(serde_json::json!({"preview":null,"receipt":receipt}));
        }
        let mut ready = change();
        ready.paid_request = Some(
            receipt["request"]
                .as_str()
                .ok_or("missing paid extraction request")?
                .into(),
        );
        return super::write(store, super::Change::Maintenance(Box::new(ready))).await;
    }
    if method == "maintenance.reembed" && first["dispatch_now"] == true {
        let logical = first["logical"]
            .as_str()
            .ok_or("missing original embedding job")?;
        let profile = reembed::profile(store, plugin, logical).await?;
        let _outcome =
            crate::memory::embedding::run_scoped(store, std::sync::Arc::new(profile), logical)
                .await;
        return super::write(store, super::Change::Maintenance(Box::new(change()))).await;
    }
    Ok(first)
}
// Updated only by a new successful apply in its writer transaction. Replays
// return before this point and rollbacks cannot advance the public timestamp.
async fn mark_success(db: &mut SqliteConnection) -> Result<()> {
    sqlx::query(
        "INSERT INTO core_meta(key,value)
         VALUES('memory-maintenance-last-success',strftime('%Y-%m-%dT%H:%M:%fZ','now'))
         ON CONFLICT(key) DO UPDATE SET value=excluded.value,revision=revision+1",
    )
    .execute(db)
    .await?;
    Ok(())
}

pub(super) async fn apply(db: &mut SqliteConnection, c: &Change) -> Result<Value> {
    if c.method.starts_with(upkeep::PREFIX) {
        return upkeep::apply(db, c).await;
    }
    let def = super::grants::schema(&c.method, "plugin_to_host", &c.params)?;
    super::domain::active(
        db,
        &c.plugin,
        &c.generation,
        def["grant"].as_str().ok_or("missing grant")?,
    )
    .await?;
    let granted = scope::resolve(db, c).await?;
    if c.params["purpose"] == "reflect"
        && matches!(
            c.method.as_str(),
            "maintenance.history.page"
                | "maintenance.tool.page"
                | "maintenance.model.open"
                | "maintenance.extract.preview"
                | "maintenance.extract.apply"
        )
    {
        check_reflection_foreground(db, c.foreground.as_ref()).await?;
    }
    if c.method == "maintenance.extract.preview"
        && c.params.get("request").is_none()
        && c.paid_request.is_none()
    {
        return background::open(db, c, &granted).await;
    }
    let result = match c.method.as_str() {
        "maintenance.dream.begin" | "maintenance.dream.publish" | "maintenance.dream.rollback" => {
            dream::apply(db, c, &granted).await?
        }
        "maintenance.tool.page" => tools::page(db, c, &granted).await?,
        "maintenance.dependencies" => content::dependencies(db, c, &granted).await?,
        "maintenance.content" => content::read(db, c, &granted).await?,
        "maintenance.model.open" => background::open(db, c, &granted).await?,
        "maintenance.reembed" => reembed::prepare(db, c, &granted).await?,
        "maintenance.extract.preview" => preview::prepare(db, c, &granted).await?,
        "maintenance.extract.apply" => preview::apply(db, c, &granted).await?,
        "maintenance.history.page" => reads::history(db, c, &granted).await?,
        "maintenance.fact.page" => reads::facts(db, c, &granted, false).await?,
        "maintenance.evidence" => reads::facts(db, c, &granted, true).await?,
        "maintenance.audit" => reads::audit(db, c, &granted).await?,
        "maintenance.audit.apply" => reads::apply_audit(db, c, &granted).await?,
        _ => return Err("maintenance method not available".into()),
    };
    if !jsonschema::validator_for(&def["result"])?.is_valid(&result) {
        return Err("maintenance response violates public schema".into());
    }
    Ok(result)
}

pub(super) fn reflection_foreground(
    store: &Store,
) -> Option<(crate::runtime::main::activity::Active, u32)> {
    store.main.as_ref()?;
    let seconds = store.reflection_budget.as_ref()?.quiet_seconds()?;
    Some((store.active_turns.clone(), seconds))
}

pub(super) async fn check_reflection_foreground(
    db: &mut SqliteConnection,
    policy: Option<&(crate::runtime::main::activity::Active, u32)>,
) -> Result<()> {
    let Some((activity, seconds)) = policy else {
        return Ok(());
    };
    let queued = sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM main_turns t JOIN executions x ON x.id=t.execution
         WHERE x.source IS NOT NULL AND x.state IN ('pending','running') AND NOT x.cancelled
           AND NOT EXISTS(SELECT 1 FROM work_suspensions w WHERE w.work=x.work_id))",
    )
    .fetch_one(db)
    .await?;
    if queued || !activity.foreground_idle(*seconds) {
        return Err(ReflectionDeferred.into());
    }
    Ok(())
}

#[cfg(test)]
#[tokio::test]
async fn maintenance_success_follows_the_receipt_transaction() {
    use sqlx::Connection;

    let mut db = SqliteConnection::connect("sqlite::memory:").await.unwrap();
    sqlx::query(
        "CREATE TABLE core_meta(key TEXT PRIMARY KEY,value TEXT,revision INTEGER DEFAULT 1)",
    )
    .execute(&mut db)
    .await
    .unwrap();
    let mut tx = db.begin().await.unwrap();
    mark_success(&mut tx).await.unwrap();
    tx.rollback().await.unwrap();
    let count: i64 = sqlx::query_scalar("SELECT count(*) FROM core_meta")
        .fetch_one(&mut db)
        .await
        .unwrap();
    assert_eq!(count, 0);
    mark_success(&mut db).await.unwrap();
    mark_success(&mut db).await.unwrap();
    let (stamp, revision): (String, i64) = sqlx::query_as(
        "SELECT value,revision FROM core_meta WHERE key='memory-maintenance-last-success'",
    )
    .fetch_one(&mut db)
    .await
    .unwrap();
    assert_eq!(revision, 2);
    assert!(chrono::DateTime::parse_from_rfc3339(&stamp).is_ok());
}

pub(crate) use background::{is_background, resolve_origin};
pub(crate) use upkeep::routes as upkeep_routes;
pub(crate) async fn authorize(db: &mut SqliteConnection, execution: &str) -> Result<()> {
    background::authorize(db, execution).await?;
    reembed::authorize(db, execution).await
}
