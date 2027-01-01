mod actions;
pub use actions::NotEnqueued;
pub(crate) use forward::Node;
pub(crate) use snowluma::PATH as SNOWLUMA_PATH;
mod activity;
mod adopt;
mod card;
mod credentials;
mod early;
mod forward;
mod frame;
mod joining;
pub(crate) fn native_id(v: &serde_json::Value) -> Option<String> {
    frame::id(v)
}
mod projection;
mod quote;
mod recovery;
mod snowluma;
mod stages;
mod takeover;

use crate::{Result, store::Store};
use axum::{
    Router,
    extract::{
        Path as RoutePath, State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use clap::Subcommand;
use credentials::{Admission, Credentials};
use early::{Early, Missed};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    path::Path,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};
use tokio::sync::{mpsc, watch};

/// How long a connection a verified key switch replaced keeps settling its own receipts: long enough
/// for a send already on its wire, bounded so a replaced connection never lingers.
#[cfg(not(test))]
const DRAIN: Duration = Duration::from_secs(30);
#[cfg(test)]
const DRAIN: Duration = Duration::from_secs(1);

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub namespace: String,
    pub designated_ingress: String,
    pub bots: Vec<Bot>,
    #[serde(default)]
    pub reply: crate::social::split::Limits,
    #[serde(default)]
    pub groups: HashMap<String, GroupPolicy>,
    #[serde(default)]
    pub shared_decision: Option<SharedDecision>,
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SharedDecision {
    pub file: String,
    pub sha256: String,
    pub target_image_digest: String,
}
/// A Bot's key comes from exactly one of an environment variable, fixed until restart, or a file
/// in the data directory, which a verified key switch rewrites.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Bot {
    pub self_id: String,
    pub stage: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub token_env: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub token_file: Option<String>,
    #[serde(default)]
    pub typing_private: bool,
}
#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GroupPolicy {
    Paused,
    Observe,
    Mention,
    Open,
}

struct Shared {
    image: String,
    space: String,
    topic: Option<String>,
    sequence: String,
    receivers: HashSet<String>,
}

impl Shared {
    fn load(file: &SharedDecision, data: &Path) -> Result<Self> {
        let path = data.join(&file.file).canonicalize()?;
        if !path.starts_with(data.canonicalize()?) {
            return Err("QQ decision must be in data directory".into());
        }
        let raw = std::fs::read(path)?;
        if format!("{:x}", Sha256::digest(&raw)) != file.sha256 {
            return Err("QQ decision digest mismatch".into());
        }
        let doc: Value = serde_json::from_slice(&raw)?;
        let group = &doc["group"];
        if doc["deployment_verified"] != true
            || doc["kind"] != "target_capture"
            || doc["target_image_digest"] != file.target_image_digest
            || doc["capture_image_digest"] != file.target_image_digest
            || group["mode"] != "scoped_shared_key"
        {
            return Err("unwitnessed QQ shared key".into());
        }
        let receivers: HashSet<String> = serde_json::from_value(group["common_receivers"].clone())?;
        if receivers.len() < 2 {
            return Err("shared key requires paired receivers".into());
        }
        Ok(Self {
            image: file.target_image_digest.clone(),
            space: serde_json::from_value(group["applies_to"]["space"].clone())?,
            topic: serde_json::from_value(group["applies_to"]["topic"].clone())?,
            sequence: serde_json::from_value(group["scope"][2].clone())?,
            receivers,
        })
    }
}

#[derive(Subcommand, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Route {
        event: i64,
    },
    Status {
        bot: String,
    },
    Typing {
        event: i64,
        lease: String,
        #[arg(action=clap::ArgAction::Set)]
        begin: bool,
    },
    /// Stage a new key from a file in the data directory. The Bot switches to it once a connection
    /// using it proves it is the Bot.
    Rotate {
        bot: String,
        file: String,
    },
}

#[derive(Clone)]
pub struct Hub(Arc<Gateway>);
/// The QQ gateway, set at the start, or later when a deployment without `[qq]` adopts its Bot.
struct Gateway {
    inner: OnceLock<Arc<Inner>>,
    adoption: Option<adopt::Adoption>,
}
struct Inner {
    monitor: snowluma::Monitor,
    reply: crate::social::split::Limits,
    store: Store,
    namespace: String,
    designated: String,
    groups: HashMap<String, GroupPolicy>,
    bots: HashMap<String, Bot>,
    /// The assignment each Bot speaks as now.
    stages: Mutex<HashMap<String, String>>,
    /// Held while the connections are written down, so the last to write says how things are.
    publishing: tokio::sync::Mutex<()>,
    credentials: Credentials,
    shared: Option<Shared>,
    /// The Bot came from the database, not from `[qq]`.
    adopted: bool,
    topology: tokio::sync::RwLock<()>,
    /// One change of who answers a group at a time.
    routing: tokio::sync::Mutex<()>,
    /// Goes up by one when a takeover begins to be written, and by one when it has been.
    takeovers: AtomicU64,
    /// The commands that were answered with the way to open their group, for a while.
    hinted: Mutex<HashMap<String, std::time::Instant>>,
    active: Mutex<HashMap<String, Peer>>,
    /// Connections a verified key switch replaced, by session: each settles only its own
    /// in-flight receipts until it closes or drains, and none of its events is accepted.
    retired: Mutex<HashMap<u64, Peer>>,
    next: AtomicU64,
}
/// How long a candidate connection has, from its admission, to prove it is the Bot.
const IDENTITY: Duration = Duration::from_secs(3);

#[derive(Clone, Copy, PartialEq)]
enum Phase {
    Live,
    /// Replaced by a verified key switch: it settles what it had sent until this deadline.
    Draining(tokio::time::Instant),
    Closed,
}
struct Peer {
    health: snowluma::Health,
    session: u64,
    generation: u64,
    tx: mpsc::Sender<String>,
    cancel: watch::Sender<Phase>,
    /// Typing statuses told, each with who waits for its answer.
    echoes: HashMap<String, tokio::sync::oneshot::Sender<Value>>,
    probes: HashMap<String, tokio::sync::oneshot::Sender<Value>>,
    matched: u64,
    leases: HashMap<String, activity::Lease>,
}

impl Hub {
    fn inner(&self) -> Option<&Arc<Inner>> {
        self.0.inner.get()
    }
    /// Whether a Bot of QQ is connected. None where QQ is not started.
    pub(crate) fn healthy(&self) -> Option<bool> {
        self.inner().map(|_| self.connected())
    }
    /// The assignments of the connected Bots.
    pub(crate) fn stages(&self) -> Vec<String> {
        let Some(inner) = self.inner() else {
            return Vec::new();
        };
        let bots: Vec<String> = inner.active.lock().unwrap().keys().cloned().collect();
        bots.iter().map(|bot| inner.stage(bot)).collect()
    }
    /// How QQ is. None when nothing was connected yet and nothing here says that something will be.
    pub(crate) fn health(&self) -> Option<super::health::Owner> {
        self.inner()
            .and_then(|inner| inner.monitor.health(inner))
            .or_else(|| {
                snowluma::configured().then(|| super::health::Owner {
                    enabled: true,
                    ..Default::default()
                })
            })
    }
    pub(crate) fn connected(&self) -> bool {
        self.inner().is_some_and(|inner| {
            inner
                .active
                .lock()
                .expect("gateway sessions")
                .values()
                .any(|p| !p.tx.is_closed() && *p.cancel.borrow() == Phase::Live)
        })
    }
    pub async fn new(store: Store, config: Option<Config>, data: &Path) -> Result<Self> {
        let mut adoption = None;
        let (config, adopted) = match config {
            Some(config) => (Some(config), false),
            None if crate::settings::get().qq.adopts() => match adopt::known(&store).await? {
                adopt::Known::One(config) => (Some(*config), true),
                adopt::Known::Nobody => {
                    adoption = Some(adopt::Adoption::new(store.clone(), data.to_owned()));
                    (None, true)
                }
                adopt::Known::Unclear(reason) => {
                    eprintln!(
                        "{}",
                        json!({"notice":format!("QQ is not started: {reason}")})
                    );
                    (None, false)
                }
            },
            None => (None, false),
        };
        let inner = OnceLock::new();
        if let Some(config) = config {
            let built = Arc::new(Inner::build(store, config, data, adopted).await?);
            if adopted {
                stages::follow(&built);
            }
            let _ = inner.set(built);
        } else {
            store
                .write(crate::store::Mutation::ParticipationQq(vec![], vec![]))
                .await?;
            store
                .write(crate::store::Mutation::QqConnections(vec![]))
                .await?;
        }
        Ok(Self(Arc::new(Gateway { inner, adoption })))
    }
    pub fn shutdown(&self) {
        if let Some(inner) = self.inner() {
            let active = inner.active.lock().unwrap();
            let retired = inner.retired.lock().unwrap();
            for peer in active.values().chain(retired.values()) {
                let _ = peer.cancel.send(Phase::Closed);
            }
        }
    }

    pub fn router(&self) -> Router {
        let router = snowluma::routes(self.clone());
        if self.inner().is_none() {
            return router;
        }
        router.merge(
            Router::new()
                .route("/onebot/{bot}", get(upgrade))
                .with_state(self.clone()),
        )
    }
    pub async fn operator(&self, action: Action) -> Result<Value> {
        let inner = self.inner().ok_or("QQ not configured")?;
        match action {
            Action::Status { bot } => {
                let mut status = {
                    let active = inner.active.lock().unwrap();
                    let peer = active.get(&bot);
                    json!({"online":peer.is_some(),"matched_echoes":peer.map(|p|p.matched).unwrap_or(0)})
                };
                if let (Some(fields), Some(keys)) = (
                    status.as_object_mut(),
                    inner
                        .credentials
                        .status(&bot)
                        .and_then(|v| v.as_object().cloned()),
                ) {
                    fields.extend(keys);
                }
                Ok(status)
            }
            Action::Route { event } => {
                let target: Option<String> = sqlx::query_scalar(
                    "SELECT json_extract(envelope,'$.reply_bot') FROM events WHERE id=?",
                )
                .bind(event)
                .fetch_one(inner.store.readers())
                .await?;
                let active = inner.active.lock().unwrap();
                Ok(
                    json!({"bot":target,"online":target.as_ref().is_some_and(|id|active.contains_key(id))}),
                )
            }
            Action::Typing {
                event,
                lease,
                begin,
            } => activity::change(inner, event, lease, begin, None).await,
            Action::Rotate { bot, file } => inner.credentials.stage(&bot, &file),
        }
    }
}

impl Inner {
    async fn build(store: Store, mut config: Config, data: &Path, adopted: bool) -> Result<Self> {
        // A Bot is keyed by its number in the spelling its account has.
        for number in config
            .bots
            .iter_mut()
            .map(|bot| &mut bot.self_id)
            .chain([&mut config.designated_ingress])
        {
            *number = crate::identity::native("qq", number).to_owned();
        }
        if config.reply.max_qq_message_chars == 0 || config.reply.hard_max_messages == 0 {
            return Err("QQ split limits must be positive".into());
        }
        let mut bots = HashMap::new();
        for bot in &config.bots {
            let valid:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id
                WHERE s.id=? AND s.kind='self' AND s.status='active' AND a.platform='qq' AND a.namespace=? AND a.native=?)")
                .bind(&bot.stage).bind(&config.namespace).bind(&bot.self_id).fetch_one(store.readers()).await?;
            if !valid || bots.contains_key(&bot.self_id) {
                return Err("QQ endpoint lacks a unique active matching SELF stage".into());
            }
            bots.insert(bot.self_id.clone(), bot.clone());
        }
        let credentials = Credentials::load(data, &config.bots)?;
        if !bots.contains_key(&config.designated_ingress) {
            return Err("designated QQ ingress is not configured".into());
        }
        let shared = config
            .shared_decision
            .as_ref()
            .map(|s| Shared::load(s, data))
            .transpose()?;
        // A configured group is keyed by its number in the one spelling frames and routes use.
        let mut configured = HashMap::new();
        for (group, policy) in &config.groups {
            let id = crate::ingress::group_recovery::number(&Value::String(group.clone()))
                .ok_or("a configured QQ group must be its group number")?;
            if configured.insert(id, *policy).is_some() {
                return Err("a QQ group is configured twice".into());
            }
        }
        let config = Config {
            groups: configured,
            ..config
        };
        let first: i64 = sqlx::query_scalar("SELECT abs(random() % 4611686018427387904)+1")
            .fetch_one(store.readers())
            .await?;
        let inner = Self {
            monitor: snowluma::Monitor::new(),
            reply: config.reply,
            store,
            namespace: config.namespace,
            designated: config.designated_ingress,
            groups: config.groups,
            stages: Mutex::new(
                bots.iter()
                    .map(|(id, bot)| (id.clone(), bot.stage.clone()))
                    .collect(),
            ),
            publishing: tokio::sync::Mutex::new(()),
            bots,
            credentials,
            shared,
            adopted,
            topology: tokio::sync::RwLock::new(()),
            routing: tokio::sync::Mutex::new(()),
            takeovers: AtomicU64::new(0),
            hinted: Mutex::new(HashMap::new()),
            active: Mutex::new(HashMap::new()),
            retired: Mutex::new(HashMap::new()),
            next: AtomicU64::new(first as u64),
        };
        inner.store.write(inner.participation()).await?;
        inner.publish().await?;
        for (group, policy) in &inner.groups {
            if matches!(policy, GroupPolicy::Paused) {
                inner
                    .store
                    .write(crate::store::Mutation::SeedPausedGroup(
                        inner.namespace.clone(),
                        group.clone(),
                        inner.stage(&inner.designated),
                    ))
                    .await?;
            }
        }
        Ok(inner)
    }
}

async fn upgrade(
    State(hub): State<Hub>,
    RoutePath(bot): RoutePath<String>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    let Some(inner) = hub.inner().cloned() else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let bot = crate::identity::native("qq", &bot).to_owned();
    if !inner.bots.contains_key(&bot) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let admission = headers
        .get("authorization")
        .and_then(|h| h.to_str().ok())
        .and_then(|h| h.strip_prefix("Bearer "))
        .map_or(Admission::Refused, |key| inner.credentials.admit(&bot, key));
    if matches!(admission, Admission::Refused)
        || claimed(&headers).as_ref() != Some(&bot)
        || headers.get("x-client-role").and_then(|v| v.to_str().ok()) != Some("Universal")
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    // A candidate's identity deadline counts from its admission, here.
    let deadline = tokio::time::Instant::now() + IDENTITY;
    ws.max_message_size(1024 * 1024)
        .on_upgrade(move |socket| admitted(inner, bot, socket, admission, deadline))
}

/// The account number a connection says it is, which proves nothing.
fn claimed(headers: &HeaderMap) -> Option<String> {
    let name = headers.get("x-self-id")?.to_str().ok()?;
    frame::user(&Value::String(name.to_owned()))
}

/// Ask the account a connection is signed in to, which must be the Bot. The events that come
/// before the answer are kept in `held`; they count only once the answer is right.
async fn identity(
    bot: &str,
    session: u64,
    socket: &mut WebSocket,
    held: &mut Early,
) -> Result<bool> {
    let echo = format!("identity-{session}");
    let ask = json!({"action":"get_login_info","params":{},"echo":echo});
    socket.send(Message::Text(ask.to_string().into())).await?;
    login(bot, &echo, socket, held).await
}

async fn login(bot: &str, echo: &str, socket: &mut WebSocket, held: &mut Early) -> Result<bool> {
    loop {
        match socket.recv().await {
            Some(Ok(Message::Text(raw))) => {
                let packet: Value = serde_json::from_str(&raw)?;
                if packet["echo"] == echo {
                    return Ok(packet["status"] == "ok"
                        && packet["retcode"] == 0
                        && frame::user(&packet["data"]["user_id"]).as_deref() == Some(bot));
                }
                if !held.keep(raw) {
                    return Err("too much came before the account was proven".into());
                }
            }
            Some(Ok(Message::Ping(bytes))) => socket.send(Message::Pong(bytes)).await?,
            Some(Ok(_)) => {}
            _ => return Err("connection closed before its identity".into()),
        }
    }
}

/// Whether the account a connection is signed in to is the Bot, or the reason it is refused.
/// What came before an answer that never came is fetched later.
async fn proved(
    missed: &Missed,
    bot: &str,
    session: u64,
    socket: &mut WebSocket,
    held: &mut Early,
    deadline: tokio::time::Instant,
) -> std::result::Result<(), &'static str> {
    // The deadline bounds the question's write as much as the answer's read.
    match tokio::time::timeout_at(deadline, identity(bot, session, socket, held)).await {
        Ok(Ok(true)) => Ok(()),
        Ok(Ok(false)) => Err("identity_mismatch"),
        _ => {
            missed.note(bot, &held.messages, snowluma::now());
            Err(if held.full {
                "identity_backlog"
            } else {
                "identity_unverified"
            })
        }
    }
}

/// How a connection joins its Bot: under the Bot's current key, or as the switch to a staged one.
enum Join {
    Snow(u64),
    Current(u64),
    Switch(u64),
}

async fn admitted(
    inner: Arc<Inner>,
    bot: String,
    mut socket: WebSocket,
    admission: Admission,
    deadline: tokio::time::Instant,
) {
    let session = inner.next.fetch_add(1, Ordering::Relaxed);
    let mut held = Early::new();
    let missed = &inner.monitor.missed;
    let join = match admission {
        Admission::Current(generation) => {
            // Nobody named this Bot: only its own word says which account it is.
            if inner.adopted
                && let Err(reason) =
                    proved(missed, &bot, session, &mut socket, &mut held, deadline).await
            {
                return snowluma::refuse(socket, reason).await;
            }
            Join::Current(generation)
        }
        Admission::Candidate(rotate) => {
            // The Bot is still served by its other connection, so what comes early is dropped.
            held = Early::unkept();
            if let Err(reason) =
                proved(missed, &bot, session, &mut socket, &mut held, deadline).await
            {
                inner.credentials.refuse(&bot, rotate, reason);
                let _ = tokio::time::timeout_at(deadline, socket.send(Message::Close(None))).await;
                return;
            }
            Join::Switch(rotate)
        }
        Admission::Refused => return,
    };
    connection(inner, bot, socket, held.messages, (session, join)).await
}

/// Answer the waiter of a response on its own connection, live or draining.
fn answered(inner: &Inner, bot: &str, session: u64, echo: &str, packet: Value) {
    let mut active = inner.active.lock().unwrap();
    let mut retired = inner.retired.lock().unwrap();
    let peer = match active.get_mut(bot) {
        Some(peer) if peer.session == session => Some(peer),
        _ => retired.get_mut(&session),
    };
    if let Some(peer) = peer {
        if let Some(probe) = peer.probes.remove(echo) {
            let _ = probe.send(packet);
        } else if let Some(waiter) = peer.echoes.remove(echo) {
            peer.matched += 1;
            let _ = waiter.send(packet);
        }
    }
}

/// Resolves at the drain deadline of a connection a key switch replaced; never for a live one.
async fn drained(mut phase: watch::Receiver<Phase>) {
    loop {
        let current = *phase.borrow_and_update();
        if let Phase::Draining(deadline) = current {
            return tokio::time::sleep_until(deadline).await;
        }
        if phase.changed().await.is_err() {
            return std::future::pending().await;
        }
    }
}

async fn connection(
    inner: Arc<Inner>,
    bot: String,
    mut socket: WebSocket,
    held: Vec<Message>,
    (session, join): (u64, Join),
) {
    use futures_util::{SinkExt, StreamExt};
    let (tx, outgoing) = mpsc::channel(32);
    let (cancel, cancelled) = watch::channel(Phase::Live);
    let registering = inner.topology.write().await;
    let snow = matches!(join, Join::Snow(_));
    let registered = {
        let mut active = inner.active.lock().unwrap();
        // One that is silent past its heartbeat's deadline has no place left to defend.
        if matches!(&join, Join::Snow(generation) | Join::Current(generation)
            if *generation == inner.credentials.generation(&bot))
            && active
                .get(&bot)
                .is_some_and(|p| p.health.silent(inner.adopted))
            && let Some(old) = active.remove(&bot)
        {
            inner.monitor.lost(&bot, &old.health);
            let _ = old.cancel.send(Phase::Closed);
        }
        let generation = match join {
            // A connection admitted under a key the Bot has since left never displaces a newer one.
            Join::Snow(generation) => (generation == inner.credentials.generation(&bot)
                && !active.contains_key(&bot))
            .then_some(generation),
            Join::Current(generation) => (generation == inner.credentials.generation(&bot)
                && active
                    .get(&bot)
                    .is_none_or(|p| !p.health.snow && p.generation <= generation))
            .then_some(generation),
            // The one switch point: the key file, the Bot's generation and its outbound route
            // change together, under the lock every outbound request takes to pick a connection.
            Join::Switch(rotate) => inner.credentials.promote(&bot, rotate).ok(),
        };
        if let Some(generation) = generation {
            let peer = Peer {
                health: snowluma::Health::new(snow),
                session,
                generation,
                tx,
                cancel,
                echoes: HashMap::new(),
                probes: HashMap::new(),
                matched: 0,
                leases: HashMap::new(),
            };
            if let Some(old) = active.insert(bot.clone(), peer) {
                if old.generation < generation {
                    // The replaced key's connection still owns the receipts of what it sent,
                    // until a deadline counted from now.
                    let deadline = tokio::time::Instant::now() + DRAIN;
                    let _ = old.cancel.send(Phase::Draining(deadline));
                    inner.retired.lock().unwrap().insert(old.session, old);
                } else {
                    let _ = old.cancel.send(Phase::Closed);
                }
            }
        }
        generation
    };
    drop(registering);
    let Some(generation) = registered else {
        if snow {
            // The connection in place may have been gone when these came.
            inner.monitor.missed.note(&bot, &held, snowluma::now());
            snowluma::refuse(socket, "provider_conflict").await;
            return;
        }
        let _ =
            tokio::time::timeout(Duration::from_secs(1), socket.send(Message::Close(None))).await;
        return;
    };
    inner.published().await;
    takeover::changed(&inner);
    // Receipts and writes stop on their own: a write the peer never takes does not keep the
    // reader from settling a receipt that has arrived. At the drain deadline both stop, whatever
    // they are waiting on.
    let (mut sink, stream) = socket.split();
    let mut stream = futures_util::stream::iter(held.into_iter().map(Ok)).chain(stream);
    tokio::select! {
        biased;
        _ = drained(cancelled.clone()) => {}
        _ = snowluma::catchup(&inner, &bot, session, snow) => {}
        _ = snowluma::expired(&inner, &bot, session) => {}
        () = activity::follow(&inner, &bot, session) => {}
        _ = inbound(&inner, &bot, &mut stream, session, generation, cancelled.clone()) => {}
        _ = outbound(&mut sink, cancelled.clone(), outgoing) => {}
    }
    // The socket goes first; the topology lock, which a switch or a group control may hold, after.
    let phase = *cancelled.borrow();
    let farewell = match phase {
        Phase::Draining(deadline) => deadline,
        _ => tokio::time::Instant::now() + Duration::from_secs(1),
    };
    let _ = tokio::time::timeout_at(farewell, sink.send(Message::Close(None))).await;
    drop((sink, stream));
    let unregister = inner.topology.write().await;
    {
        let mut active = inner.active.lock().unwrap();
        if active.get(&bot).is_some_and(|p| p.session == session)
            && let Some(peer) = active.remove(&bot)
        {
            inner.monitor.lost(&bot, &peer.health);
            takeover::changed(&inner);
        }
        inner.retired.lock().unwrap().remove(&session);
    }
    drop(unregister);
    inner.published().await;
}

/// What is queued goes out while the connection is live. Once replaced it writes nothing more: what
/// is still queued never reached its wire.
async fn outbound(
    sink: &mut futures_util::stream::SplitSink<WebSocket, Message>,
    mut cancelled: watch::Receiver<Phase>,
    mut outgoing: mpsc::Receiver<String>,
) {
    use futures_util::SinkExt;
    loop {
        tokio::select! {
            biased;
            changed = cancelled.changed() => {
                let phase = *cancelled.borrow();
                match (changed, phase) {
                    (Ok(()), Phase::Live) => {}
                    (Ok(()), Phase::Draining(_)) => return std::future::pending().await,
                    _ => return,
                }
            },
            body = outgoing.recv() => match body {
                // What takes its place may have done so since.
                Some(_) if !matches!(*cancelled.borrow(), Phase::Live) => {}
                Some(body) => if sink.send(Message::Text(body.into())).await.is_err() { return },
                None => return std::future::pending().await,
            },
        }
    }
}

/// Tells that one event was not taken in, without a word of it. As upstream, what one event brings never ends the
/// connection (nonebot's `json_to_event` and `handle_event`).
fn untaken(bot: &str, error: &crate::Error) {
    let why = if error.is::<crate::ingress::admit::Conflict>() {
        "receipt_conflict: another message came under a known number, the first one stays"
    } else if error.is::<sqlx::Error>() {
        "onebot_event_failed: it could not be stored"
    } else {
        "onebot_event_failed: it could not be read"
    };
    eprintln!("{}", json!({"notice":why,"bot":bot}));
}

/// Events while the connection is live, and the receipts of what it sent until it is closed or its
/// drain deadline passes.
///
/// An event that cannot be taken in is told of and dropped, and the connection stays.
async fn inbound(
    inner: &Arc<Inner>,
    bot: &str,
    stream: &mut (impl futures_util::Stream<Item = std::result::Result<Message, axum::Error>> + Unpin),
    session: u64,
    generation: u64,
    mut cancelled: watch::Receiver<Phase>,
) {
    use futures_util::StreamExt;
    let mut controls = tokio::task::JoinSet::new();
    loop {
        tokio::select! {
            biased;
            changed=cancelled.changed()=>{
                let phase=*cancelled.borrow();
                match (changed, phase) {
                    (Ok(()), Phase::Draining(_) | Phase::Live) => {}
                    _ => break,
                }
            },
            message=stream.next()=>{
                if matches!(message, Some(Ok(_))) {
                    snowluma::heard(inner, bot, session);
                }
                match message{
                Some(Ok(Message::Text(raw)))=>{
                    let Ok(packet)=serde_json::from_str::<Value>(&raw)else{break};
                    if packet.get("post_type").is_some(){
                        if frame::user(&packet["self_id"]).as_deref()!=Some(bot){break}
                        if inner.credentials.generation(bot)!=generation{
                            inner.credentials.late(bot);
                            continue;
                        }
                        // Another connection has this one's place, and may not have heard it.
                        if !matches!(*cancelled.borrow(),Phase::Live){
                            inner.monitor.missed.note(bot,&[Message::Text(raw)],snowluma::now());
                            continue;
                        }
                        let handling = snowluma::observe(inner, bot, session, &packet);
                        if let Some(control)=recovery::command(&packet,bot).filter(|_|!frame::ignored(&packet)){
                            if controls.len()<8 {
                                let hub=inner.clone();
                                let name=bot.to_owned();
                                controls.spawn(async move {
                                    let _handling=handling;
                                    recovery::handle(hub,name,session,packet,control).await
                                });
                            }
                            continue;
                        }
                        if controls.len()<32 && quote::unknown(inner,bot,&packet).await {
                            let hub=inner.clone();
                            let name=bot.to_owned();
                            // A connection that ends while it waits does not lose the message.
                            let received=tokio::spawn(async move {
                                let _handling=handling;
                                quote::received(hub,name,session,packet).await
                            });
                            controls.spawn(async move { let _=received.await; });
                            continue;
                        }
                        let before=takeover::count(inner);
                        match frame::receive(inner,bot,&packet,true).await {
                            Err(error) => untaken(bot,&error),
                            Ok(Some(_)) => {}
                            Ok(None) if frame::ignored(&packet) => {}
                            Ok(None) => {
                                if controls.len()<32 && takeover::missed(inner,bot,&packet,before).await {
                                    controls.spawn(takeover::late(inner.clone(),bot.to_owned(),packet));
                                } else if controls.len()<8 && recovery::commanded(&packet,bot) {
                                    controls.spawn(recovery::hint(inner.clone(),bot.to_owned(),session,packet));
                                }
                            }
                        }
                    }else if let Some(echo)=packet["echo"].as_str(){
                        if let Some(child)=echo.strip_prefix("social:") && packet["retcode"].as_i64().is_some() {
                            // Commit the original physical receipt even if its in-memory waiter timed out.
                            let change=crate::social::Change::GatewayReply(inner.stage(bot),session,child.to_owned(),packet.clone());
                            let _=inner.store.write(crate::store::Mutation::Social(Box::new(change))).await;
                        }
                        if let Some(child)=echo.strip_prefix("social-recall:") && packet["retcode"].as_i64().is_some(){
                            let change=crate::social::Change::GatewayRecall(inner.stage(bot),session,child.to_owned(),packet.clone());
                            let _=inner.store.write(crate::store::Mutation::Social(Box::new(change))).await;
                        }
                        if packet.get("retcode").is_some(){
                            answered(inner,bot,session,echo,packet.clone());
                        }
                    }
                },
                // The socket answers a ping itself, from either half.
                Some(Ok(Message::Ping(_) | Message::Pong(_)))=>{},
                _=>break,
            }},
            _=controls.join_next(), if !controls.is_empty()=>{},
        }
    }
}

#[cfg(test)]
mod switch_tests {
    //! A key switch over real sockets: one switch point for the key file, the Bot's generation and
    //! its outbound route, and deadlines that hold whatever the old or the candidate peer does.
    use super::*;
    use sqlx::{Connection, sqlite::SqliteConnectOptions};
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::TcpStream,
        time::Instant,
    };

    const FIRST: &str = "switch-first-synthetic-key";
    const SECOND: &str = "switch-second-synthetic-key";
    const STAGE: &str = "switch-stage";
    static NEXT: AtomicU64 = AtomicU64::new(0);

    struct Fixture {
        hub: Hub,
        inner: Arc<Inner>,
        address: std::net::SocketAddr,
        data: std::path::PathBuf,
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            self.hub.shutdown();
            let _ = std::fs::remove_dir_all(&self.data);
        }
    }

    /// One Bot whose key is a file in a fresh data directory, served on a loopback port.
    async fn fixture() -> Fixture {
        let data = std::env::temp_dir().join(format!(
            "yuki-qq-switch-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        ));
        std::fs::create_dir_all(data.join("qq-keys")).unwrap();
        std::fs::write(data.join("qq-keys/100.key"), format!("{FIRST}\n")).unwrap();
        std::fs::write(data.join("qq-keys/100.next"), format!("{SECOND}\n")).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let mut db = sqlx::SqliteConnection::connect_with(
            &SqliteConnectOptions::new().filename(data.join("core.sqlite")),
        )
        .await
        .unwrap();
        sqlx::raw_sql(
            "INSERT INTO accounts(id,platform,namespace,native) VALUES('switch-bot','qq','switch','100');
             INSERT INTO assignments(id,account_id,kind,status,first_observed)
             VALUES('switch-stage','switch-bot','self','active',0);",
        )
        .execute(&mut db)
        .await
        .unwrap();
        db.close().await.unwrap();
        let owner = crate::config::Owner::acquire(&data).unwrap();
        let store = Store::open(&owner).await.unwrap();
        let config = Config {
            namespace: "switch".into(),
            designated_ingress: "100".into(),
            bots: vec![Bot {
                self_id: "100".into(),
                stage: STAGE.into(),
                token_env: None,
                token_file: Some("qq-keys/100.key".into()),
                typing_private: false,
            }],
            reply: Default::default(),
            groups: HashMap::new(),
            shared_decision: None,
        };
        let hub = Hub::new(store, Some(config), &data).await.unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let router = hub.router();
        tokio::spawn(async move { axum::serve(listener, router).await });
        let inner = hub.inner().cloned().unwrap();
        Fixture {
            hub,
            inner,
            address,
            data,
        }
    }

    /// A reverse OneBot peer reduced to what these tests need.
    struct Client {
        stream: TcpStream,
    }
    impl Client {
        async fn connect(address: std::net::SocketAddr, key: &str) -> Option<Self> {
            let mut stream = TcpStream::connect(address).await.unwrap();
            let request = format!(
                "GET /onebot/100 HTTP/1.1\r\nHost: {address}\r\nUpgrade: websocket\r\n\
                 Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n\
                 Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nX-Client-Role: Universal\r\n\
                 X-Self-ID: 100\r\nAuthorization: Bearer {key}\r\n\r\n"
            );
            stream.write_all(request.as_bytes()).await.unwrap();
            let mut head = Vec::new();
            while !head.ends_with(b"\r\n\r\n") {
                let mut byte = [0u8];
                if stream.read(&mut byte).await.ok()? == 0 {
                    return None;
                }
                head.push(byte[0]);
            }
            head.starts_with(b"HTTP/1.1 101").then_some(Self { stream })
        }
        async fn send(&mut self, value: Value) {
            let payload = value.to_string().into_bytes();
            let mut frame = vec![0x81];
            match payload.len() {
                n if n < 126 => frame.push(0x80 | n as u8),
                n if n < 65536 => {
                    frame.push(0x80 | 126);
                    frame.extend((n as u16).to_be_bytes());
                }
                n => {
                    frame.push(0x80 | 127);
                    frame.extend((n as u64).to_be_bytes());
                }
            }
            // A zero mask leaves the payload as it is.
            frame.extend([0; 4]);
            frame.extend(payload);
            self.stream.write_all(&frame).await.unwrap();
        }
        /// The next text frame, or None once the server closes.
        async fn receive(&mut self) -> Option<Value> {
            loop {
                let mut head = [0u8; 2];
                self.stream.read_exact(&mut head).await.ok()?;
                let length = match head[1] & 0x7f {
                    126 => {
                        let mut n = [0u8; 2];
                        self.stream.read_exact(&mut n).await.ok()?;
                        u16::from_be_bytes(n) as usize
                    }
                    127 => {
                        let mut n = [0u8; 8];
                        self.stream.read_exact(&mut n).await.ok()?;
                        u64::from_be_bytes(n) as usize
                    }
                    n => n as usize,
                };
                let mut payload = vec![0u8; length];
                self.stream.read_exact(&mut payload).await.ok()?;
                match head[0] & 0x0f {
                    0x1 => return serde_json::from_slice(&payload).ok(),
                    0x8 => return None,
                    _ => {}
                }
            }
        }
        async fn answer(&mut self, frame: &Value, data: Value) {
            self.send(json!({"echo":frame["echo"],"status":"ok","retcode":0,"data":data}))
                .await;
        }
    }

    async fn until(what: &str, within: Duration, mut ready: impl FnMut() -> bool) {
        let deadline = Instant::now() + within;
        while !ready() {
            assert!(Instant::now() < deadline, "{what}");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    async fn online(f: &Fixture, key: &str) -> (Client, u64) {
        let client = Client::connect(f.address, key)
            .await
            .expect("current key admitted");
        until("connection registered", Duration::from_secs(5), || {
            f.hub.session(STAGE).is_some()
        })
        .await;
        (client, f.hub.session(STAGE).unwrap())
    }

    async fn rotate(f: &Fixture) {
        f.hub
            .operator(Action::Rotate {
                bot: "100".into(),
                file: "qq-keys/100.next".into(),
            })
            .await
            .unwrap();
    }

    /// The candidate with the staged key, after it has proved it is the Bot.
    async fn candidate(f: &Fixture) -> Client {
        let mut new = Client::connect(f.address, SECOND)
            .await
            .expect("staged key admitted");
        let login = new.receive().await.expect("identity asked");
        assert_eq!(login["action"], "get_login_info");
        new.answer(&login, json!({"user_id":100})).await;
        new
    }

    /// Requests that fill a peer's socket once it stops reading, and leave the rest queued.
    fn fill(hub: &Hub, count: usize) -> Vec<tokio::task::JoinHandle<Result<Value>>> {
        let padding = "x".repeat(1 << 20);
        (0..count)
            .map(|_| {
                let hub = hub.clone();
                let padding = padding.clone();
                tokio::spawn(async move {
                    hub.request(STAGE, "get_status", json!({"padding":padding}))
                        .await
                })
            })
            .collect()
    }

    /// B1: while the switch cannot take the topology nothing of it shows, and once it has, a new
    /// request reaches the new connection and never the replaced one.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn the_key_and_the_outbound_route_switch_at_one_point() {
        let f = fixture().await;
        let (mut old, replaced) = online(&f, FIRST).await;
        rotate(&f).await;
        // A group control holds the topology while it reads membership.
        let held = f.inner.topology.read().await;
        let mut new = candidate(&f).await;
        tokio::time::sleep(Duration::from_millis(300)).await;
        let routed = f.inner.active.lock().unwrap()["100"].generation;
        assert_eq!(
            f.inner.credentials.generation("100"),
            routed,
            "the Bot moved to a generation its outbound route does not serve"
        );
        assert_eq!(
            std::fs::read_to_string(f.data.join("qq-keys/100.key"))
                .unwrap()
                .trim(),
            FIRST,
            "the key file switched before the outbound route"
        );
        drop(held);
        until("the switch registers", Duration::from_secs(5), || {
            f.hub.session(STAGE).is_some_and(|s| s != replaced)
        })
        .await;
        assert_eq!(f.inner.credentials.generation("100"), 2);
        let hub = f.hub.clone();
        let request =
            tokio::spawn(async move { hub.request(STAGE, "get_status", json!({})).await });
        let frame = new.receive().await.expect("request on the new connection");
        assert_eq!(frame["action"], "get_status");
        new.answer(&frame, json!({})).await;
        request.await.unwrap().unwrap();
        assert!(
            !matches!(
                tokio::time::timeout(Duration::from_millis(300), old.receive()).await,
                Ok(Some(_))
            ),
            "the replaced connection carried a request made after the switch"
        );
    }

    /// B1: requests still queued on a connection when the switch replaces it never reach its wire.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_replaced_connection_sends_nothing_still_queued() {
        let f = fixture().await;
        let (mut old, replaced) = online(&f, FIRST).await;
        let queued = fill(&f.hub, 24);
        tokio::time::sleep(Duration::from_millis(500)).await;
        rotate(&f).await;
        let _new = candidate(&f).await;
        until("the switch registers", Duration::from_secs(5), || {
            f.hub.session(STAGE).is_some_and(|s| s != replaced)
        })
        .await;
        // The old peer reads again: only what its wire carried before the switch arrives.
        let mut carried = 0;
        while let Ok(Some(frame)) =
            tokio::time::timeout(Duration::from_millis(500), old.receive()).await
        {
            carried += usize::from(frame["action"] == "get_status");
        }
        assert!(
            carried < queued.len(),
            "the replaced connection sent all {carried} requests queued at the switch"
        );
        for request in queued {
            let _ = request.await;
        }
    }

    /// B2: the drain counts from the replacement and bounds a write its peer never takes.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_replaced_connection_closes_by_its_drain_deadline() {
        let f = fixture().await;
        let (_old, replaced) = online(&f, FIRST).await;
        let _queued = fill(&f.hub, 24);
        tokio::time::sleep(Duration::from_millis(500)).await;
        rotate(&f).await;
        let _new = candidate(&f).await;
        until("the switch registers", Duration::from_secs(5), || {
            f.hub.session(STAGE).is_some_and(|s| s != replaced)
        })
        .await;
        until(
            "the replaced connection outlived its drain deadline",
            DRAIN + Duration::from_millis(700),
            || !f.inner.retired.lock().unwrap().contains_key(&replaced),
        )
        .await;
    }

    /// r2 B12: an old peer that stops reading blocks the connection's next write. An ACK it sends for a
    /// request it already took still settles while the connection drains.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn an_ack_that_arrives_while_a_write_is_blocked_still_settles() {
        let f = fixture().await;
        let (mut old, replaced) = online(&f, FIRST).await;
        let hub = f.hub.clone();
        let request =
            tokio::spawn(async move { hub.request(STAGE, "get_status", json!({})).await });
        let asked = old
            .receive()
            .await
            .expect("the request reaches the old connection");
        assert_eq!(asked["action"], "get_status");
        let _queued = fill(&f.hub, 24);
        tokio::time::sleep(Duration::from_millis(500)).await;
        rotate(&f).await;
        let _new = candidate(&f).await;
        until("the switch registers", Duration::from_secs(5), || {
            f.hub.session(STAGE).is_some_and(|s| s != replaced)
        })
        .await;
        old.answer(&asked, json!({"online":true})).await;
        let settled = tokio::time::timeout(Duration::from_secs(3), request).await;
        assert!(
            matches!(settled, Ok(Ok(Ok(_)))),
            "an ACK that arrived while a write was blocked was dropped: {settled:?}"
        );
    }

    /// A private message from person 200 to Bot 100 and its execution's send `reply`, not yet
    /// dispatched.
    async fn private_send(f: &Fixture) {
        let mut db = sqlx::SqliteConnection::connect_with(
            &SqliteConnectOptions::new().filename(f.data.join("core.sqlite")),
        )
        .await
        .unwrap();
        sqlx::raw_sql(
            "INSERT INTO persons(id) VALUES('00000000-0000-4000-8000-000000000072');
             INSERT INTO accounts(id,platform,namespace,native) VALUES('switch-human','qq','switch','200');
             INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed)
             VALUES('switch-human-stage','switch-human','00000000-0000-4000-8000-000000000072','person','active',1);
             INSERT INTO entries(id,scope,actor_stage,bot_stage) VALUES('switch-private','private','switch-human-stage','switch-stage');
             INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
             VALUES(1,'scope','key','switch-private','switch-human','00000000-0000-4000-8000-000000000072','switch-human-stage',
                    'switch-stage',1,'{\"kind\":\"message\",\"text\":\"hi\",\"reply_bot\":\"100\"}','[]');
             INSERT INTO accepted_sources VALUES(1);
             INSERT INTO executions(id,source,original_actor,state) VALUES('exec',1,'00000000-0000-4000-8000-000000000072','running');
             INSERT INTO operations(namespace,operation_id,action,target,payload,state)
             VALUES('exec','reply','external','send','{\"text\":\"hello\"}','intent');",
        )
        .execute(&mut db)
        .await
        .unwrap();
        db.close().await.unwrap();
    }

    /// r3 B9: a send refused before its frame was enqueued, here because the receiver is busy, leaves
    /// nothing uncertain: its part goes back to prepared and sends once the receiver is free.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_send_that_never_left_the_process_is_not_unknown() {
        let f = fixture().await;
        private_send(&f).await;
        let (mut peer, _) = online(&f, FIRST).await;
        // 32 requests the peer takes and never answers keep the receiver busy.
        let busy: Vec<_> = (0..32)
            .map(|_| {
                let hub = f.hub.clone();
                tokio::spawn(async move { hub.request(STAGE, "get_status", json!({})).await })
            })
            .collect();
        for _ in 0..32 {
            peer.receive()
                .await
                .expect("the busy request reaches the peer");
        }
        let actor = "00000000-0000-4000-8000-000000000072";
        let refused = crate::social::deliver(&f.inner.store, &f.hub, "exec", "reply", actor).await;
        let mut db = f.inner.store.readers().acquire().await.unwrap();
        let (part, child): (String, String) = sqlx::query_as(
            "SELECT p.state,o.state FROM social_parts p JOIN operations o ON o.namespace=p.namespace AND o.operation_id=p.child
             WHERE p.namespace='exec' AND p.operation_id='reply'",
        )
        .fetch_one(&mut *db)
        .await
        .unwrap();
        assert_eq!(
            (part.as_str(), child.as_str()),
            ("prepared", "intent"),
            "a send refused before it was enqueued was left {part}/{child} ({refused:?})"
        );
        for request in busy {
            let _ = request.await;
        }
        let hub = f.hub.clone();
        let store = f.inner.store.clone();
        let sent = tokio::spawn(async move {
            crate::social::deliver(&store, &hub, "exec", "reply", actor).await
        });
        let frame = peer
            .receive()
            .await
            .expect("the send leaves once the receiver is free");
        assert_eq!(frame["action"], "send_private_msg");
        peer.answer(&frame, json!({"message_id":7201})).await;
        let receipt = sent.await.unwrap().unwrap();
        assert_eq!(receipt["state"], "confirmed", "{receipt}");
    }

    /// r3 B9: a request bound to a connection the switch replaced is refused before its frame is
    /// queued, and says so by its type, so a send can tell it from one that left.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_request_for_a_replaced_connection_is_not_enqueued() {
        let f = fixture().await;
        let (_old, replaced) = online(&f, FIRST).await;
        rotate(&f).await;
        let _new = candidate(&f).await;
        until("the switch registers", Duration::from_secs(5), || {
            f.hub.session(STAGE).is_some_and(|s| s != replaced)
        })
        .await;
        let refused = f
            .hub
            .request_bound(
                STAGE,
                "get_status",
                json!({}),
                Some((replaced, "social:replaced")),
            )
            .await;
        assert!(
            refused.is_err_and(|e| e.is::<NotEnqueued>()),
            "a request for a replaced connection was not told apart as never enqueued"
        );
    }

    /// A connection whose peer is gone without a word holds its place until its heartbeat's deadline and no
    /// longer: by itself, and before that for the next connection of the same Bot.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_connection_silent_past_its_heartbeat_loses_its_place() {
        let f = fixture().await;
        let (mut first, before) = online(&f, FIRST).await;
        let late = |snow: bool, beats: bool| {
            let mut active = f.inner.active.lock().unwrap();
            active
                .get_mut("100")
                .unwrap()
                .health
                .late_for_test(snow, beats);
        };
        // As SnowLuma's, which no other connection replaces while it is alive.
        late(true, false);
        let _second = Client::connect(f.address, FIRST).await.expect("admitted");
        until(
            "the next connection registers",
            Duration::from_secs(5),
            || f.hub.session(STAGE).is_some_and(|s| s != before),
        )
        .await;
        assert!(first.receive().await.is_none(), "the lost connection stays");
        // One that sent a heartbeat and then none leaves by itself.
        late(true, true);
        until(
            "a silent connection keeps its place",
            Duration::from_secs(5),
            || f.hub.session(STAGE).is_none(),
        )
        .await;
    }

    /// B2: a candidate that never says who it is is refused by the deadline counted from its
    /// admission, and the Bot stays where it was.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_silent_candidate_is_refused_by_its_identity_deadline() {
        let f = fixture().await;
        let (_old, _) = online(&f, FIRST).await;
        rotate(&f).await;
        let mut silent = Client::connect(f.address, SECOND)
            .await
            .expect("staged key admitted");
        assert_eq!(silent.receive().await.unwrap()["action"], "get_login_info");
        until(
            "the silent candidate outlived its identity deadline",
            Duration::from_millis(3600),
            || f.inner.credentials.status("100").unwrap()["last_switch"] == "identity_unverified",
        )
        .await;
        assert_eq!(f.inner.credentials.generation("100"), 1);
    }
}
