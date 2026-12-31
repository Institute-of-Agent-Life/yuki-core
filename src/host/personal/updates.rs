//! The paired installer owns execution. The core stores offers, atomic claims and receipts only.
use super::credentials::{self, Principal};
use crate::{Result, identity::new_id};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::BTreeMap;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Target {
    id: String,
    scope: String,
    label: String,
    current: String,
    available: Option<String>,
    detail: String,
    reference: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Catalog {
    targets: Vec<Target>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Receipt {
    operation_id: String,
    status: String,
    detail: String,
}

fn installer(who: &Principal) -> Result<()> {
    if who.thread.is_some() || who.request_person != who.owner {
        return Err("forbidden".into());
    }
    Ok(())
}

async fn expire(db: &mut SqliteConnection) -> Result<()> {
    sqlx::query("UPDATE installation_operations SET status='failed',detail='claim_expired',updated=unixepoch()
                 WHERE status='pending' AND expires<=unixepoch()").execute(db).await?;
    Ok(())
}

pub(super) async fn sync(
    db: &mut SqliteConnection,
    who: &Principal,
    catalog: &Catalog,
) -> Result<Value> {
    installer(who)?;
    expire(db).await?;
    let mut targets = BTreeMap::new();
    for item in &catalog.targets {
        if item.id.trim().is_empty()
            || item.reference.trim().is_empty()
            || !matches!(item.scope.as_str(), "deployment" | "device")
            || targets.insert(item.id.clone(), json!(item)).is_some()
        {
            return Err("validation_error".into());
        }
    }
    targets.retain(|_, v| who.admin || v["scope"] == "device");
    let existing: Vec<(String, String, String)> =
        sqlx::query_as("SELECT token,item,target FROM installation_offers WHERE device=?")
            .bind(&who.device)
            .fetch_all(&mut *db)
            .await?;
    for (token, id, encoded) in existing {
        let old: Value = serde_json::from_str(&encoded)?;
        if let Some(item) = targets.get(&id)
            && ["scope", "current", "available", "reference"]
                .iter()
                .all(|key| old[*key] == item[*key])
        {
            sqlx::query("UPDATE installation_offers SET target=? WHERE token=?")
                .bind(item.to_string())
                .bind(&token)
                .execute(&mut *db)
                .await?;
            targets.remove(&id);
            continue;
        }
        sqlx::query("DELETE FROM installation_offers WHERE token=?")
            .bind(&token)
            .execute(&mut *db)
            .await?;
        sqlx::query("UPDATE installation_operations SET status='failed',detail='offer_withdrawn',updated=unixepoch()
                     WHERE token=? AND status='pending'").bind(token).execute(&mut *db).await?;
    }
    for (id, item) in targets {
        sqlx::query("INSERT INTO installation_offers VALUES(?,?,?,?)")
            .bind(new_id(db).await?)
            .bind(&who.device)
            .bind(id)
            .bind(item.to_string())
            .execute(&mut *db)
            .await?;
    }
    let rows: Vec<(String,String,String)> = sqlx::query_as(
        "SELECT id,target,status FROM installation_operations WHERE device=? AND status IN ('pending','running') ORDER BY rowid")
        .bind(&who.device).fetch_all(db).await?;
    let mut pending = Vec::new();
    for (id, encoded, status) in rows {
        let target: Value = serde_json::from_str(&encoded)?;
        pending.push(json!({"operation_id":id,"target":target,"status":status}));
    }
    Ok(json!({"pending":pending}))
}

pub(super) async fn inventory(db: &mut SqliteConnection, person: &str) -> Result<Value> {
    let rows: Vec<(String,String,String)> = sqlx::query_as(
        "SELECT o.token,o.target,d.label FROM installation_offers o
         JOIN personal_devices d ON d.id=o.device AND d.purpose='chat' AND d.revoked IS NULL
         JOIN device_origins x ON x.device_id=d.id JOIN persons p ON p.id=x.original_person AND p.enabled
         JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         JOIN persons a ON a.id=? AND a.enabled AND coalesce(a.current_root,a.id)=r.id
         WHERE json_extract(o.target,'$.scope')='device' OR (a.id=r.id AND p.id=r.id AND r.admin)
         ORDER BY d.label,o.token")
        .bind(person).fetch_all(db).await?;
    let mut targets = Vec::new();
    for (token, encoded, host) in rows {
        let mut target: Value = serde_json::from_str(&encoded)?;
        target["token"] = json!(token);
        target["host"] = json!(host);
        targets.push(target);
    }
    Ok(json!({"targets":targets}))
}

// Protected operator selects a single, advertised immutable offer. No command or path is accepted.
pub(super) async fn approve(
    db: &mut SqliteConnection,
    person: &str,
    request: &str,
    token: &str,
    ttl: u32,
) -> Result<Value> {
    credentials::uuid(request)?;
    if !(1..=86400).contains(&ttl) {
        return Err("validation_error".into());
    }
    expire(db).await?;
    let previous: Option<(String, String, String, String)> = sqlx::query_as(
        "SELECT o.token,o.id,o.status,o.detail FROM installation_selections s
         JOIN installation_operations o ON o.id=s.operation WHERE s.person=? AND s.request=?",
    )
    .bind(person)
    .bind(request)
    .fetch_optional(&mut *db)
    .await?;
    if let Some((old, id, status, detail)) = previous {
        if old != token {
            return Err("request_conflict".into());
        }
        return Ok(json!({"operation_id":id,"status":status,"detail":detail}));
    }
    let offers = inventory(db, person).await?;
    let own = offers["targets"]
        .as_array()
        .and_then(|items| items.iter().find(|v| v["token"] == token));
    let detail = match own {
        Some(row) if !row["available"].is_null() => None,
        Some(row) => Some(row["detail"].as_str().unwrap_or("")),
        None => Some("offer_unavailable"),
    };
    if let Some(detail) = detail {
        // Nothing to install, or an offer to somebody else: it failed, and the request answers so from now on.
        // What somebody else was offered is not told.
        let target = if own.is_some() { "target" } else { "'{}'" };
        let id = new_id(db).await?;
        let known = sqlx::query(&format!(
            "INSERT INTO installation_operations SELECT ?,device,?,token,{target},'failed',?,unixepoch(),unixepoch()
             FROM installation_offers WHERE token=?"
        ))
        .bind(&id)
        .bind(person)
        .bind(detail)
        .bind(token)
        .execute(&mut *db)
        .await?
        .rows_affected()
            == 1;
        if !known {
            return Err("not_found".into());
        }
        sqlx::query("INSERT INTO installation_selections VALUES(?,?,?)")
            .bind(person)
            .bind(request)
            .bind(&id)
            .execute(db)
            .await?;
        return Ok(json!({"operation_id":id,"status":"failed","detail":detail}));
    }
    let existing: Option<(String,String)> = sqlx::query_as(
        "SELECT id,status FROM installation_operations WHERE token=? AND status IN ('pending','running')")
        .bind(token).fetch_optional(&mut *db).await?;
    let (id, status) = if let Some(pair) = existing {
        pair
    } else {
        let id = new_id(db).await?;
        sqlx::query(
            "INSERT INTO installation_operations
                     SELECT ?,device,?,token,target,'pending','',unixepoch()+?,unixepoch()
                     FROM installation_offers WHERE token=?",
        )
        .bind(&id)
        .bind(person)
        .bind(i64::from(ttl))
        .bind(token)
        .execute(&mut *db)
        .await?;
        (id, String::from("pending"))
    };
    sqlx::query("INSERT INTO installation_selections VALUES(?,?,?)")
        .bind(person)
        .bind(request)
        .bind(&id)
        .execute(db)
        .await?;
    Ok(json!({"operation_id":id,"status":status}))
}

pub(super) async fn claim(db: &mut SqliteConnection, who: &Principal, id: &str) -> Result<Value> {
    installer(who)?;
    expire(db).await?;
    let claimed = sqlx::query(
        "UPDATE installation_operations SET status='running',updated=unixepoch()
         WHERE id=? AND device=? AND status='pending' AND expires>unixepoch()
         AND EXISTS (SELECT 1 FROM installation_offers f WHERE f.token=installation_operations.token
                     AND f.device=installation_operations.device)
         AND EXISTS (SELECT 1 FROM persons a WHERE a.id=installation_operations.person
                     AND a.enabled AND coalesce(a.current_root,a.id)=?
                     AND (json_extract(installation_operations.target,'$.scope')='device'
                          OR (? AND a.current_root IS NULL AND a.admin)))",
    )
    .bind(id)
    .bind(&who.device)
    .bind(&who.root)
    .bind(who.admin)
    .execute(&mut *db)
    .await?
    .rows_affected()
        == 1;
    if !claimed {
        sqlx::query("UPDATE installation_operations SET status='failed',detail='permission_revoked',updated=unixepoch()
                     WHERE id=? AND device=? AND status='pending'")
            .bind(id).bind(&who.device).execute(db).await?;
    }
    Ok(json!({"claimed":claimed}))
}

pub(super) async fn result(
    db: &mut SqliteConnection,
    who: &Principal,
    receipt: &Receipt,
) -> Result<Value> {
    installer(who)?;
    if !matches!(receipt.status.as_str(), "succeeded" | "failed" | "unknown") {
        return Err("validation_error".into());
    }
    let recorded = sqlx::query(
        "UPDATE installation_operations SET status=?1,detail=?2,updated=unixepoch()
         WHERE id=?3 AND device=?4 AND EXISTS(SELECT 1 FROM persons p WHERE p.id=installation_operations.person
         AND coalesce(p.current_root,p.id)=?5)
         AND ((status=?1 AND detail=?2) OR (status<>?1 AND status IN ('running','unknown')))")
        .bind(&receipt.status).bind(&receipt.detail).bind(&receipt.operation_id).bind(&who.device)
        .bind(&who.root).execute(db).await?.rows_affected()==1;
    Ok(json!({"recorded":recorded}))
}
