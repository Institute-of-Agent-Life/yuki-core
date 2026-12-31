//! Personal grants are scoped to the connector's inbox. They confer no other device rights.
use super::credentials::{self, Principal};
use crate::{Result, identity::new_id};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Publish {
    request_id: String,
    device_id: String,
    grantee_person_id: String,
    access: String,
    label: String,
}

async fn list(
    db: &mut SqliteConnection,
    who: &Principal,
    published: bool,
    id: Option<&str>,
) -> Result<Vec<Value>> {
    let records = sqlx::query(
        "SELECT g.*,d.label AS computer,o.name AS provider,r.name AS recipient,
          (d.revoked IS NOT NULL OR NOT p.enabled OR NOT o.enabled OR
           coalesce(p.current_root,p.id)<>coalesce(o.current_root,o.id)) AS lost
         FROM personal_computer_grants g JOIN personal_devices d ON d.id=g.device
         JOIN device_origins x ON x.device_id=d.id JOIN persons p ON p.id=x.original_person
         JOIN persons o ON o.id=g.owner JOIN persons r ON r.id=g.grantee
         WHERE CASE WHEN ?1 THEN coalesce(o.current_root,o.id) ELSE coalesce(r.current_root,r.id) END=?2
           AND (?3 IS NULL OR g.id=?3) ORDER BY g.created DESC,g.id")
        .bind(published).bind(&who.root).bind(id).fetch_all(db).await?;
    let mut items = Vec::new();
    for row in records {
        let revoked: Option<i64> = row.get("revoked");
        let state = if revoked.is_some() {
            "revoked"
        } else if row.get::<bool, _>("lost") {
            "device_revoked"
        } else {
            "active"
        };
        let mut v = json!({"id":row.get::<&str,_>("id"),"label":row.get::<&str,_>("label"),
            "access":"receive_files","state":state,"created_at":credentials::stamp(row.get("created"))?,
            "revoked_at":revoked.map(credentials::stamp).transpose()?});
        if published {
            v["device"] =
                json!({"id":row.get::<&str,_>("device"),"label":row.get::<&str,_>("computer")});
            v["grantee"] = json!({"person_id":row.get::<&str,_>("grantee"),"name":row.get::<&str,_>("recipient")});
        } else {
            v["provider"] = json!(row.get::<&str, _>("provider"));
        }
        items.push(v);
    }
    Ok(items)
}

pub(super) async fn overview(db: &mut SqliteConnection, who: &Principal) -> Result<Value> {
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT d.id,d.label FROM personal_devices d JOIN device_origins x ON x.device_id=d.id
         JOIN persons p ON p.id=x.original_person AND p.enabled
         WHERE d.revoked IS NULL AND d.purpose='connector' AND coalesce(p.current_root,p.id)=?
         ORDER BY d.created,d.id",
    )
    .bind(&who.root)
    .fetch_all(&mut *db)
    .await?;
    let computers: Vec<_> = rows
        .into_iter()
        .map(|(id, label)| json!({"id":id,"label":label}))
        .collect();
    let people: Vec<(String,String)> = sqlx::query_as(
        "SELECT DISTINCT r.id,r.name FROM events mine JOIN persons me ON me.id=mine.raw_actor AND me.enabled
         JOIN entries e ON e.id=mine.entry_id AND e.scope='group' AND e.closed_at IS NULL
         JOIN events other ON other.entry_id=e.id JOIN persons p ON p.id=other.raw_actor AND p.enabled
         JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         WHERE coalesce(me.current_root,me.id)=?1 AND r.id<>?1
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source IN (mine.id,other.id))
         ORDER BY r.name,r.id")
        .bind(&who.root).fetch_all(&mut *db).await?;
    let candidates: Vec<_> = people
        .into_iter()
        .map(|(id, name)| json!({"person_id":id,"name":name}))
        .collect();
    Ok(
        json!({"published":list(db,who,true,None).await?, "received":list(db,who,false,None).await?,
               "computers":computers,"candidates":candidates}),
    )
}

async fn owner_view(db: &mut SqliteConnection, who: &Principal, id: &str) -> Result<Value> {
    list(db, who, true, Some(id))
        .await?
        .pop()
        .ok_or_else(|| "not_found".into())
}

async fn prior(
    db: &mut SqliteConnection,
    who: &Principal,
    request: &str,
    digest: &str,
) -> Result<Option<Value>> {
    credentials::uuid(request)?;
    let row: Option<(String, String)> = sqlx::query_as(
        "SELECT digest,grant_id FROM personal_grant_requests WHERE issuer=? AND operation=?",
    )
    .bind(&who.device)
    .bind(request)
    .fetch_optional(&mut *db)
    .await?;
    let Some((saved, id)) = row else {
        return Ok(None);
    };
    if saved != digest {
        return Err("request_conflict".into());
    }
    Ok(Some(owner_view(db, who, &id).await?))
}

async fn save(
    db: &mut SqliteConnection,
    who: &Principal,
    request: &str,
    digest: &str,
    id: &str,
) -> Result<Value> {
    sqlx::query("INSERT INTO personal_grant_requests VALUES(?,?,?,?)")
        .bind(&who.device)
        .bind(request)
        .bind(digest)
        .bind(id)
        .execute(&mut *db)
        .await?;
    owner_view(db, who, id).await
}

pub(super) async fn publish(
    db: &mut SqliteConnection,
    who: &Principal,
    body: &Publish,
) -> Result<Value> {
    let label = body.label.trim();
    if body.access != "receive_files" || label.is_empty() || body.label.chars().count() > 128 {
        return Err("validation_error".into());
    }
    credentials::uuid(&body.device_id)?;
    credentials::uuid(&body.grantee_person_id)?;
    let digest = credentials::fingerprint(
        "receive_files",
        &body.device_id,
        &json!([body.grantee_person_id, label]),
    );
    if let Some(view) = prior(db, who, &body.request_id, &digest).await? {
        return Ok(view);
    }
    let id = grant(db, who, &body.device_id, &body.grantee_person_id, label).await?;
    save(db, who, &body.request_id, &digest, &id).await
}

/// Let another person send files to one of this person's computers.
pub(super) async fn grant(
    db: &mut SqliteConnection,
    who: &Principal,
    device_id: &str,
    grantee: &str,
    label: &str,
) -> Result<String> {
    let device = credentials::device(db, device_id, credentials::Purpose::Connector)
        .await
        .map_err(|_| "not_found")?;
    if device.root != who.root {
        return Err("not_found".into());
    }
    let person: String = sqlx::query_scalar(
        "SELECT r.id FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         WHERE p.id=? AND p.enabled")
        .bind(grantee).fetch_optional(&mut *db).await?.ok_or("not_found")?;
    if person == who.root {
        return Err("validation_error".into());
    }
    let active: Option<String> = sqlx::query_scalar(
        "SELECT g.id FROM personal_computer_grants g JOIN persons p ON p.id=g.grantee
         WHERE g.device=? AND coalesce(p.current_root,p.id)=? AND g.revoked IS NULL ORDER BY g.id LIMIT 1")
        .bind(device_id).bind(&person).fetch_optional(&mut *db).await?;
    if let Some(id) = active {
        Ok(id)
    } else {
        let id = new_id(db).await?;
        sqlx::query("INSERT INTO personal_computer_grants VALUES(?,?,?,?,?,?,NULL)")
            .bind(&id)
            .bind(device_id)
            .bind(&who.root)
            .bind(person)
            .bind(label)
            .bind(credentials::now()?)
            .execute(&mut *db)
            .await?;
        Ok(id)
    }
}

pub(super) async fn revoke(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    request: &str,
) -> Result<Value> {
    credentials::uuid(id)?;
    let digest = credentials::fingerprint("revoke_receive_files", id, &json!({}));
    if let Some(view) = prior(db, who, request, &digest).await? {
        return Ok(view);
    }
    withdraw(db, who, id).await?;
    save(db, who, request, &digest, id).await
}
pub(super) async fn withdraw(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
) -> Result<Value> {
    owner_view(db, who, id).await?;
    sqlx::query(
        "UPDATE personal_computer_grants SET revoked=unixepoch() WHERE id=? AND revoked IS NULL",
    )
    .bind(id)
    .execute(&mut *db)
    .await?;
    owner_view(db, who, id).await
}
