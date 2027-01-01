//! A person's own devices, sharing and client route, managed from a chat command.
//!
//! The command's row in chat_commands makes each of these run once, with the reply in the same
//! transaction, so none of them needs a device's own receipt.
use super::{
    credentials::{self, Principal, Purpose},
    devices_api, grants, profile_api, sharing_api, updates,
};
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(crate) struct Sender<'a> {
    pub actor: &'a str,
    pub root: &'a str,
    pub admin: bool,
    pub entry: &'a str,
    /// The command's stable request ID.
    pub request: &'a str,
}

async fn principal(
    db: &mut SqliteConnection,
    from: &Sender<'_>,
    person: &str,
) -> Result<Principal> {
    let root = if person.is_empty() {
        from.root.to_owned()
    } else {
        let root: String =
            sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
                .bind(person)
                .fetch_optional(db)
                .await?
                .ok_or("not_found")?;
        if root != from.root && !from.admin {
            return Err("forbidden".into());
        }
        root
    };
    Ok(Principal {
        // A chat sender holds no device; nothing here may read one.
        device: String::new(),
        owner: from.actor.into(),
        request_person: from.actor.into(),
        thread: None,
        root,
        admin: from.admin,
        entry: Some(from.entry.into()),
        live: true,
    })
}

/// `get_tasks(agents=…)`: the person's own computers with what runs on each, and what others granted them.
pub(crate) async fn agents(
    db: &mut SqliteConnection,
    person: &str,
    device: Option<&str>,
) -> Result<Value> {
    let root: String = sqlx::query_scalar(
        "SELECT r.id FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         WHERE p.id=? AND p.enabled AND r.enabled",
    )
    .bind(person)
    .fetch_optional(&mut *db)
    .await?
    .ok_or("forbidden")?;
    let mut catalog = devices_api::owned(db, &root).await?;
    for field in ["min_connector_protocol", "connector_protocol"] {
        catalog
            .as_object_mut()
            .ok_or("state_mismatch")?
            .remove(field);
    }
    if let Some(device) = device {
        for (list, key) in [("devices", "id"), ("instances", "device_id")] {
            if let Some(items) = catalog[list].as_array_mut() {
                items.retain(|item| item[key] == device);
            }
        }
        if catalog["devices"].as_array().is_none_or(Vec::is_empty) {
            return Err("not_found".into());
        }
    }
    let running: Vec<(String, String, String, String, String)> = sqlx::query_as(
        "SELECT d.device,d.work,d.agent,d.relationship,d.state FROM work_delegations d
         JOIN work_nodes w ON w.id=d.work JOIN persons p ON p.id=w.principal
         WHERE coalesce(p.current_root,p.id)=? AND d.state NOT IN('completed','failed','cancelled','released')
         ORDER BY d.created,d.work",
    )
    .bind(&root)
    .fetch_all(&mut *db)
    .await?;
    for item in catalog["devices"].as_array_mut().into_iter().flatten() {
        item["records"] = running
            .iter()
            .filter(|(on, ..)| item["id"] == *on)
            .map(|(_, id, agent, relationship, state)| {
                json!({"id":id,"agent":agent,"relationship":relationship,"state":state})
            })
            .collect();
    }
    if device.is_none() {
        let from = Sender {
            actor: person,
            root: &root,
            admin: false,
            entry: "",
            request: "",
        };
        let who = principal(db, &from, "").await?;
        catalog["shared"] = sharing_api::overview(db, &who).await?["received"].take();
        catalog["shared_computers"] = grants::overview(db, &who).await?["received"].take();
    }
    Ok(catalog)
}

/// The first two words and the rest of `<ID> <Person ID> <名称>`.
fn three(rest: &str) -> Result<(&str, &str, &str)> {
    let (id, rest) = rest
        .split_once(char::is_whitespace)
        .ok_or("validation_error")?;
    let (person, label) = rest
        .trim()
        .split_once(char::is_whitespace)
        .ok_or("validation_error")?;
    let label = label.trim();
    if label.is_empty() || label.chars().count() > 128 {
        return Err("validation_error".into());
    }
    Ok((id, person, label))
}

async fn devices(db: &mut SqliteConnection, who: &Principal) -> Result<Value> {
    let rows = sqlx::query(
        "SELECT d.id,d.label,d.purpose,d.created,d.revoked FROM personal_devices d
         JOIN device_origins o ON o.device_id=d.id JOIN persons p ON p.id=o.original_person
         WHERE coalesce(p.current_root,p.id)=? ORDER BY d.created,d.id LIMIT 100",
    )
    .bind(&who.root)
    .fetch_all(db)
    .await?;
    let items = rows
        .iter()
        .map(|row| {
            Ok(json!({"id":row.try_get::<String,_>("id")?,"label":row.try_get::<String,_>("label")?,
                "purpose":row.try_get::<String,_>("purpose")?,"created_at":credentials::stamp(row.try_get("created")?)?,
                "revoked":row.try_get::<Option<i64>,_>("revoked")?.is_some()}))
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(json!({"items":items}))
}

pub(crate) async fn run(
    db: &mut SqliteConnection,
    from: &Sender<'_>,
    title: &str,
    rest: &str,
) -> Result<Value> {
    let rest = rest.trim();
    let mut words = rest.split_whitespace();
    let (first, second) = (words.next().unwrap_or(""), words.next().unwrap_or(""));
    // Only these may name another person, and only for an administrator.
    let named = match title {
        "device list" | "route show" => first,
        "route set" => second,
        _ => "",
    };
    let who = principal(db, from, named).await?;
    match title {
        "device list" => devices(db, &who).await,
        "device revoke" => {
            let owner = (!who.admin).then_some(who.root.as_str());
            credentials::revoke(db, first, owner).await
        }
        "route show" => profile_api::route(db, &who).await,
        "route set" => {
            let entry = profile_api::destination(db, &who, first, None).await?;
            profile_api::select(db, &who, &entry).await?;
            profile_api::route(db, &who).await
        }
        "share list" => sharing_api::overview(db, &who).await,
        "share grant" => {
            let (instance, person, label) = three(rest)?;
            let body = json!({"instance_id":instance,"grantee_person_id":person,"label":label});
            sharing_api::publish(db, &who, &body).await
        }
        "share revoke" => sharing_api::revoke(db, &who, first, from.request, false).await,
        "share stop" => {
            let operation = (!second.is_empty()).then_some(second);
            let stopped = sharing_api::stop(db, &who, first, operation, from.request).await?;
            Ok(json!({"stopped":stopped}))
        }
        "computer list" => grants::overview(db, &who).await,
        "computer grant" => {
            let (device, person, label) = three(rest)?;
            credentials::uuid(device)?;
            credentials::uuid(person)?;
            let id = grants::grant(db, &who, device, person, label).await?;
            Ok(json!({"id":id,"label":label,"access":"receive_files"}))
        }
        "computer revoke" => {
            credentials::uuid(first)?;
            grants::withdraw(db, &who, first).await
        }
        "agent" => {
            let mut all = sharing_api::overview(db, &who).await?;
            let mut own = all["instances"].take();
            if let Some(items) = own.as_array_mut()
                && !rest.is_empty()
            {
                let wanted = rest.to_lowercase();
                items.retain(|item| {
                    [&item["label"], &item["device"]["label"]].iter().any(|v| {
                        v.as_str()
                            .is_some_and(|v| v.to_lowercase().contains(&wanted))
                    })
                });
            }
            Ok(json!({"own":own,"received":all["received"]}))
        }
        "update inventory" => updates::inventory(db, from.actor).await,
        "update apply" => {
            if first.is_empty() {
                return Err("validation_error".into());
            }
            // One offer has the command's own request; more would need an ID each.
            if !second.is_empty() {
                return Err("validation_error".into());
            }
            updates::approve(db, from.actor, from.request, first, 600).await
        }
        "update status" => {
            let rows = sqlx::query(
                "SELECT o.id,o.status,o.detail,o.updated FROM installation_operations o JOIN persons p ON p.id=o.person
                 WHERE coalesce(p.current_root,p.id)=?1 AND (?2='' OR o.id=?2) ORDER BY o.updated DESC,o.id LIMIT 20",
            )
            .bind(&who.root)
            .bind(first)
            .fetch_all(db)
            .await?;
            let items = rows
                .iter()
                .map(|row| {
                    Ok(json!({"operation_id":row.try_get::<String,_>("id")?,"status":row.try_get::<String,_>("status")?,
                        "detail":row.try_get::<String,_>("detail")?,"updated_at":credentials::stamp(row.try_get("updated")?)?}))
                })
                .collect::<Result<Vec<_>>>()?;
            Ok(json!({"operations":items}))
        }
        _ => Err("operation_unavailable".into()),
    }
}

/// A one-time code that pairs a client with the sender, for the binding the command came from.
pub(crate) async fn link(db: &mut SqliteConnection, from: &Sender<'_>) -> Result<String> {
    let binding: String = sqlx::query_scalar("SELECT actor_stage FROM entries WHERE id=?")
        .bind(from.entry)
        .fetch_one(&mut *db)
        .await?;
    let issued = credentials::issue_with_scope(
        db,
        "chat",
        from.actor,
        from.request,
        Purpose::Chat,
        Some(&binding),
        Some(from.entry),
    )
    .await?;
    Ok(issued["code"].as_str().ok_or("state_mismatch")?.to_owned())
}

/// A code the sender got elsewhere, by its digest: whoever it was issued for and the sender are one person from now on.
pub(crate) async fn claim(
    db: &mut SqliteConnection,
    from: &Sender<'_>,
    code: &str,
) -> Result<bool> {
    credentials::claim(db, code, from.actor).await
}
