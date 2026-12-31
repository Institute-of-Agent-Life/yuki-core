//! What is left of a save that did not come to its end.
//!
//! A save is prepared, then its files are replaced one after the other. An Admin client that lost its answer
//! sends the same request again and finishes it. A chat message is not sent again: its edit is finished when a
//! file was already replaced, and dropped when none was.
use super::{Kind, Record, Service, files, finish, key, read_record, store_record};
use crate::{Result, operator::config::Actor};
use serde_json::{Value, json};
use sqlx::{Connection, SqliteConnection};
use std::path::Path;

const ACTIVE: &str = "SELECT value FROM core_meta WHERE key='model-profile-active-operation'";

/// Marks a chat edit as under way in this process, however it ends.
pub(super) struct Live<'a>(&'a Service, String);
impl<'a> Live<'a> {
    pub(super) fn of(service: &'a Service, id: &str) -> Result<Self> {
        let mut live = service
            .live
            .lock()
            .map_err(|_| "configuration_unavailable")?;
        live.insert(id.to_owned());
        Ok(Self(service, id.to_owned()))
    }
}
impl Drop for Live<'_> {
    fn drop(&mut self) {
        if let Ok(mut live) = self.0.live.lock() {
            live.remove(&self.1);
        }
    }
}

async fn active(db: &mut SqliteConnection) -> Result<Option<(String, Record)>> {
    let Some(key) = sqlx::query_scalar::<_, String>(ACTIVE)
        .fetch_optional(&mut *db)
        .await?
    else {
        return Ok(None);
    };
    Ok(read_record(db, &key).await?.map(|record| (key, record)))
}

/// End the open chat edit when nothing in this process is making it.
pub(super) async fn abandoned(db: &mut SqliteConnection, service: &Service) -> Result<()> {
    let Some((_, record)) = active(db).await? else {
        return Ok(());
    };
    let Some(chat) = &record.chat else {
        return Ok(());
    };
    let live = service
        .live
        .lock()
        .map_err(|_| "configuration_unavailable")?
        .contains(&chat.request);
    if live {
        return Ok(());
    }
    let request = chat.request.clone();
    left(db, service, &request).await
}

/// End the chat edit of one request, if it is still open.
pub(super) async fn left(db: &mut SqliteConnection, service: &Service, id: &str) -> Result<()> {
    let Some((name, record)) = active(db).await? else {
        return Ok(());
    };
    if record.chat.as_ref().is_none_or(|chat| chat.request != id) {
        return Ok(());
    }
    let plan = record.plan.as_ref().ok_or("state_mismatch")?;
    let digest = |name: &str| -> Result<Option<String>> {
        Ok(service.root.snapshot_optional(name)?.map(|s| s.digest))
    };
    let parts = [
        (
            digest(files::SECRET_FILE)?,
            &plan.before_secrets,
            plan.secrets.as_ref(),
        ),
        (
            digest(&service.filename)?,
            &plan.before_configuration,
            Some(&plan.configuration),
        ),
    ];
    let known = parts
        .iter()
        .all(|(now, before, after)| now == *before || now.as_ref() == *after);
    let begun = parts
        .iter()
        .any(|(now, before, after)| now != *before && now.as_ref() == *after);
    let actor = Actor {
        namespace: record.actor.clone(),
        source_person: record.source_person.clone(),
    };
    if known && begun {
        finish(db, service, &actor, &name, id, record).await?;
        return Ok(());
    }
    // Nothing of it is in place, or somebody wrote the files by hand since: they stay as they are.
    files::discard(&service.root, &name)?;
    crate::operator::domain::model_dropped(db, &actor, Kind::Edit.method(), id).await?;
    sqlx::query("DELETE FROM core_meta WHERE key IN(?,'model-profile-active-operation')")
        .bind(&name)
        .execute(db)
        .await?;
    Ok(())
}

/// Version 1 kept the bytes of an open save, the secret file among them, in its record.
async fn scrub(db: &mut SqliteConnection, service: &Service) -> Result<bool> {
    let old: Vec<(String, String)> = sqlx::query_as(
        "SELECT key,value FROM core_meta WHERE key LIKE 'model-profile-operation:%'
         AND json_type(value,'$.plan.configuration')='array'",
    )
    .fetch_all(&mut *db)
    .await?;
    if old.is_empty() {
        return Ok(false);
    }
    let open: Option<String> = sqlx::query_scalar(ACTIVE).fetch_optional(&mut *db).await?;
    // The pages the old text stood on are overwritten, not only released.
    let secure: i64 = sqlx::query_scalar("PRAGMA secure_delete")
        .fetch_one(&mut *db)
        .await?;
    sqlx::query("PRAGMA secure_delete=ON")
        .fetch_all(&mut *db)
        .await?;
    for (name, value) in old {
        let mut value: Value = serde_json::from_str(&value)?;
        let plan = value["plan"].take();
        let bytes = |field: &str| -> Result<Option<Vec<u8>>> {
            Ok(serde_json::from_value(plan[field].clone())?)
        };
        let prepared = files::Prepared {
            before_configuration: serde_json::from_value(plan["before_configuration"].clone())?,
            before_secrets: serde_json::from_value(plan["before_secrets"].clone())?,
            configuration: bytes("configuration")?.ok_or("state_mismatch")?,
            secrets: bytes("secrets")?,
            revision: plan["revision"].as_u64().ok_or("state_mismatch")?,
        };
        if open.as_ref() == Some(&name) {
            prepared.stage(&service.root, &name)?;
        }
        value["plan"] = serde_json::to_value(prepared.plan())?;
        value["version"] = json!(2);
        let record: Record = serde_json::from_value(value)?;
        store_record(db, &name, &record).await?;
    }
    sqlx::query(if secure == 0 {
        "PRAGMA secure_delete=OFF"
    } else {
        "PRAGMA secure_delete=ON"
    })
    .fetch_all(db)
    .await?;
    Ok(true)
}

/// Remove the staged files of saves that are not open.
fn sweep(service: &Service, open: Option<&str>) -> Result<()> {
    let keep = open.map(files::staged).unwrap_or_default();
    let directory = Path::new(&service.target).parent();
    for entry in std::fs::read_dir(directory.ok_or("configuration_unavailable")?)? {
        let name = entry?.file_name();
        let Some(name) = name.to_str() else { continue };
        if name.starts_with(".profile-")
            && name.ends_with(".tmp")
            && !keep.iter().any(|k| k == name)
        {
            service.root.unlink(name)?;
        }
    }
    Ok(())
}

pub(super) async fn start(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    if !service.root.writable()? {
        return Ok(json!({"scrubbed":false}));
    }
    let scrubbed = scrub(db, service).await?;
    abandoned(db, service).await?;
    let open: Option<String> = sqlx::query_scalar(ACTIVE).fetch_optional(db).await?;
    sweep(service, open.as_deref())?;
    Ok(json!({"scrubbed":scrubbed}))
}

/// The log still has the pages as they were until it is written back and cut.
pub(super) async fn truncate(data: &Path) -> Result<()> {
    let options = sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
    let mut conn = SqliteConnection::connect_with(&options).await?;
    let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
        .fetch_one(&mut conn)
        .await?;
    conn.close().await?;
    if busy != 0 {
        return Err("the model configuration record could not be cleared from the log".into());
    }
    Ok(())
}
