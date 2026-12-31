pub(crate) mod confirmation;
pub(crate) mod forget;
pub(crate) mod mentions;
mod owner_erasure;
pub(crate) mod secrets;
pub mod source;
use crate::{
    Result,
    store::{Mutation, Store},
};
use clap::Subcommand;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

#[derive(Subcommand, Serialize, Deserialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Owner {
        id: String,
        #[arg(action=clap::ArgAction::Set)]
        enabled: bool,
    },
    Acquire {
        owner: String,
        item: String,
        source: i64,
    },
    Read {
        owner: String,
        item: String,
        source: i64,
    },
    Forget {
        key: String,
        person: String,
    },
    ForgetStatus {
        key: String,
    },
    /// Clear forgotten people's command secrets now, and say where the file is.
    CommandSecrets,
    /// Store one person's command secret. Give the value only through --arguments-stdin.
    StoreSecret {
        person: String,
        name: String,
        value: String,
    },
    /// Stop waiting for an earlier command secrets file that no longer exists.
    SecretPlaceGone {
        path: String,
    },
    Erase {
        key: String,
        person: String,
        sources: String,
    },
    Pending {
        owner: String,
    },
    Ack {
        owner: String,
        key: String,
        watermark: i64,
        proof: String,
    },
}

pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    match action {
        Action::Read {
            owner,
            item,
            source,
        } => {
            let mut tx = store.readers().begin().await?;
            source::read(&mut tx, &owner, &item, source).await
        }
        Action::ForgetStatus { key } => {
            let mut tx = store.readers().begin().await?;
            forget::status(&mut tx, &key).await
        }
        Action::Pending { owner } => {
            let mut tx = store.readers().begin().await?;
            owner_erasure::pending(&mut tx, &owner).await
        }
        Action::CommandSecrets => secrets::check(store).await,
        Action::StoreSecret {
            person,
            name,
            value,
        } => secrets::save(store, &person, &name, &value).await,
        Action::SecretPlaceGone { path } => secrets::gone(store, &path).await,
        Action::Forget { key, person } => {
            let asked = key.clone();
            store
                .write(Mutation::Privacy(Action::Forget { key, person }))
                .await?;
            // Until this succeeds the status says so, and the Host keeps trying.
            let _ = secrets::clear(store).await;
            let mut tx = store.readers().begin().await?;
            forget::status(&mut tx, &asked).await
        }
        update => store.write(Mutation::Privacy(update)).await,
    }
}

/// Messages and memories an upgrade took over name people who were forgotten here before: clear those names the
/// way each forget cleared the ones it found, in the order they happened. A message then stands as it would had it
/// arrived after the forget; one cleaned before, and what plugins and turns made of it since, is not touched again.
pub(crate) async fn scrub_imported(conn: &mut SqliteConnection) -> Result<()> {
    let forgets: Vec<(String, i64)> =
        sqlx::query_as("SELECT members,watermark FROM person_forgets ORDER BY watermark")
            .fetch_all(&mut *conn)
            .await?;
    let marks: Vec<i64> = forgets.iter().map(|(_, watermark)| *watermark).collect();
    let due = mentions::due(conn, &marks).await?;
    for (members, watermark) in forgets {
        mentions::scrub(conn, &members, watermark, &due[&watermark]).await?;
    }
    Ok(())
}

pub async fn apply(conn: &mut SqliteConnection, action: &Action) -> Result<Value> {
    match action {
        Action::Owner { id, enabled } => {
            sqlx::query("INSERT INTO source_owners(id,enabled) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled")
                .bind(id).bind(enabled).execute(conn).await?;
            Ok(json!({"owner":id,"enabled":enabled}))
        }
        Action::Acquire {
            owner,
            item,
            source,
        } => source::acquire(conn, owner, item, *source).await,
        Action::Forget { key, person } => forget::apply(conn, key, person).await,
        Action::Erase {
            key,
            person,
            sources,
        } => owner_erasure::erase(conn, key, person, sources).await,
        Action::Ack {
            owner,
            key,
            watermark,
            proof,
        } => owner_erasure::ack(conn, owner, key, *watermark, proof).await,
        Action::Read { .. }
        | Action::Pending { .. }
        | Action::ForgetStatus { .. }
        | Action::CommandSecrets
        | Action::StoreSecret { .. }
        | Action::SecretPlaceGone { .. } => Err("read command belongs on snapshot reader".into()),
    }
}
