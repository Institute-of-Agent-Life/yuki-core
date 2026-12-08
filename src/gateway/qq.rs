mod actions;
mod activity;
mod credentials;
mod frame;
pub(crate) fn native_id(v: &serde_json::Value) -> Option<String> {
    frame::id(v)
}
mod projection;
mod recovery;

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
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};
use tokio::sync::{mpsc, watch};

/// How long a connection a verified key switch replaced keeps settling its own receipts: long enough
/// for a send already on its wire, bounded so a replaced connection never lingers.
const DRAIN: Duration = Duration::from_secs(30);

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
pub struct Hub(Option<Arc<Inner>>);
struct Inner {
    reply: crate::social::split::Limits,
    store: Store,
    namespace: String,
    designated: String,
    groups: HashMap<String, GroupPolicy>,
    bots: HashMap<String, Bot>,
    credentials: Credentials,
    shared: Option<Shared>,
    topology: tokio::sync::RwLock<()>,
    active: Mutex<HashMap<String, Peer>>,
    /// Connections a verified key switch replaced, by session: each settles only its own
    /// in-flight receipts until it closes or drains, and none of its events is accepted.
    retired: Mutex<HashMap<u64, Peer>>,
    next: AtomicU64,
}
#[derive(Clone, Copy, PartialEq)]
enum Phase {
    Live,
    Draining,
    Closed,
}
struct Peer {
    session: u64,
    generation: u64,
    tx: mpsc::Sender<String>,
    cancel: watch::Sender<Phase>,
    echoes: HashSet<String>,
    probes: HashMap<String, tokio::sync::oneshot::Sender<Value>>,
    matched: u64,
    leases: HashMap<String, activity::Leases>,
}

impl Hub {
    pub(crate) fn connected(&self) -> bool {
        self.0.as_ref().is_some_and(|inner| {
            inner
                .active
                .lock()
                .expect("gateway sessions")
                .values()
                .any(|p| !p.tx.is_closed() && *p.cancel.borrow() == Phase::Live)
        })
    }
    pub async fn new(store: Store, config: Option<Config>, data: &Path) -> Result<Self> {
        let Some(config) = config else {
            store
                .write(crate::store::Mutation::ParticipationQq(vec![], vec![]))
                .await?;
            return Ok(Self(None));
        };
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
        let receivers = bots.values().map(|bot| bot.stage.clone()).collect();
        let groups = config
            .groups
            .iter()
            .map(|(group, policy)| {
                (
                    config.namespace.clone(),
                    group.clone(),
                    bots[&config.designated_ingress].stage.clone(),
                    !matches!(policy, GroupPolicy::Paused),
                )
            })
            .collect();
        store
            .write(crate::store::Mutation::ParticipationQq(receivers, groups))
            .await?;
        for (group, policy) in &config.groups {
            if matches!(policy, GroupPolicy::Paused) {
                store
                    .write(crate::store::Mutation::SeedPausedGroup(
                        config.namespace.clone(),
                        group.clone(),
                        bots[&config.designated_ingress].stage.clone(),
                    ))
                    .await?;
            }
        }
        let first: i64 = sqlx::query_scalar("SELECT abs(random() % 4611686018427387904)+1")
            .fetch_one(store.readers())
            .await?;
        Ok(Self(Some(Arc::new(Inner {
            reply: config.reply,
            store,
            namespace: config.namespace,
            designated: config.designated_ingress,
            groups: config.groups,
            bots,
            credentials,
            shared,
            topology: tokio::sync::RwLock::new(()),
            active: Mutex::new(HashMap::new()),
            retired: Mutex::new(HashMap::new()),
            next: AtomicU64::new(first as u64),
        }))))
    }
    pub fn shutdown(&self) {
        if let Some(inner) = &self.0 {
            let active = inner.active.lock().unwrap();
            let retired = inner.retired.lock().unwrap();
            for peer in active.values().chain(retired.values()) {
                let _ = peer.cancel.send(Phase::Closed);
            }
        }
    }

    pub fn router(&self) -> Router {
        if self.0.is_none() {
            return Router::new();
        }
        Router::new()
            .route("/onebot/{bot}", get(upgrade))
            .with_state(self.clone())
    }
    pub async fn operator(&self, action: Action) -> Result<Value> {
        let inner = self.0.as_ref().ok_or("QQ not configured")?;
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
            } => activity::change(inner, event, lease, begin).await,
            Action::Rotate { bot, file } => inner.credentials.stage(&bot, &file),
        }
    }
}

async fn upgrade(
    State(hub): State<Hub>,
    RoutePath(bot): RoutePath<String>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    let Some(inner) = hub.0 else {
        return StatusCode::NOT_FOUND.into_response();
    };
    if !inner.bots.contains_key(&bot) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let admission = headers
        .get("authorization")
        .and_then(|h| h.to_str().ok())
        .and_then(|h| h.strip_prefix("Bearer "))
        .map_or(Admission::Refused, |key| inner.credentials.admit(&bot, key));
    if matches!(admission, Admission::Refused)
        || headers.get("x-self-id").and_then(|v| v.to_str().ok()) != Some(&bot)
        || headers.get("x-client-role").and_then(|v| v.to_str().ok()) != Some("Universal")
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    ws.max_message_size(1024 * 1024)
        .on_upgrade(move |socket| admitted(inner, bot, socket, admission))
}

/// A connection with a staged key first proves it is the Bot; nothing it sends before that counts.
async fn identity(bot: &str, session: u64, socket: &mut WebSocket) -> Result<bool> {
    let echo = format!("identity-{session}");
    let ask = json!({"action":"get_login_info","params":{},"echo":echo});
    socket.send(Message::Text(ask.to_string().into())).await?;
    tokio::time::timeout(Duration::from_secs(3), login(bot, &echo, socket)).await?
}

async fn login(bot: &str, echo: &str, socket: &mut WebSocket) -> Result<bool> {
    loop {
        match socket.recv().await {
            Some(Ok(Message::Text(raw))) => {
                let packet: Value = serde_json::from_str(&raw)?;
                if packet["echo"] == echo {
                    return Ok(packet["status"] == "ok"
                        && packet["retcode"] == 0
                        && frame::id(&packet["data"]["user_id"]).as_deref() == Some(bot));
                }
            }
            Some(Ok(Message::Ping(bytes))) => socket.send(Message::Pong(bytes)).await?,
            Some(Ok(_)) => {}
            _ => return Err("connection closed before its identity".into()),
        }
    }
}

async fn admitted(inner: Arc<Inner>, bot: String, mut socket: WebSocket, admission: Admission) {
    let session = inner.next.fetch_add(1, Ordering::Relaxed);
    let generation = match admission {
        Admission::Current(generation) => generation,
        Admission::Candidate(key) => {
            let promoted = match identity(&bot, session, &mut socket).await {
                Ok(true) => inner.credentials.promote(&bot, &key).ok(),
                Ok(false) => {
                    inner.credentials.refuse(&bot, &key, "identity_mismatch");
                    None
                }
                Err(_) => {
                    inner.credentials.refuse(&bot, &key, "identity_unverified");
                    None
                }
            };
            let Some(generation) = promoted else {
                let _ = socket.send(Message::Close(None)).await;
                return;
            };
            generation
        }
        Admission::Refused => return,
    };
    connection(inner, bot, socket, session, generation).await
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
        } else if peer.echoes.remove(echo) {
            peer.matched += 1;
        }
    }
}

async fn connection(
    inner: Arc<Inner>,
    bot: String,
    mut socket: WebSocket,
    session: u64,
    generation: u64,
) {
    let (tx, mut outgoing) = mpsc::channel(32);
    let (cancel, mut cancelled) = watch::channel(Phase::Live);
    let registering = inner.topology.write().await;
    let registered = {
        let mut active = inner.active.lock().unwrap();
        // A connection admitted under a key the Bot has since left never displaces a newer one.
        let stale = generation != inner.credentials.generation(&bot)
            || active.get(&bot).is_some_and(|p| p.generation > generation);
        if !stale {
            let peer = Peer {
                session,
                generation,
                tx,
                cancel,
                echoes: HashSet::new(),
                probes: HashMap::new(),
                matched: 0,
                leases: HashMap::new(),
            };
            if let Some(old) = active.insert(bot.clone(), peer) {
                if old.generation < generation {
                    // The replaced key's connection still owns the receipts of what it sent.
                    let _ = old.cancel.send(Phase::Draining);
                    inner.retired.lock().unwrap().insert(old.session, old);
                } else {
                    let _ = old.cancel.send(Phase::Closed);
                }
            }
        }
        !stale
    };
    drop(registering);
    if !registered {
        let _ = socket.send(Message::Close(None)).await;
        return;
    }
    let mut controls = tokio::task::JoinSet::new();
    let mut refresh = tokio::time::interval(Duration::from_secs(4));
    refresh.tick().await;
    let drain = tokio::time::sleep(DRAIN);
    tokio::pin!(drain);
    let mut draining = false;
    loop {
        tokio::select! {
            biased;
            changed=cancelled.changed()=>{
                let phase=*cancelled.borrow();
                match (changed, phase) {
                    (Ok(()), Phase::Draining) => {
                        draining = true;
                        drain.as_mut().reset(tokio::time::Instant::now() + DRAIN);
                    }
                    (Ok(()), Phase::Live) => {}
                    _ => break,
                }
            },
            _=&mut drain, if draining=>break,
            message=socket.recv()=>match message{
                Some(Ok(Message::Text(raw)))=>{
                    let Ok(packet)=serde_json::from_str::<Value>(&raw)else{break};
                    if packet.get("post_type").is_some(){
                        if frame::id(&packet["self_id"]).as_deref()!=Some(&bot){break}
                        if inner.credentials.generation(&bot)!=generation{
                            inner.credentials.late(&bot);
                            continue;
                        }
                        if let Some(control)=recovery::command(&packet,&bot){
                            if controls.len()<8 {controls.spawn(recovery::handle(inner.clone(),bot.clone(),session,packet,control));}
                            continue;
                        }
                        if frame::receive(&inner,&bot,&packet).await.is_err(){break}
                    }else if let Some(echo)=packet["echo"].as_str(){
                        if let Some(child)=echo.strip_prefix("social:") && packet["retcode"].as_i64().is_some() {
                            // Commit the original physical receipt even if its in-memory waiter timed out.
                            let change=crate::social::Change::GatewayReply(inner.bots[&bot].stage.clone(),session,child.to_owned(),packet.clone());
                            let _=inner.store.write(crate::store::Mutation::Social(Box::new(change))).await;
                        }
                        if let Some(child)=echo.strip_prefix("social-recall:") && packet["retcode"].as_i64().is_some(){
                            let change=crate::social::Change::GatewayRecall(inner.bots[&bot].stage.clone(),session,child.to_owned(),packet.clone());
                            let _=inner.store.write(crate::store::Mutation::Social(Box::new(change))).await;
                        }
                        if packet.get("retcode").is_some(){
                            answered(&inner,&bot,session,echo,packet.clone());
                        }
                    }
                },
                Some(Ok(Message::Ping(bytes)))=>{if socket.send(Message::Pong(bytes)).await.is_err(){break}},
                Some(Ok(Message::Pong(_)))=>{},
                _=>break,
            },
            _=controls.join_next(), if !controls.is_empty()=>{},
            Some(body)=outgoing.recv()=>if socket.send(Message::Text(body.into())).await.is_err(){break},
            _=refresh.tick()=>activity::refresh(&inner,&bot,session).await,
        }
    }
    {
        let _unregister = inner.topology.write().await;
        let mut active = inner.active.lock().unwrap();
        if active.get(&bot).is_some_and(|p| p.session == session) {
            active.remove(&bot);
        }
        inner.retired.lock().unwrap().remove(&session);
    }
    let _ = socket.send(Message::Close(None)).await;
}
