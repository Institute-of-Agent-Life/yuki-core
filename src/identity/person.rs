use crate::{
    Result,
    store::{Mutation, Store},
};
use clap::Subcommand;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, SqlitePool};

/// Commands on the protected local operator channel. A device ID is never a bearer credential.
#[derive(Subcommand, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Create {
        id: String,
        #[arg(long, default_value = "")]
        name: String,
    },
    Get {
        id: String,
    },
    Merge {
        from: String,
        into: String,
    },
    SetEnabled {
        id: String,
        #[arg(action = clap::ArgAction::Set)]
        enabled: bool,
    },
    SetAdmin {
        id: String,
        #[arg(action = clap::ArgAction::Set)]
        admin: bool,
    },
    BindDevice {
        device: String,
        original: String,
    },
    CheckDevice {
        device: String,
    },
}

pub enum Change {
    Rename(String, String),
    Create(String, String),
    /// A person for an account that is nobody's now, from its first message since.
    Meet {
        account: String,
        name: String,
        at: i64,
    },
    Merge(String, String),
    Enable(String, bool),
    Admin(String, bool),
    BindDevice(String, String),
}

pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    let change = match action {
        Action::Get { id } => return view(store.readers(), &id).await,
        Action::CheckDevice { device } => return device_principal(store.readers(), &device).await,
        Action::Create { id, name } => Change::Create(id, name),
        Action::Merge { from, into } => Change::Merge(from, into),
        Action::SetEnabled { id, enabled } => Change::Enable(id, enabled),
        Action::SetAdmin { id, admin } => Change::Admin(id, admin),
        Action::BindDevice { device, original } => Change::BindDevice(device, original),
    };
    let merged = matches!(change, Change::Merge(..));
    let result = store.write(Mutation::Person(change)).await?;
    if merged {
        crate::settings::stored::reread(store).await?;
    }
    Ok(result)
}

async fn view(pool: &SqlitePool, id: &str) -> Result<Value> {
    let row = sqlx::query(
        "SELECT p.id, p.name, p.enabled, p.revision, r.id AS root, r.enabled AS root_enabled, (p.id=r.id AND p.admin) AS admin,
        (SELECT json_group_array(id) FROM
          (SELECT id FROM persons WHERE id = r.id OR current_root = r.id ORDER BY id)) AS family
        FROM persons p JOIN persons r ON r.id = coalesce(p.current_root,p.id) WHERE p.id = ?")
        .bind(id).fetch_one(pool).await?;
    Ok(
        json!({"original":id,"root":row.try_get::<String,_>("root")?,
        "name":row.try_get::<String,_>("name")?, "enabled":row.try_get::<bool,_>("enabled")?,
        "revision":row.try_get::<i64,_>("revision")?, "root_enabled":row.try_get::<bool,_>("root_enabled")?,
        "admin":row.try_get::<bool,_>("admin")? && row.try_get::<bool,_>("enabled")? && row.try_get::<bool,_>("root_enabled")?,
        "family":serde_json::from_str::<Vec<String>>(row.try_get("family")?)?}),
    )
}

/// Resolve the authenticated device's stored origin at execution time, including both enable flags.
async fn device_principal(pool: &SqlitePool, device: &str) -> Result<Value> {
    let row = sqlx::query(
        "SELECT p.id AS original,r.id AS root,p.enabled AND r.enabled AS allowed,(p.id=r.id AND p.admin) AS admin
        FROM device_origins d JOIN persons p ON p.id=d.original_person
        JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE d.device_id=?",
    )
    .bind(device)
    .fetch_one(pool)
    .await?;
    if !row.try_get::<bool, _>("allowed")? {
        return Err("device original person or current root disabled".into());
    }
    Ok(
        json!({"original":row.try_get::<String,_>("original")?, "root":row.try_get::<String,_>("root")?,
              "admin":row.try_get::<bool,_>("admin")?}),
    )
}

/// Whether an account is somebody's, or was still when this was said. After the last known end of what it was,
/// whoever speaks from it is somebody new and never the person it belonged to. An end nobody knows leaves it open.
pub(crate) async fn held(conn: &mut SqliteConnection, account: &str, at: i64) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=? AND (status<>'ended' OR end_unproven OR ended_at>?))",
    )
    .bind(account)
    .bind(at)
    .fetch_one(conn)
    .await?)
}

/// What an account was called when it spoke. The account goes by its latest name; a person keeps the first one
/// anybody or any message gave them.
pub(crate) async fn observe(conn: &mut SqliteConnection, stage: &str, raw: &str) -> Result<()> {
    let name = crate::ingress::space_name::clean(raw);
    if name.is_empty() {
        return Ok(());
    }
    let known: Option<(String, i64)> = sqlx::query_as(
        "SELECT display_name,revision FROM assignments WHERE id=? AND kind='person' AND status<>'ended'",
    )
    .bind(stage)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((before, revision)) = known else {
        return Ok(());
    };
    if before != name {
        // The name is the account's: it is no change of the binding, whose revision stays.
        sqlx::query("UPDATE assignments SET display_name=? WHERE id=?")
            .bind(&name)
            .bind(stage)
            .execute(&mut *conn)
            .await?;
        sqlx::query("UPDATE assignments SET revision=? WHERE id=?")
            .bind(revision)
            .bind(stage)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query(
        "UPDATE persons SET name=?,revision=revision+1 WHERE name='' AND enabled AND id=(
          SELECT coalesce(p.current_root,p.id) FROM assignments a JOIN persons p ON p.id=a.original_person WHERE a.id=?)",
    )
    .bind(&name)
    .bind(stage)
    .execute(conn)
    .await?;
    Ok(())
}

async fn root(conn: &mut SqliteConnection, id: &str) -> Result<String> {
    Ok(
        sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
            .bind(id)
            .fetch_one(conn)
            .await?,
    )
}

pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Rename(id, name) => {
            let name = name.trim();
            if name.chars().count() > 128 {
                return Err("person name exceeds 128 characters".into());
            }
            sqlx::query("INSERT OR IGNORE INTO person_names SELECT id,name FROM persons WHERE id=? AND name<>'' AND name<>?")
                .bind(id).bind(name).execute(&mut *conn).await?;
            let revision: i64 = sqlx::query_scalar("UPDATE persons SET name=?,revision=revision+(name<>?) WHERE id=? RETURNING revision")
                .bind(name).bind(name).bind(id).fetch_one(conn).await?;
            Ok(json!({"original":id,"name":name,"revision":revision}))
        }
        Change::Create(id, name) => {
            if name.chars().count() > 128 {
                return Err("person name exceeds 128 characters".into());
            }
            sqlx::query("INSERT INTO persons(id,name) VALUES(?,?)")
                .bind(id)
                .bind(name)
                .execute(conn)
                .await?;
            Ok(json!({"original":id,"root":id}))
        }
        Change::Meet { account, name, at } => {
            if held(conn, account, *at).await? {
                return Ok(Value::Null);
            }
            let id = super::new_id(conn).await?;
            sqlx::query("INSERT INTO persons(id,name) VALUES(?,?)")
                .bind(&id)
                .bind(name)
                .execute(&mut *conn)
                .await?;
            super::assignment::insert(conn, account, &Some(id), None, *at, None).await
        }
        Change::Merge(from, into) => {
            let source = root(conn, from).await?;
            let target = root(conn, into).await?;
            if source != target {
                // Superuser authority belongs to its original principal, never to a merge target. A merged
                // person's own mark stays as it was and gives nothing: only a current person is a superuser.
                let lost: bool = sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM persons s JOIN persons t ON t.id=?2
                    WHERE s.id=?1 AND s.admin AND NOT t.admin)",
                )
                .bind(&source)
                .bind(&target)
                .fetch_one(&mut *conn)
                .await?;
                if lost {
                    return Err("superuser_merge_direction".into());
                }
                let mut dropped = crate::settings::stored::merge(conn, &source, &target).await?;
                dropped.extend(crate::host::configuration::merge(conn, &source, &target).await?);
                if !dropped.is_empty() {
                    // The one trace of values that the other person's own replaced, until either is forgotten.
                    let id = super::new_id(conn).await?;
                    crate::operator::domain::put(
                        conn,
                        &format!("person-merge:{id}"),
                        &json!({"person_id":source,"to_person":target,"discarded_configurations":dropped}),
                    )
                    .await?;
                }
                crate::runtime::main::watchdog::merge(conn, &source, &target).await?;
                // The name a merged person had still finds them.
                sqlx::query(
                    "INSERT OR IGNORE INTO person_names SELECT id,name FROM persons WHERE id=? AND name<>''",
                )
                .bind(&source)
                .execute(&mut *conn)
                .await?;
                sqlx::query(
                    "UPDATE persons SET
                    name=CASE WHEN name='' THEN (SELECT name FROM persons WHERE id=?) ELSE name END,
                    revision=revision+1 WHERE id=?",
                )
                .bind(&source)
                .bind(&target)
                .execute(&mut *conn)
                .await?;
                sqlx::query(
                    "UPDATE persons SET current_root=?, revision=revision+1
                    WHERE id=? OR current_root=?",
                )
                .bind(&target)
                .bind(&source)
                .bind(&source)
                .execute(conn)
                .await?;
            }
            Ok(json!({"original":from,"root":target,"changed":source!=target}))
        }
        Change::Enable(id, enabled) => {
            let revision: i64 = sqlx::query_scalar(
                "UPDATE persons SET enabled=?,revision=revision+(enabled<>?)
                WHERE id=? RETURNING revision",
            )
            .bind(enabled)
            .bind(enabled)
            .bind(id)
            .fetch_one(conn)
            .await?;
            Ok(json!({"original":id,"enabled":enabled,"revision":revision}))
        }
        Change::Admin(id, admin) => {
            let target = root(conn, id).await?;
            if target != *id {
                return Err("admin requires the original root".into());
            }
            sqlx::query("UPDATE persons SET admin=?,revision=revision+(admin<>?) WHERE id=?")
                .bind(admin)
                .bind(admin)
                .bind(&target)
                .execute(conn)
                .await?;
            Ok(json!({"original":id,"root":target,"admin":admin}))
        }
        Change::BindDevice(device, original) => {
            sqlx::query(
                "INSERT INTO device_origins(device_id,original_person) VALUES(?,?)
                ON CONFLICT(device_id) DO NOTHING",
            )
            .bind(device)
            .bind(original)
            .execute(&mut *conn)
            .await?;
            let owner: String =
                sqlx::query_scalar("SELECT original_person FROM device_origins WHERE device_id=?")
                    .bind(device)
                    .fetch_one(conn)
                    .await?;
            if owner != *original {
                return Err("device already bound to another original person".into());
            }
            Ok(json!({"device":device,"original":original}))
        }
    }
}
