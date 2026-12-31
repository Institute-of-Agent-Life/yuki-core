//! The Bot of a deployment whose `yuki.toml` has no `[qq]`: upstream's single-Bot install, where
//! nobody types the Bot's number.
//!
//! The database says which Bot that is. With no QQ Bot in it yet, the first SnowLuma connection
//! that holds ONEBOT_ACCESS_TOKEN and proves its number becomes the Bot, once and for good. With
//! one, that Bot is used again. With more than one, or with a Bot an operator closed, nothing is
//! chosen: `[qq]` must then name every Bot and the designated ingress.
use super::{Admission, Bot, Config, Hub, IDENTITY, Inner, Join, connection, identity, snowluma};
use crate::{Result, identity::assignment, store::Mutation, store::Store};
use axum::{
    extract::ws::{WebSocket, WebSocketUpgrade},
    http::HeaderMap,
    response::Response,
};
use serde_json::{Value, json};
use std::{path::PathBuf, sync::Arc};

/// The namespace of a Bot adopted here. Accounts and groups are stored under it.
const NAMESPACE: &str = "qq";
/// The one name upstream gives the token.
pub(super) const TOKEN: &str = "ONEBOT_ACCESS_TOKEN";

pub(super) enum Known {
    /// No QQ Bot was ever configured here.
    Nobody,
    One(Box<Config>),
    /// The database cannot say which Bot this deployment is.
    Unclear(&'static str),
}

/// What a deployment without `[qq]` adopts with.
pub(super) struct Adoption {
    store: Store,
    data: PathBuf,
    /// One connection is examined at a time.
    turn: tokio::sync::Mutex<()>,
}

impl Adoption {
    pub(super) fn new(store: Store, data: PathBuf) -> Self {
        Self {
            store,
            data,
            turn: tokio::sync::Mutex::new(()),
        }
    }
}

pub(super) async fn known(store: &Store) -> Result<Known> {
    let bots: Vec<(String, String, String, String)> = sqlx::query_as(
        "SELECT a.namespace,a.native,s.id,s.status FROM assignments s JOIN accounts a ON a.id=s.account_id
         WHERE s.kind='self' AND a.platform='qq' AND s.status!='ended' LIMIT 2",
    )
    .fetch_all(store.readers())
    .await?;
    let ended: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id
         WHERE s.kind='self' AND a.platform='qq' AND s.status='ended')",
    )
    .fetch_one(store.readers())
    .await?;
    Ok(match bots.as_slice() {
        [] if ended => Known::Unclear("the QQ Bot of this deployment was ended"),
        [] => Known::Nobody,
        [(namespace, native, stage, status)] if status == "active" => {
            Known::One(Box::new(configuration(namespace, native, stage)))
        }
        [_] => Known::Unclear("the QQ Bot of this deployment is disabled"),
        _ => Known::Unclear("several QQ Bots need [qq] with its designated_ingress"),
    })
}

fn configuration(namespace: &str, native: &str, stage: &str) -> Config {
    let settings = &crate::settings::get().qq;
    Config {
        namespace: namespace.into(),
        designated_ingress: native.into(),
        bots: vec![Bot {
            self_id: native.into(),
            stage: stage.into(),
            token_env: Some(TOKEN.into()),
            token_file: None,
            typing_private: false,
        }],
        reply: settings.reply(Default::default()),
        groups: settings.groups(),
        shared_decision: None,
    }
}

/// A connection that already holds the token, while no Bot is configured.
pub(super) fn upgrade(
    hub: Hub,
    token: String,
    headers: &HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    let names = headers.get_all("x-self-id");
    let mut names = names.iter();
    let bot = names
        .next()
        .and_then(|name| name.to_str().ok())
        .filter(|name| {
            crate::ingress::group_recovery::number(&json!(name)).as_deref() == Some(*name)
        })
        .map(str::to_owned);
    let (Some(bot), None) = (bot, names.next()) else {
        return ws.on_upgrade(|socket| snowluma::refuse(socket, "invalid self id"));
    };
    ws.on_upgrade(move |socket| examine(hub, bot, token, socket))
}

async fn examine(hub: Hub, bot: String, token: String, mut socket: WebSocket) {
    let inner = match adopt(&hub, &bot, &mut socket).await {
        Ok(inner) => inner,
        Err(reason) => return snowluma::refuse(socket, reason).await,
    };
    let Admission::Current(generation) = inner.credentials.admit(&bot, &token) else {
        return snowluma::refuse(socket, "unavailable").await;
    };
    let session = inner
        .next
        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    connection(inner, bot, socket, session, Join::Snow(generation)).await;
}

/// The configured gateway, set up for this Bot if no other was first. The caller still admits the
/// Bot under its key: this decides who the Bot of the deployment is, not whether this one is it.
async fn adopt(
    hub: &Hub,
    bot: &str,
    socket: &mut WebSocket,
) -> std::result::Result<Arc<Inner>, &'static str> {
    let adoption = hub.0.adoption.as_ref().ok_or("unavailable")?;
    let _turn = adoption.turn.lock().await;
    if let Some(inner) = hub.inner() {
        return Ok(inner.clone());
    }
    // The header is a claim. The account the gateway is signed in to is the proof.
    match tokio::time::timeout(IDENTITY, identity(bot, 0, socket)).await {
        Ok(Ok(true)) => {}
        Ok(Ok(false)) => return Err("identity_mismatch"),
        _ => return Err("identity_unverified"),
    }
    configure(hub, adoption, bot).await.map_err(|error| {
        eprintln!(
            "{}",
            json!({"error":"QQ Bot not adopted","detail":error.to_string()})
        );
        "unavailable"
    })
}

async fn configure(hub: &Hub, adoption: &Adoption, bot: &str) -> Result<Arc<Inner>> {
    let config = match known(&adoption.store).await? {
        Known::One(config) => *config,
        Known::Unclear(reason) => return Err(reason.into()),
        Known::Nobody => {
            let opened = adoption
                .store
                .write(Mutation::Assignment(assignment::Action::Open {
                    platform: "qq".into(),
                    namespace: NAMESPACE.into(),
                    native: bot.into(),
                    observed: snowluma::now_millis(),
                    person: None,
                    start: None,
                }))
                .await?;
            let stage = opened["assignment"].as_str().ok_or("missing assignment")?;
            configuration(NAMESPACE, bot, stage)
        }
    };
    let inner = Arc::new(Inner::build(adoption.store.clone(), config, &adoption.data, true).await?);
    // The turn is held, so no other connection has set it.
    let _ = hub.0.inner.set(inner.clone());
    Ok(inner)
}

/// Upstream meets a person on their first message. A deployment with `[qq]` names its people
/// itself, and an account whose person was ended or forgotten is not met again.
pub(super) async fn meet(inner: &Inner, account: &str, packet: &Value, at: i64) -> Result<()> {
    if packet["sender"]["is_bot"] == true {
        return Ok(());
    }
    let met: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=?)")
            .bind(account)
            .fetch_one(inner.store.readers())
            .await?;
    if !met {
        let name = packet["sender"]["nickname"].as_str().unwrap_or("").trim();
        inner
            .store
            .write(Mutation::Person(crate::identity::person::Change::Meet {
                account: account.into(),
                name: name.chars().take(128).collect(),
                at,
            }))
            .await?;
    }
    Ok(())
}
