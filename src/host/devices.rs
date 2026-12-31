//! A built-in that names a personal computer reaches it only for the person who paired it. The
//! requester's ownership is proven before dispatch, and again when the Manager is handed the call
//! and when its answer would be shown.
use crate::Result;
use serde_json::Value;
use sqlx::SqliteConnection;

/// Whose computers a Manager call may reach.
pub(crate) enum Devices {
    /// The call names no computer.
    None,
    /// Every named computer is a live connector device of this person, the requester's root.
    Owned(String),
    /// A named computer is unknown, revoked or someone else's. A SELF turn owns none.
    Refused,
}

/// The source and destination computers a Manager call names.
fn named(args: &Value) -> Vec<&str> {
    ["device_id", "to_device"]
        .into_iter()
        .filter_map(|k| args.get(k).and_then(Value::as_str))
        .collect()
}

pub(crate) async fn owner(
    conn: &mut SqliteConnection,
    exec: &str,
    args: &Value,
) -> Result<Devices> {
    let devices = named(args);
    if devices.is_empty() {
        return Ok(Devices::None);
    }
    let requester = crate::runtime::acting::person(conn, exec).await?;
    let Some(crate::runtime::acting::Person { root, .. }) = requester else {
        return Ok(Devices::Refused);
    };
    for device in devices {
        let owned: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM personal_devices d JOIN device_origins a ON a.device_id=d.id JOIN persons p ON p.id=a.original_person AND p.enabled JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled WHERE d.id=? AND d.purpose='connector' AND d.revoked IS NULL AND root.id=?)")
            .bind(device)
            .bind(&root)
            .fetch_one(&mut *conn)
            .await?;
        if !owned {
            return Ok(Devices::Refused);
        }
    }
    Ok(Devices::Owned(root))
}

/// Whether the person the run acts for is an administrator.
pub(crate) async fn administrator(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(crate::runtime::acting::person(conn, exec)
        .await?
        .is_some_and(|person| person.admin))
}

/// At the actual read or write: every computer the stored call names is still the requester's,
/// and the requester is the principal the Manager was told.
pub(crate) async fn recheck(conn: &mut SqliteConnection, exec: &str, args: &Value) -> Result<()> {
    match owner(conn, exec, args).await? {
        Devices::None => Ok(()),
        Devices::Owned(person) if args["principal"].as_str() == Some(person.as_str()) => Ok(()),
        _ => Err("device_not_authorized".into()),
    }
}
