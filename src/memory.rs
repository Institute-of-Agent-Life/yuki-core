mod attribution;
pub(crate) mod commands;
mod distill;
pub mod embedding;
pub(crate) mod evidence;
pub mod extract;
pub mod facts;
pub(crate) mod index;
pub(crate) mod layers;
mod metadata;
pub(crate) mod preferences;
pub(crate) mod profiles;
pub(crate) mod rank;
pub(crate) mod retrieve;
pub(crate) mod scope;
pub(crate) mod search_tool;
mod temporal;
pub mod tools;
pub(crate) mod upkeep;
use crate::{
    Result,
    store::{Mutation, Store},
};
pub(crate) use commands::route;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

#[derive(clap::Subcommand, Serialize, Deserialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Distill(distill::Review),
    Retrieve(retrieve::Query),
    VectorStatus,
    PrepareReference {
        execution: String,
        actor: String,
    },
    VectorQuery {
        execution: String,
        actor: String,
        operation: String,
        text: String,
    },
    RetryMissing {},
    /// Query as the original execution. Evidence requires its own source authorization.
    Read {
        execution: String,
        actor: String,
        #[arg(long)]
        fact: Option<String>,
        #[arg(long, default_value = "")]
        cursor: String,
        #[arg(long, default_value_t = 20)]
        limit: i64,
        #[arg(long)]
        evidence: bool,
        #[arg(long)]
        admin: bool,
    },
    /// Apply one exact original operation. Supply the revision and proof returned by read.
    Edit {
        execution: String,
        actor: String,
        key: String,
        body: String,
        #[arg(long)]
        admin: bool,
    },
    /// P1 resident core sets of a group or of SELF.
    Resident {
        #[command(subcommand)]
        command: layers::Resident,
    },
    /// P2.1 episode index of a conversation audience.
    Episodes {
        #[command(subcommand)]
        command: layers::Episodes,
    },
    /// Every conversation's ID, kind and owner.
    Conversations,
    /// The text and title of facts, by their comma-separated numbers.
    Content {
        facts: String,
    },
    /// Dream run boundaries: the watermark moves only when a run finishes.
    Dream {
        #[command(subcommand)]
        command: layers::Dream,
    },
}
pub enum Change {
    Distill(Box<distill::Review>),
    Tool {
        exec: String,
        actor: String,
        op: String,
    },
    Edit {
        exec: String,
        actor: String,
        key: String,
        edit: Box<facts::Edit>,
        admin: bool,
    },
    Reported(i64, String),
    Layers(Box<layers::Change>),
}
pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    match action {
        Action::Distill(q) => {
            store
                .write(Mutation::Memory(Box::new(Change::Distill(Box::new(q)))))
                .await
        }
        Action::Retrieve(q) => retrieve::retrieve(store, &q).await,
        Action::PrepareReference { execution, actor } => {
            let mut tx = store.readers().begin().await?;
            scope::Reader::at(&mut tx, &execution, &actor, false, false).await?;
            tx.commit().await?;
            Ok(json!({"ready": embedding::open_reference(store).await?}))
        }
        Action::VectorStatus => embedding::status(store).await,
        Action::VectorQuery {
            execution,
            actor,
            operation,
            text,
        } => embedding::query(store, &execution, &actor, &operation, &text).await,
        Action::RetryMissing {} => embedding::retry_missing(store).await,
        Action::Read {
            execution,
            actor,
            fact,
            cursor,
            limit,
            evidence,
            admin,
        } => {
            let mut tx = store.readers().begin().await?;
            let reader = scope::Reader::at(&mut tx, &execution, &actor, admin, false).await?;
            facts::read(
                &mut tx,
                &reader,
                fact.as_deref(),
                &cursor,
                limit,
                evidence,
                false,
            )
            .await
        }
        Action::Resident { command } => layers::resident(store, command).await,
        Action::Episodes { command } => layers::episodes(store, command).await,
        Action::Conversations => layers::conversations(store).await,
        Action::Content { facts } => layers::fact_content(store, &facts).await,
        Action::Dream { command } => layers::dream(store, command).await,
        Action::Edit {
            execution,
            actor,
            key,
            body,
            admin,
        } => {
            let edit = serde_json::from_str(&body)?;
            store
                .write(Mutation::Memory(Box::new(Change::Edit {
                    exec: execution,
                    actor,
                    key,
                    edit,
                    admin,
                })))
                .await
        }
    }
}
pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Distill(q) => distill::apply(conn, q).await,
        Change::Tool { exec, actor, op } => tools::apply(conn, exec, actor, op).await,
        Change::Edit {
            exec,
            actor,
            key,
            edit,
            admin,
        } => {
            let reader = scope::Reader::at(conn, exec, actor, *admin, true).await?;
            facts::edit(conn, &reader, exec, actor, key, edit, false).await
        }
        Change::Layers(change) => layers::apply(conn, change).await,
        Change::Reported(event, state) => {
            sqlx::query("UPDATE memory_command_events SET reply_state=? WHERE event=? AND reply_state IS NULL").bind(state).bind(event).execute(conn).await?;
            Ok(json!({"event":event,"reply":state}))
        }
    }
}
pub fn start(store: Store, qq: crate::gateway::qq::Hub) -> tokio::task::JoinHandle<()> {
    tokio::spawn(commands::deliver(store, qq))
}
