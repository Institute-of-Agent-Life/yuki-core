//! Operator approval is retained separately from the installed request.
use crate::{
    Result,
    operator::domain::{get, put},
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::BTreeSet;

pub(super) async fn configure(
    db: &mut SqliteConnection,
    install: &super::Install,
) -> Result<BTreeSet<String>> {
    let key = format!("plugin-approval:{}", install.id);
    let manifest = install.revision()?;
    let declaration = crate::memory::scope::hash(&serde_json::to_value(install)?);
    let previous = get(db, &key).await?;
    if let Some(mut saved) = previous.clone()
        && saved["manifest"] == manifest
        && (saved["declaration"].is_null() || saved["declaration"] == declaration)
    {
        saved["declaration"] = json!(declaration);
        if saved["deployment"].is_null() {
            saved["deployment"] = json!(crate::identity::new_id(db).await?);
        }
        put(db, &key, &saved).await?;
        return Ok(if saved["approved"].is_array() {
            serde_json::from_value(saved["approved"].clone())?
        } else {
            BTreeSet::new()
        });
    }
    // Only the first local configuration boot supplies the initial operator grant.
    // Changed declarations require a fresh explicit approval, including after restart. The image's own memory
    // upkeep changes with the image and with the main model, so it keeps an approval nobody narrowed.
    let upkeep = install.bundled && install.maintenance.as_ref().is_some_and(|p| p.automatic);
    let approved = if previous.is_none() || (upkeep && whole(previous.as_ref())) {
        json!(install.grants)
    } else {
        Value::Null
    };
    let granted = approved.is_array();
    let deployment = crate::identity::new_id(db).await?;
    put(db,&key,&json!({"manifest":manifest,"declaration":declaration,"deployment":deployment,"requested":install.grants,"approved":approved})).await?;
    Ok(if granted {
        install.grants.clone()
    } else {
        BTreeSet::new()
    })
}

fn whole(saved: Option<&Value>) -> bool {
    saved.is_some_and(|saved| {
        saved["approved"].is_array() && saved["approved"] == saved["requested"]
    })
}

pub(crate) async fn prepare(
    db: &mut SqliteConnection,
    method: &str,
    body: &Value,
) -> Result<Value> {
    let id = body["plugin_id"].as_str().ok_or("validation_error")?;
    let before = super::configuration::status(db, &json!({"plugin_id":id})).await?;
    if before["revision"] != body["expected_revision"] {
        return Err("version_conflict".into());
    }
    match method {
        "plugin.approve" => {
            let requested: BTreeSet<String> =
                serde_json::from_value(before["requested_permissions"].clone())?;
            let selected: BTreeSet<String> = match body.get("permissions") {
                Some(v) => serde_json::from_value(v.clone())?,
                None => requested.clone(),
            };
            if !selected.is_subset(&requested) {
                return Err("precondition_failed".into());
            }
            let approved: BTreeSet<String> =
                serde_json::from_value(before["approved_permissions"].clone())?;
            let approval_key = format!("plugin-approval:{id}");
            let mut decision = get(db, &approval_key).await?.ok_or("precondition_failed")?;
            if get(db, &format!("plugin-install:{id}")).await?.is_none() {
                return Err("precondition_failed".into());
            }
            if selected != approved || !decision["approved"].is_array() {
                super::domain::apply(db, &super::Change::Enable(id.into(), false)).await?;
                sqlx::query("UPDATE host_installations SET grants=? WHERE plugin=?")
                    .bind(serde_json::to_string(&selected)?)
                    .bind(id)
                    .execute(&mut *db)
                    .await?;
                decision["approved"] = json!(selected);
                put(db, &approval_key, &decision).await?;
                if selected.contains("forget.owner") {
                    sqlx::query("INSERT INTO source_owners(id,enabled) VALUES(?,0) ON CONFLICT(id) DO NOTHING").bind(id).execute(&mut *db).await?;
                }
            }
        }
        "plugin.enable" | "plugin.disable" => {
            super::domain::apply(
                db,
                &super::Change::Enable(id.into(), method == "plugin.enable"),
            )
            .await?;
        }
        "plugin.doctor" => {}
        _ => return Err("unsupported_control_method".into()),
    }
    super::configuration::status(db, &json!({"plugin_id":id})).await
}

/// What a person decided about one plugin, and what they were shown.
#[derive(serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Decision {
    enabled: bool,
    permissions: BTreeSet<String>,
    /// The `[[plugins]]` table of `yuki.toml` it was made on.
    declaration: Value,
}

pub(crate) type Decisions = std::collections::BTreeMap<String, Decision>;

/// Bring the plugins of a stopped Host to what was decided, whole or not at all. The others stay as they are: a
/// `discover` here would take the first approval from every plugin the Host has not started yet. `declared` are the
/// tables of `yuki.toml`, `installs` what the Host makes of them. Refused before any change where one says something
/// else than was shown.
pub(crate) async fn decide(
    db: &mut SqliteConnection,
    installs: &[super::Install],
    declared: &[Value],
    decisions: &Decisions,
) -> Result<Value> {
    super::grants::validate(installs)?;
    let mut chosen = Vec::new();
    for (id, decision) in decisions {
        let install = installs.iter().find(|install| install.id == *id);
        let Some(install) = install.filter(|install| !install.bundled) else {
            if decision.enabled {
                return Ok(json!({"refused":{"plugin":id,"reason":"missing"}}));
            }
            continue;
        };
        if decision.enabled
            && (install.grants != decision.permissions
                || !declared.contains(&decision.declaration)
                || decision.declaration["id"] != id.as_str())
        {
            return Ok(json!({"refused":{"plugin":id,"reason":"changed"}}));
        }
        chosen.push((install, decision));
    }
    let mut changed = 0;
    for (install, decision) in chosen {
        let before = super::domain::known(db, install).await?;
        let read = json!({"plugin_id":install.id});
        let mut state = super::configuration::status(db, &read).await?;
        let approved: BTreeSet<String> =
            serde_json::from_value(state["approved_permissions"].clone())?;
        if decision.enabled && (state["status"] == "discovered" || approved != decision.permissions)
        {
            let body = json!({"plugin_id":install.id,"expected_revision":state["revision"],
                "permissions":decision.permissions});
            state = prepare(db, "plugin.approve", &body).await?;
        }
        if state["enabled"] != decision.enabled {
            let method = if decision.enabled {
                "plugin.enable"
            } else {
                "plugin.disable"
            };
            let body = json!({"plugin_id":install.id,"expected_revision":state["revision"]});
            state = prepare(db, method, &body).await?;
        }
        if state["enabled"] != decision.enabled {
            return Err("state_mismatch".into());
        }
        let after = (decision.enabled, state["approved_permissions"].clone());
        changed += u32::from(before.is_none_or(|before| before != after));
    }
    Ok(json!({"changed":changed}))
}

pub(crate) async fn discover(
    db: &mut SqliteConnection,
    installs: &[super::Install],
) -> Result<String> {
    super::grants::validate(installs)?;
    let mut changed = Vec::new();
    for install in installs {
        let key = format!("plugin-install:{}", install.id);
        if get(db, &key).await?.as_ref() != Some(&serde_json::to_value(install)?) {
            changed.push(install.id.clone());
        }
    }
    let known: Vec<String> = sqlx::query_scalar("SELECT plugin FROM host_installations")
        .fetch_all(&mut *db)
        .await?;
    for id in known {
        if changed.contains(&id) || !installs.iter().any(|i| i.id == id) {
            super::domain::apply(db, &super::Change::Enable(id.clone(), false)).await?;
            sqlx::query("DELETE FROM host_commands WHERE plugin=?")
                .bind(&id)
                .execute(&mut *db)
                .await?;
            sqlx::query("DELETE FROM core_meta WHERE key=?")
                .bind(format!("plugin-install:{id}"))
                .execute(&mut *db)
                .await?;
        }
    }
    for install in installs.iter().filter(|i| changed.contains(&i.id)) {
        let declaration = crate::memory::scope::hash(&serde_json::to_value(install)?);
        let deployment = crate::identity::new_id(db).await?;
        put(db,&format!("plugin-approval:{}",install.id),&json!({"manifest":install.revision()?,"declaration":declaration,"deployment":deployment,"requested":install.grants,"approved":null})).await?;
        super::domain::register(db, install, &BTreeSet::new(), false).await?;
    }
    inventory(db).await
}
pub(crate) async fn inventory(db: &mut SqliteConnection) -> Result<String> {
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT key,value FROM core_meta WHERE key LIKE 'plugin-install:%' ORDER BY key",
    )
    .fetch_all(db)
    .await?;
    Ok(crate::memory::scope::hash(&json!(rows)))
}

pub(crate) async fn result(db: &mut SqliteConnection, method: &str, id: &str) -> Result<Value> {
    let state = super::configuration::status(db, &json!({"plugin_id":id})).await?;
    let mut result = json!({"resource_id":id,"revision":state["revision"],"effective_state":{"status":state["status"]}});
    if method == "plugin.doctor" {
        let pending: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM owner_erasures WHERE owner=? AND proof IS NULL)",
        )
        .bind(id)
        .fetch_one(&mut *db)
        .await?;
        let mut problems = Vec::new();
        if pending {
            problems.push("erasure_pending");
        }
        if state["status"] == "failed" {
            problems.push("instance_unavailable");
        }
        if state["status"] == "discovered" {
            problems.push("approval_required");
        }
        if state["status"] == "unavailable" {
            problems.push("installation_unavailable");
        }
        if state["status"] != "discovered"
            && state["status"] != "unavailable"
            && get(db, &format!("plugin-config-definition:{id}"))
                .await?
                .is_some()
        {
            let config = super::configuration::read(db, &json!({"plugin_id":id})).await?;
            if config["valid"] != true {
                problems.push("configuration_invalid");
            }
        }
        result["effective_state"] = json!({"status":if problems.is_empty(){"healthy"}else{"unhealthy"},"diagnostics":{"plugin_id":id,"problems":problems,"runtime_status":state["status"]}});
    }
    Ok(result)
}
