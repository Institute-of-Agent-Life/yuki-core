//! What a start requires of the store its migrations produced. Only the catalog is read: an audit of
//! stored rows and their references belongs to the offline cutover, not to every process restart.
use crate::Result;
use sqlx::SqliteConnection;
use std::collections::BTreeSet;

include!(concat!(env!("OUT_DIR"), "/schema.rs"));

pub(super) async fn verify(db: &mut SqliteConnection) -> Result<()> {
    let rows: Vec<(String, String)> =
        sqlx::query_as("SELECT type,name FROM sqlite_schema WHERE type IN('table','trigger')")
            .fetch_all(db)
            .await?;
    let present: BTreeSet<(&str, &str)> = rows
        .iter()
        .map(|(kind, name)| (kind.as_str(), name.as_str()))
        .collect();
    for (kind, names, problem) in [
        ("table", TABLES, "canonical schema is incomplete"),
        ("trigger", TRIGGERS, "schema trigger is missing"),
    ] {
        if let Some(name) = names.iter().find(|name| !present.contains(&(kind, **name))) {
            return Err(format!("{problem}: {name}").into());
        }
    }
    Ok(())
}
