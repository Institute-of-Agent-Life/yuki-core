mod artifacts;
pub(crate) mod chat;
mod client21;
pub(crate) mod connector;
pub(crate) mod credentials;
pub(crate) mod delivery;
pub(crate) mod device_link;
pub(crate) mod devices_api;
mod domains;
mod grants;
mod http;
pub(crate) mod moves;
mod native;
mod profile_api;
mod receipts;
mod selection;
mod sharing_api;
pub(crate) mod snowluma_display;
mod stream;
mod updates;
mod upload_body;
mod uploads;
mod views;
mod work;
use crate::{
    Result,
    store::{Mutation, Store},
};
use credentials::Purpose;
pub use http::router;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
#[derive(clap::Subcommand, Serialize, Deserialize)]
#[serde(deny_unknown_fields, tag = "method", rename_all = "snake_case")]
pub enum Operator {
    Issue {
        owner: String,
        request_id: String,
        purpose: Purpose,
        #[arg(long)]
        source_stage: Option<String>,
    },
    UpdateInventory {
        person: String,
    },
    ApproveUpdate {
        person: String,
        request_id: String,
        token: String,
        #[arg(long, default_value_t = 600)]
        ttl: u32,
    },
    Revoke {
        device: String,
    },
}
pub enum Request {
    PublishWork(String, String, String),
    OpenSend(String, String, String),
    Operator(Operator),
    /// A code typed from an account whose person is paused: the person, and the code.
    Join(String, String),
    Pair {
        purpose: Purpose,
        code_hash: String,
        label: String,
    },
    Entry {
        token_hash: String,
        selection: selection::Selection,
        purpose: Purpose,
        command: Command,
    },
}
pub enum Command {
    Devices(devices_api::Action),
    Sharing(sharing_api::Action),
    Profile(profile_api::Action),
    ConnectionProof(String),
    Issue(String, Purpose),
    Revoke(String),
    Delete(String, String),
    Publish(grants::Publish),
    RevokeAccess(String, String),
    Sync(updates::Catalog),
    Claim(String),
    Record(updates::Receipt),
    Session(String),
    Move(String, String, String, Option<String>),
    Work(String, Value, bool),
    Proof(String, String, bool),
    Message(Value),
    Upload(uploads::Spec, String, std::fs::File),
    Correct(i64, Value),
    Schedule(i64, String, Value),
}
pub async fn write(store: &Store, r: Request) -> Result<Value> {
    store.write(Mutation::Personal(Box::new(r))).await
}
pub async fn apply(conn: &mut SqliteConnection, r: &Request) -> Result<Value> {
    match r {
        Request::PublishWork(exec, actor, op) => delivery::publish(conn, exec, actor, op).await,
        Request::Join(person, code) => {
            Ok(json!({"merged":credentials::claim(conn, code, person).await?}))
        }
        Request::OpenSend(exec, actor, op) => delivery::open(conn, exec, actor, op).await,
        Request::Operator(Operator::Issue {
            owner,
            request_id,
            purpose,
            source_stage,
        }) => {
            credentials::issue(
                conn,
                "operator",
                owner,
                request_id,
                *purpose,
                source_stage.as_deref(),
            )
            .await
        }
        Request::Operator(Operator::UpdateInventory { person }) => {
            updates::inventory(conn, person).await
        }
        Request::Operator(Operator::ApproveUpdate {
            person,
            request_id,
            token,
            ttl,
        }) => updates::approve(conn, person, request_id, token, *ttl).await,
        Request::Operator(Operator::Revoke { device }) => {
            credentials::revoke(conn, device, None).await
        }
        Request::Pair {
            purpose,
            code_hash,
            label,
        } => credentials::pair(conn, code_hash, label, *purpose).await,
        Request::Entry {
            token_hash,
            selection,
            purpose,
            command,
        } => {
            // A message or Work input this entry took before it was paused is answered again as it
            // was, and a Work can still be cancelled there; both refuse a new input themselves.
            let answered = matches!(command, Command::Message(_) | Command::Work(..));
            let who =
                selection::authenticate(conn, token_hash, *purpose, selection, !answered).await?;
            match command {
                Command::ConnectionProof(plugin) if *purpose == Purpose::Connector => {
                    connector::proof(conn, &who, plugin).await
                }
                Command::Proof(plugin, w, native)
                    if *native == (*purpose == Purpose::Connector) =>
                {
                    native::proof(conn, &who, plugin, w, *native).await
                }
                Command::Devices(action) => devices_api::apply(conn, &who, *purpose, action).await,
                _ if *purpose != Purpose::Chat => Err("unauthenticated".into()),
                Command::Sharing(action) => sharing_api::apply(conn, &who, action).await,
                Command::Profile(action) => profile_api::apply(conn, &who, action).await,
                Command::Issue(op, p) => {
                    if receipts::find(conn, &who, op).await?.is_some() {
                        return Err("request_conflict".into());
                    }
                    let scope = who.request_scope();
                    let binding: String =
                        sqlx::query_scalar("SELECT actor_stage FROM entries WHERE id=?")
                            .bind(&who.entry)
                            .fetch_one(&mut *conn)
                            .await?;
                    credentials::issue_with_scope(
                        conn,
                        &who.device,
                        &who.request_person,
                        op,
                        *p,
                        Some(&binding),
                        Some(scope),
                    )
                    .await
                }
                Command::Revoke(id) => credentials::revoke(conn, id, Some(&who.root)).await,
                Command::Publish(body) => grants::publish(conn, &who, body).await,
                Command::RevokeAccess(id, key) => grants::revoke(conn, &who, id, key).await,
                Command::Sync(body) => updates::sync(conn, &who, body).await,
                Command::Claim(id) => updates::claim(conn, &who, id).await,
                Command::Record(body) => updates::result(conn, &who, body).await,
                Command::Delete(id, key) => client21::delete(conn, &who, id, key).await,
                Command::Session(key) => client21::new_session(conn, &who, key).await,
                Command::Move(id, key, target, previous) => {
                    client21::relocate(conn, &who, id, key, target, previous.as_deref()).await
                }
                Command::Work(id, v, cancel) => work::apply(conn, &who, id, v, *cancel).await,
                Command::Correct(n, v) => domains::correct(conn, &who, *n, v).await,
                Command::Schedule(n, action, v) => {
                    domains::change_schedule(conn, &who, *n, action, v).await
                }
                Command::Upload(spec, entry, file) => {
                    uploads::register(conn, &who, spec, entry, file).await
                }
                Command::Message(v) => work::message(conn, &who, v).await,
                _ => Err("scope_unavailable".into()),
            }
        }
    }
}

pub(crate) async fn callback(
    conn: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    method: &str,
    args: &Value,
) -> Result<Value> {
    if matches!(method, "device.connect" | "device.check" | "device.close") {
        connector::callback(conn, plugin, generation, method, args).await
    } else {
        native::callback(conn, plugin, generation, method, args).await
    }
}
