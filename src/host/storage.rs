//! What a plugin keeps for itself between calls, as upstream's `PluginStateRepository`: a value under a namespace and
//! a key, replaced only over the version that was read. A value written during somebody's call may be that person's,
//! and then only they, under any name they have come to have, replace it.
use crate::{Result, host::personal::credentials};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// All of one plugin's values together, as their JSON is written.
const CAPACITY: i64 = 10 * 1024 * 1024;

/// Who a call to a plugin is made for, while it runs.
pub(super) struct Caller {
    pub root: String,
    pub space: Option<String>,
}

pub(super) async fn caller(
    db: &mut SqliteConnection,
    (plugin, generation): (&str, &str),
    handle: &str,
) -> Result<Caller> {
    let row = sqlx::query(
        "SELECT x.id,x.original_actor,r.id AS root,s.id AS space FROM host_calls c JOIN executions x ON x.id=c.execution
         JOIN persons p ON p.id=x.original_actor AND p.enabled
         JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         LEFT JOIN events e ON e.id=x.source LEFT JOIN entries d ON d.id=e.entry_id AND d.scope='group'
         LEFT JOIN contact_spaces s ON s.space_key=d.space OR s.id=lower(d.space)
         WHERE c.handle=? AND c.plugin=? AND c.generation=? AND c.state='dispatched'
           AND c.method IN('command.invoke','tool.call')",
    )
    .bind(handle)
    .bind(plugin)
    .bind(generation)
    .fetch_optional(&mut *db)
    .await?
    .ok_or("forbidden")?;
    let (execution, actor): (String, String) = (row.try_get("id")?, row.try_get("original_actor")?);
    crate::runtime::effects::authorize(db, &execution, &actor, true).await?;
    Ok(Caller {
        root: row.try_get("root")?,
        space: row.try_get("space")?,
    })
}

fn name<'a>(args: &'a Value, field: &str) -> Result<&'a str> {
    let name = args[field].as_str().unwrap_or("").trim();
    if name.is_empty() {
        return Err("validation_error".into());
    }
    Ok(name)
}

/// A value with whose it is: the person it was written for, and who they are now.
fn item(row: &sqlx::sqlite::SqliteRow) -> Result<Value> {
    let value: Value = serde_json::from_str(row.try_get("value")?)?;
    Ok(
        json!({"key":row.try_get::<String,_>("key")?,"value":value,"version":row.try_get::<i64,_>("version")?,
        "person":row.try_get::<Option<String>,_>("person")?,"current_person":row.try_get::<Option<String>,_>("root")?}),
    )
}

pub(super) async fn callback(
    db: &mut SqliteConnection,
    instance: (&str, &str),
    method: &str,
    args: &Value,
) -> Result<Value> {
    let (plugin, namespace) = (instance.0, name(args, "namespace")?);
    match method {
        "storage.get" => {
            let row = sqlx::query(
                "SELECT s.*,coalesce(p.current_root,p.id) AS root FROM plugin_state s LEFT JOIN persons p ON p.id=s.person
                 WHERE s.plugin=? AND s.namespace=? AND s.key=?",
            )
            .bind(plugin)
            .bind(namespace)
            .bind(name(args, "key")?)
            .fetch_optional(db)
            .await?;
            Ok(json!({"item":row.as_ref().map(item).transpose()?}))
        }
        "storage.list" => {
            let rows = sqlx::query(
                "SELECT s.*,coalesce(p.current_root,p.id) AS root FROM plugin_state s LEFT JOIN persons p ON p.id=s.person
                 WHERE s.plugin=? AND s.namespace=? AND s.key>? ORDER BY s.key LIMIT 100",
            )
            .bind(plugin)
            .bind(namespace)
            .bind(args["after"].as_str().unwrap_or(""))
            .fetch_all(db)
            .await?;
            Ok(json!({"items":rows.iter().map(item).collect::<Result<Vec<_>>>()?}))
        }
        "storage.compare_and_set" => replace(db, instance, namespace, args).await,
        _ => {
            let deleted = sqlx::query(
                "DELETE FROM plugin_state WHERE plugin=?1 AND namespace=?2 AND key=?3 AND (?4 IS NULL OR version=?4)",
            )
            .bind(plugin)
            .bind(namespace)
            .bind(name(args, "key")?)
            .bind(args["expected_version"].as_i64())
            .execute(db)
            .await?
            .rows_affected();
            Ok(json!({"deleted":deleted>0}))
        }
    }
}

async fn replace(
    db: &mut SqliteConnection,
    instance: (&str, &str),
    namespace: &str,
    args: &Value,
) -> Result<Value> {
    let (plugin, key) = (instance.0, name(args, "key")?);
    let expected = args["expected_version"]
        .as_i64()
        .ok_or("validation_error")?;
    let owner = match args["handle"].as_str() {
        Some(handle) => Some(caller(db, instance, handle).await?.root),
        None => None,
    };
    let row: Option<(i64, i64, Option<String>)> = sqlx::query_as(
        "SELECT s.version,length(CAST(s.value AS BLOB)),coalesce(p.current_root,p.id) FROM plugin_state s
         LEFT JOIN persons p ON p.id=s.person WHERE s.plugin=? AND s.namespace=? AND s.key=?",
    )
    .bind(plugin)
    .bind(namespace)
    .bind(key)
    .fetch_optional(&mut *db)
    .await?;
    let (version, size, person) = row.unwrap_or((0, 0, None));
    let refused = |reason: &str| Ok(json!({"refused":reason,"version":version}));
    if expected > 0 && version > 0 && person != owner {
        return refused("owner_mismatch");
    }
    if version != expected {
        return refused("version_conflict");
    }
    let value = args["value"].to_string();
    let used: i64 = sqlx::query_scalar(
        "SELECT coalesce(sum(length(CAST(value AS BLOB))),0) FROM plugin_state WHERE plugin=?",
    )
    .bind(plugin)
    .fetch_one(&mut *db)
    .await?;
    if used - size + i64::try_from(value.len())? > CAPACITY {
        return refused("capacity_exceeded");
    }
    let next: i64 = sqlx::query_scalar(
        "INSERT INTO plugin_state(plugin,namespace,key,value,version,person,updated) VALUES(?,?,?,?,1,?,?)
         ON CONFLICT(plugin,namespace,key) DO UPDATE SET value=excluded.value,version=version+1,updated=excluded.updated
         RETURNING version",
    )
    .bind(plugin)
    .bind(namespace)
    .bind(key)
    .bind(value)
    .bind(owner)
    .bind(credentials::now()?)
    .fetch_one(db)
    .await?;
    Ok(json!({"refused":null,"version":next}))
}
