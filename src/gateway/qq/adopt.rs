//! The Bot of a deployment whose `yuki.toml` has no `[qq]`: upstream's single-Bot install, where
//! nobody types the Bot's number.
//!
//! The database says which Bot that is. With no QQ Bot in it yet, the first SnowLuma connection
//! that holds ONEBOT_ACCESS_TOKEN and proves its number becomes the Bot, once and for good. With
//! one, that Bot is used again. With more than one, or with a Bot an operator closed, nothing is
//! chosen: `[qq]` must then name every Bot and the designated ingress.
use super::{
    Admission, Bot, Config, Early, Hub, IDENTITY, Inner, Join, Missed, connection, proved, snowluma,
};
use crate::{
    Result,
    identity::{assignment, person},
    store::Mutation,
    store::Store,
};
use axum::{
    extract::ws::{Message, WebSocket, WebSocketUpgrade},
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
    /// What connections before the first proven one could not say.
    missed: Arc<Missed>,
    /// One connection at a time decides who the Bot is.
    turn: tokio::sync::Mutex<()>,
}

impl Adoption {
    pub(super) fn new(store: Store, data: PathBuf) -> Self {
        Self {
            store,
            data,
            missed: Arc::default(),
            turn: tokio::sync::Mutex::new(()),
        }
    }
}

pub(super) async fn known(store: &Store) -> Result<Known> {
    let bots: Vec<(String, String, String, String)> = sqlx::query_as(
        "SELECT a.namespace,a.native,s.id,s.status FROM assignments s JOIN accounts a ON a.id=s.account_id
         WHERE s.kind='self' AND a.platform='qq' AND s.status!='ended'
          AND a.id NOT IN(SELECT account FROM qq_account_spellings) LIMIT 2",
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
            // Upstream's SnowLuma gateway always has it (`typing_private`), and no setting turns it off.
            typing_private: true,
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

/// Every connection proves its account here before it waits for its turn, so one that finds the Bot
/// chosen by an earlier one is held to the same proof.
async fn examine(hub: Hub, bot: String, token: String, mut socket: WebSocket) {
    let mut held = Early::new();
    let deadline = tokio::time::Instant::now() + IDENTITY;
    let Some(adoption) = &hub.0.adoption else {
        return snowluma::refuse(socket, "unavailable").await;
    };
    let missed = &adoption.missed;
    if let Err(reason) = proved(missed, &bot, 0, &mut socket, &mut held, deadline).await {
        return snowluma::refuse(socket, reason).await;
    }
    let inner = match adopt(&hub, &bot).await {
        Ok(inner) => inner,
        Err(reason) => return snowluma::refuse(socket, reason).await,
    };
    let Admission::Current(generation) = inner.credentials.admit(&bot, &token) else {
        return snowluma::refuse(socket, "unavailable").await;
    };
    serve(inner, bot, socket, held.messages, generation).await;
}

/// A SnowLuma connection of an adopted Bot after a restart or a reconnection.
pub(super) async fn again(inner: Arc<Inner>, bot: String, mut socket: WebSocket, generation: u64) {
    let mut held = Early::new();
    let deadline = tokio::time::Instant::now() + IDENTITY;
    let missed = &inner.monitor.missed;
    match proved(missed, &bot, 0, &mut socket, &mut held, deadline).await {
        Ok(()) => serve(inner, bot, socket, held.messages, generation).await,
        Err(reason) => snowluma::refuse(socket, reason).await,
    }
}

async fn serve(
    inner: Arc<Inner>,
    bot: String,
    socket: WebSocket,
    held: Vec<Message>,
    generation: u64,
) {
    let session = inner
        .next
        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let (follower, watched) = (inner.clone(), bot.clone());
    tokio::select! {
        () = connection(inner, bot, socket, held, (session, Join::Snow(generation))) => {}
        () = super::activity::follow(&follower, &watched) => {}
    }
}

/// The configured gateway, set up for this Bot if no other was first. The caller still admits the
/// Bot under its key: this decides who the Bot of the deployment is, not whether this one is it.
async fn adopt(hub: &Hub, bot: &str) -> std::result::Result<Arc<Inner>, &'static str> {
    let adoption = hub.0.adoption.as_ref().ok_or("unavailable")?;
    let _turn = adoption.turn.lock().await;
    if let Some(inner) = hub.inner() {
        return Ok(inner.clone());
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
    let mut inner = Inner::build(adoption.store.clone(), config, &adoption.data, true).await?;
    inner.monitor.missed = adoption.missed.clone();
    let inner = Arc::new(inner);
    // The turn is held, so no other connection has set it.
    let _ = hub.0.inner.set(inner.clone());
    Ok(inner)
}

/// Upstream meets a person on their first message, and somebody new on the first one after an account's last
/// person ended or was forgotten. A deployment with `[qq]` names its people itself.
pub(super) async fn meet(inner: &Inner, account: &str, packet: &Value, at: i64) -> Result<()> {
    if packet["sender"]["is_bot"] == true {
        return Ok(());
    }
    let (held, before) = {
        let mut reader = inner.store.readers().acquire().await?;
        let held = person::held(&mut reader, account, at).await?;
        let before: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=?)")
                .bind(account)
                .fetch_one(&mut *reader)
                .await?;
        (held, before)
    };
    if !held {
        // Something this person said before may still have to be asked for: they were met then. What was said
        // while the account was somebody else's is not theirs.
        let first = super::frame::user(&packet["user_id"])
            .zip(super::frame::user(&packet["self_id"]))
            .filter(|_| !before)
            .and_then(|(sender, bot)| inner.monitor.missed.first(&bot, &sender));
        let at = first.map_or(at, |first| at.min(first.saturating_mul(1000)));
        let name = packet["sender"]["nickname"].as_str().unwrap_or("").trim();
        inner
            .store
            .write(Mutation::Person(person::Change::Meet {
                account: account.into(),
                name: name.chars().take(128).collect(),
                at,
            }))
            .await?;
    }
    Ok(())
}
