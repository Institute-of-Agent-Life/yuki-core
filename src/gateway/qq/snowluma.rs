use super::{
    Admission, Hub, Inner, Join, credentials,
    early::{self, Gap, Missed},
    frame,
};
use crate::{Result, gateway::health::Owner, ingress::group_recovery};
use axum::{
    Json, Router,
    extract::{
        State,
        ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade},
    },
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use serde_json::{Value, json};
use std::{
    collections::{BTreeSet, HashMap, HashSet},
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use tokio::sync::Notify;

/// Where SnowLuma connects to.
pub(crate) const PATH: &str = "/onebot/v11/snowluma/ws";

#[derive(Clone)]
struct Endpoint {
    hub: Hub,
    key: Option<credentials::Key>,
}

pub(super) fn routes(hub: Hub) -> Router {
    let key = crate::settings::get()
        .qq
        .token
        .as_deref()
        .map(credentials::digest);
    let mut router = Router::new().route("/onebot/v11/snowluma/lifecycle-state", get(lifecycle));
    if key.is_some() {
        router = router
            .route(PATH, get(upgrade))
            .route("/onebot/v11/snowluma/ws/", get(upgrade));
    }
    router.with_state(Endpoint { hub, key })
}

impl Endpoint {
    fn bearer<'a>(&self, headers: &'a HeaderMap) -> Option<&'a str> {
        let all = headers.get_all("authorization");
        let mut values = all.iter();
        let (scheme, token) = values.next()?.to_str().ok()?.split_once(' ')?;
        let token = token.trim();
        (values.next().is_none()
            && scheme.eq_ignore_ascii_case("bearer")
            && !token.is_empty()
            && credentials::same(&credentials::digest(token), self.key.as_ref()?))
        .then_some(token)
    }
}

async fn lifecycle(State(endpoint): State<Endpoint>, headers: HeaderMap) -> Response {
    if endpoint.bearer(&headers).is_none() {
        return (
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail":"unauthorized"})),
        )
            .into_response();
    }
    let Some(inner) = endpoint.hub.inner() else {
        // A deployment that waits for its Bot is up, as upstream's is before the first connection.
        if endpoint.hub.0.adoption.is_some() {
            return Json(offline()).into_response();
        }
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"detail":"unavailable"})),
        )
            .into_response();
    };
    Json(inner.monitor.state(inner)).into_response()
}

fn offline() -> Value {
    json!({"connected":false,"online":false,"good":false,"in_flight_count":0,"quiet_seconds":86400.0,
        "display_active":crate::host::personal::snowluma_display::active()})
}

pub(super) async fn refuse(mut socket: WebSocket, reason: &'static str) {
    let close = Message::Close(Some(CloseFrame {
        code: 1008,
        reason: reason.into(),
    }));
    let _ = tokio::time::timeout(Duration::from_secs(1), socket.send(close)).await;
}

async fn upgrade(
    State(endpoint): State<Endpoint>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    let ws = ws.max_message_size(1024 * 1024);
    let Some(token) = endpoint.bearer(&headers) else {
        let reason = if headers.contains_key("authorization") {
            "Authorization Header is invalid"
        } else {
            "Missing Authorization Header"
        };
        return ws.on_upgrade(move |socket| refuse(socket, reason));
    };
    let Some(inner) = endpoint.hub.inner().cloned() else {
        if endpoint.hub.0.adoption.is_some() {
            let token = token.to_owned();
            return super::adopt::upgrade(endpoint.hub, token, &headers, ws);
        }
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    };
    let bot = super::claimed(&headers).unwrap_or_default();
    // The process token must also belong to the registered Bot. It cannot
    // bypass a per-Bot key or activate a staged credential without proof.
    let Admission::Current(generation) = inner.credentials.admit(&bot, token) else {
        return ws.on_upgrade(|socket| refuse(socket, "unavailable"));
    };
    if headers.get_all("x-self-id").iter().count() != 1 {
        return ws.on_upgrade(|socket| refuse(socket, "invalid self id"));
    }
    ws.on_upgrade(move |socket| async move {
        if inner.adopted {
            return super::adopt::again(inner, bot, socket, generation).await;
        }
        let session = inner
            .next
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let join = (session, Join::Snow(generation));
        super::connection(inner, bot, socket, Vec::new(), join).await;
    })
}

/// Whether this deployment brings its own SnowLuma.
pub(super) fn configured() -> bool {
    std::env::var("COMPOSE_PROFILES").is_ok_and(|profiles| {
        profiles
            .split(',')
            .any(|name| name.trim().eq_ignore_ascii_case("snowluma"))
    }) || crate::host::personal::snowluma_display::configured()
}

pub(super) struct Health {
    pub(super) snow: bool,
    online: bool,
    good: bool,
    /// When anything last came.
    last: Instant,
    /// When its peer last said how it is, or when it connected. Messages do not count, as upstream has it.
    beat: Instant,
    stale_after: Duration,
    /// Its peer sends heartbeats, so their absence says something.
    beats: bool,
    /// When it was last well, in seconds.
    success: i64,
    /// Told each time it is well again after it said that it was not.
    recovered: Arc<Notify>,
}

impl Health {
    /// No heartbeat came for longer than they are apart, or none within the shortest deadline. SnowLuma sends
    /// them, and a connection of an `adopted` Bot holds its place against the next one only that long.
    pub(super) fn silent(&self, adopted: bool) -> bool {
        (self.snow || self.beats || adopted) && self.beat.elapsed() >= self.stale_after
    }
    #[cfg(test)]
    pub(super) fn late_for_test(&mut self, snow: bool, beats: bool) {
        (self.snow, self.beats, self.stale_after) = (snow, beats, Duration::ZERO);
    }
    pub(super) fn new(snow: bool) -> Self {
        Self {
            snow,
            online: true,
            good: true,
            last: Instant::now(),
            beat: Instant::now(),
            stale_after: Duration::from_secs(75),
            beats: false,
            success: now(),
            recovered: Arc::default(),
        }
    }
}

#[derive(Default)]
struct Activity {
    in_flight: usize,
    last: Option<Instant>,
    /// Since when messages can be missing. None: since the last one before this process, which no connection has
    /// caught up on yet.
    disconnected: HashMap<String, Option<i64>>,
}

pub(super) struct Monitor {
    activity: Arc<Mutex<Activity>>,
    /// The last time a connection that is gone was well, once there was one.
    gone: Mutex<Option<i64>>,
    pub(super) missed: Arc<Missed>,
    max_age: i64,
    started: i64,
}

impl Monitor {
    pub(super) fn new() -> Self {
        Self {
            activity: Arc::default(),
            gone: Mutex::default(),
            missed: Arc::default(),
            max_age: crate::settings::get().qq.catchup_seconds,
            started: now_millis(),
        }
    }

    fn disconnected(&self, bot: &str) {
        self.disconnected_at(bot, now());
    }

    /// A connection that is gone was gone since the last thing it said.
    pub(super) fn lost(&self, bot: &str, health: &Health) {
        {
            let mut gone = self.gone.lock().unwrap();
            *gone = (*gone).max(Some(health.success));
        }
        let quiet = i64::try_from(health.last.elapsed().as_secs()).unwrap_or(i64::MAX);
        self.disconnected_at(bot, now().saturating_sub(quiet));
    }

    fn disconnected_at(&self, bot: &str, at: i64) {
        self.activity
            .lock()
            .unwrap()
            .disconnected
            .entry(bot.to_owned())
            .or_insert(Some(at));
    }

    /// Until it is through, a connection that ends does not make what came before it older than it was.
    fn begin(&self, bot: &str) {
        let mut activity = self.activity.lock().unwrap();
        activity.disconnected.entry(bot.to_owned()).or_default();
    }

    /// Upstream's `OneBotConnectionMonitor.health`. None before the first connection.
    pub(super) fn health(&self, inner: &Inner) -> Option<Owner> {
        let active = inner.active.lock().unwrap();
        let gone = *self.gone.lock().unwrap();
        if active.is_empty() {
            return gone.map(|success| Owner {
                enabled: true,
                running: false,
                healthy: Some(false),
                error: Some("disconnected"),
                success: Some(success),
            });
        }
        let any = |wrong: fn(&Health) -> bool| active.values().any(|peer| wrong(&peer.health));
        let error = if any(|h| !h.online) {
            Some("qq_offline")
        } else if any(|h| !h.good) {
            Some("snowluma_receive_stalled")
        } else if any(|h| h.beat.elapsed() > h.stale_after) {
            Some("heartbeat_stale")
        } else {
            None
        };
        Some(Owner {
            enabled: true,
            running: true,
            healthy: Some(error.is_none()),
            error,
            success: active.values().map(|peer| peer.health.success).max(),
        })
    }

    fn state(&self, inner: &Inner) -> Value {
        let active = inner.active.lock().unwrap();
        let activity = self.activity.lock().unwrap();
        let connected = !active.is_empty();
        let online = connected && active.values().all(|p| p.health.online);
        let good = online
            && active
                .values()
                .all(|p| p.health.good && p.health.beat.elapsed() < p.health.stale_after);
        let retired = inner.retired.lock().unwrap();
        let pending: usize = active
            .values()
            .chain(retired.values())
            .map(|p| {
                p.probes
                    .iter()
                    .filter(|(key, tx)| !key.starts_with("catchup-") && !tx.is_closed())
                    .count()
            })
            .sum();
        let quiet = activity.last.map_or(86400.0, |t| t.elapsed().as_secs_f64());
        json!({"connected":connected,"online":online,"good":good,
               "in_flight_count":activity.in_flight+pending,
               "quiet_seconds":(quiet*100.0).round()/100.0,"display_active":crate::host::personal::snowluma_display::active()})
    }
}

pub(super) struct Handling(Arc<Mutex<Activity>>);
impl Drop for Handling {
    fn drop(&mut self) {
        let mut activity = self.0.lock().unwrap();
        activity.in_flight -= 1;
        activity.last = Some(Instant::now());
    }
}

const MOMENT: Duration = Duration::from_secs(1);
const PATIENCE: Duration = Duration::from_secs(5);

/// Something came from this connection, whatever it is.
pub(super) fn heard(inner: &Inner, bot: &str, session: u64) {
    let mut active = inner.active.lock().unwrap();
    if let Some(peer) = active.get_mut(bot).filter(|p| p.session == session) {
        peer.health.last = Instant::now();
    }
}

/// Resolves when a connection that sent heartbeats is past the deadline of the next one and, where it still says
/// other things, does not answer how it is either: upstream's `_probe_status_api`. Its caller then takes its place
/// away under the topology lock.
pub(super) async fn expired(inner: &Inner, bot: &str, session: u64) {
    loop {
        let wait = {
            let active = inner.active.lock().unwrap();
            active
                .get(bot)
                .filter(|p| p.session == session && p.health.beats)
                .map(|p| {
                    let health = &p.health;
                    let left = health.stale_after.saturating_sub(health.beat.elapsed());
                    (left, health.last.elapsed() < health.stale_after)
                })
        };
        match wait {
            Some((Duration::ZERO, false)) => return,
            Some((Duration::ZERO, true)) => {
                match probe(inner, bot, session, "get_status", json!({})).await {
                    Ok(status) if status["status"] == "ok" => {
                        beat(inner, bot, session, &status["data"])
                    }
                    _ => return,
                }
            }
            // A deadline that is shortened later is seen within a second.
            wait => tokio::time::sleep(wait.map_or(MOMENT, |(left, _)| left.min(MOMENT))).await,
        }
    }
}

fn beat(inner: &Inner, bot: &str, session: u64, status: &Value) {
    let mut active = inner.active.lock().unwrap();
    if let Some(peer) = active.get_mut(bot).filter(|p| p.session == session) {
        let h = &mut peer.health;
        let well = h.online && h.good;
        h.beat = Instant::now();
        h.online = status["online"].as_bool().unwrap_or(h.online);
        h.good = status["good"].as_bool().unwrap_or(h.good);
        if !h.online || !h.good {
            inner.monitor.disconnected(bot);
        } else {
            h.success = now();
            if !well {
                h.recovered.notify_one();
            }
        }
    }
}

pub(super) fn observe(inner: &Inner, bot: &str, session: u64, packet: &Value) -> Option<Handling> {
    if packet["post_type"] == "meta_event" {
        let mut active = inner.active.lock().unwrap();
        let h = &mut active.get_mut(bot).filter(|p| p.session == session)?.health;
        if let Some(interval) = packet["interval"].as_u64().filter(|v| *v > 0) {
            h.beats = true;
            h.stale_after =
                Duration::from_millis(interval.saturating_mul(5) / 2).max(Duration::from_secs(75));
        }
        drop(active);
        beat(inner, bot, session, &packet["status"]);
        return None;
    }
    if packet["post_type"] == "notice" && packet["notice_type"] == "bot_status" {
        let said = &packet["sub_type"];
        if said == "online" || said == "offline" {
            beat(inner, bot, session, &json!({"online":said == "online"}));
        }
        return None;
    }
    let active = inner.active.lock().unwrap();
    active.get(bot).filter(|p| p.session == session)?;
    let mut activity = inner.monitor.activity.lock().unwrap();
    activity.last = Some(Instant::now());
    activity.in_flight += 1;
    Some(Handling(inner.monitor.activity.clone()))
}

pub(super) fn now() -> i64 {
    now_millis() / 1000
}

pub(super) fn now_millis() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        .try_into()
        .unwrap_or(i64::MAX)
}

struct Target {
    /// How many of its last messages are asked for.
    count: usize,
    id: i64,
    group: bool,
    since: i64,
}

impl Target {
    fn accepts(&self, packet: &Value, bot: &str, until: i64) -> bool {
        let scope = if self.group { "group" } else { "private" };
        let field = if self.group { "group_id" } else { "user_id" };
        let Some(sender) = frame::user(&packet["user_id"]) else {
            return false;
        };
        packet["time"]
            .as_i64()
            .is_some_and(|t| (self.since..=until).contains(&t))
            && sender != bot
            // Upstream's `_coerce_message_event` leaves out what does not agree with itself.
            && packet["sender"].get("user_id").is_none_or(|v| frame::user(v).as_ref() == Some(&sender))
            && (packet["font"].is_null() || packet["font"] == "" || whole(&packet["font"]).is_some())
            && packet
                .get("self_id")
                .is_none_or(|v| frame::user(v).as_deref() == Some(bot))
            && packet.get("message_type").is_none_or(|v| v == scope)
            && packet.get("post_type").is_none_or(|v| v == "message")
            && frame::user(&packet[field]).as_deref() == Some(self.id.to_string().as_str())
            && frame::id(&packet["message_id"]).is_some()
            && packet.get("topic_id").is_none_or(Value::is_null)
    }
}

/// A whole number, or one written as text.
fn whole(value: &Value) -> Option<i64> {
    value
        .as_i64()
        .or_else(|| value.as_str()?.trim().parse().ok())
}

/// The messages a platform's history answer holds, in the shapes upstream's `_extract_history_items` reads.
fn listed(data: &Value) -> Option<&Vec<Value>> {
    data.as_array().or_else(|| {
        ["messages", "message_list", "list", "data"]
            .iter()
            .find_map(|key| {
                let found = &data[*key];
                found
                    .as_array()
                    .or_else(|| found["messages"].as_array())
                    .or_else(|| found["list"].as_array())
            })
    })
}

/// A message of the history with what it leaves out: its conversation is the one that was asked for, its sender may
/// stand in `sender` alone, and its text in `raw_message`.
fn filled(mut item: Value, target: &Target) -> Value {
    if !item.is_object() {
        return item;
    }
    if item.get("user_id").is_none() {
        item["user_id"] = item["sender"]["user_id"].clone();
    }
    if target.group && item.get("group_id").is_none() {
        item["group_id"] = json!(target.id);
    }
    if item["message"].is_null() {
        item["message"] = match &item["raw_message"] {
            Value::String(text) => json!(text),
            _ => json!(""),
        };
    }
    if let Some(at) = item["time"].as_f64().filter(|_| !item["time"].is_i64()) {
        item["time"] = json!(at as i64);
    }
    item
}

/// Whether it asks to be forgotten, which upstream never does again from the history.
fn forgets(item: &Value) -> bool {
    let text = match &item["message"] {
        Value::String(text) => text.clone(),
        Value::Array(parts) => parts
            .iter()
            .filter(|part| part["type"] == "text")
            .filter_map(|part| part["data"]["text"].as_str())
            .collect(),
        _ => return false,
    };
    crate::commands::command(&text).is_some_and(|line| crate::commands::starts(line, &["forgetme"]))
}

/// The groups this Bot hears, whether or not anything was ever said to it in them.
async fn groups(inner: &Inner, bot: &str) -> Result<BTreeSet<i64>> {
    let routes: Vec<(String, Option<String>, bool)> = sqlx::query_as(
        "SELECT native_group,stage,enabled AND NOT paused FROM recovered_groups WHERE namespace=?",
    )
    .bind(&inner.namespace)
    .fetch_all(inner.store.readers())
    .await?;
    let designated = bot == inner.designated;
    let mut heard: BTreeSet<&str> = inner
        .groups
        .iter()
        .filter(|(_, policy)| designated && !matches!(policy, super::GroupPolicy::Paused))
        .map(|(group, _)| group.as_str())
        .collect();
    for (group, pin, open) in &routes {
        let ours = match pin {
            Some(stage) => *stage == inner.stage(bot),
            None => designated && inner.groups.contains_key(group),
        };
        if *open && ours {
            heard.insert(group);
        } else {
            heard.remove(group.as_str());
        }
    }
    Ok(heard.iter().filter_map(|g| g.parse().ok()).collect())
}

async fn targets(inner: &Inner, bot: &str, until: i64) -> Result<Vec<Target>> {
    let stage = &inner.stage(bot);
    let lost = inner
        .monitor
        .activity
        .lock()
        .unwrap()
        .disconnected
        .get(bot)
        .copied()
        .flatten();
    let anchor: Option<i64> = match lost {
        Some(n) => Some(n),
        None => {
            sqlx::query_scalar(
                "SELECT max(occurred_at)/1000 FROM events WHERE bot_stage=? AND observed_at<?",
            )
            .bind(stage)
            .bind(inner.monitor.started)
            .fetch_one(inner.store.readers())
            .await?
        }
    };
    let Some(anchor) = anchor else {
        return Ok(Vec::new());
    };
    let since = anchor
        .saturating_sub(30)
        .max(until.saturating_sub(inner.monitor.max_age));
    let mut result: Vec<Target> = groups(inner, bot)
        .await?
        .into_iter()
        .map(|id| Target {
            count: 20,
            id,
            group: true,
            since,
        })
        .collect();
    let people: Vec<String> = sqlx::query_scalar(
        "SELECT a.native FROM entries d JOIN events e ON e.entry_id=d.id AND e.bot_stage=?1
         JOIN accepted_sources ok ON ok.event_id=e.id
         JOIN assignments s ON s.id=d.actor_stage AND s.status='active'
         JOIN accounts a ON a.id=s.account_id AND a.platform='qq' AND a.namespace=?2
         WHERE d.closed_at IS NULL AND d.topic IS NULL AND d.scope='private' AND d.bot_stage=?1
         AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
         GROUP BY d.id ORDER BY max(e.id) DESC",
    )
    .bind(stage)
    .bind(&inner.namespace)
    .fetch_all(inner.store.readers())
    .await?;
    // Only a number can be asked about, so nothing else takes a place among the fifty.
    let numbers = people.iter().filter_map(|native| {
        native
            .parse::<i64>()
            .ok()
            .filter(|id| *id > 0 && *native == id.to_string())
    });
    result.extend(numbers.take(50).map(|id| Target {
        count: 20,
        id,
        group: false,
        since,
    }));
    Ok(result)
}

/// Ask this very connection something that is no send, and wait a few seconds for its answer.
async fn probe(
    inner: &Inner,
    bot: &str,
    session: u64,
    action: &str,
    params: Value,
) -> Result<Value> {
    let echo = format!(
        "catchup-{}",
        inner
            .next
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    );
    let request = json!({"action":action,"params":params,"echo":echo});
    let (sender, rx) = tokio::sync::oneshot::channel();
    {
        let mut active = inner.active.lock().unwrap();
        let peer = active
            .get_mut(bot)
            .filter(|p| p.session == session)
            .ok_or("connection changed")?;
        peer.probes.retain(|_, tx| !tx.is_closed());
        if peer.probes.len() >= 32 {
            return Err("probe limit".into());
        }
        peer.tx.try_send(request.to_string())?;
        peer.probes.insert(echo, sender);
    }
    Ok(tokio::time::timeout(PATIENCE, rx).await??)
}

/// One page of a conversation, the oldest message first: its last ones, or those up to the message `before`.
async fn page(
    inner: &Inner,
    bot: &str,
    session: u64,
    target: &Target,
    before: Option<&Value>,
) -> Result<Vec<Value>> {
    let (action, field) = if target.group {
        ("get_group_msg_history", "group_id")
    } else {
        ("get_friend_msg_history", "user_id")
    };
    let mut params = json!({"count":target.count});
    params[field] = json!(target.id);
    if let Some(before) = before {
        params["message_seq"] = before.clone();
    }
    let serves = |p: &super::Peer| p.session == session && p.health.online && p.health.good;
    if !inner.active.lock().unwrap().get(bot).is_some_and(serves) {
        return Err("connection changed".into());
    }
    let reply = probe(inner, bot, session, action, params).await?;
    if reply["status"] != "ok" || reply["retcode"] != 0 {
        return Err("history unavailable".into());
    }
    let mut items: Vec<Value> = listed(&reply["data"])
        .ok_or("invalid history")?
        .iter()
        .map(|item| filled(item.clone(), target))
        .collect();
    items.sort_by_key(|v| v["time"].as_i64());
    Ok(items)
}

/// The usual catch-up of a conversation this Host already knows.
async fn history(
    inner: &Inner,
    bot: &str,
    session: u64,
    target: &Target,
    until: i64,
) -> Result<()> {
    let place = Place::of(inner, bot, (target.group, target.id)).await?;
    let mut end = Ok(());
    for item in page(inner, bot, session, target, None).await? {
        // One that cannot be taken in keeps none after it from coming in.
        if target.accepts(&item, bot, until)
            && let Err(error) = take(inner, bot, session, target, &place, item).await
        {
            end = Err(error);
        }
    }
    end
}

/// A conversation as admission stores it.
struct Place {
    /// Every spelling of the group, as JSON. None in private.
    spaces: Option<String>,
    number: String,
}

impl Place {
    async fn of(inner: &Inner, bot: &str, (group, id): early::Place) -> Result<Self> {
        let spaces = if group {
            let mut reader = inner.store.readers().acquire().await?;
            let named = json!(["qq", inner.namespace, id]).to_string();
            let group = group_recovery::group(&mut reader, &named, &inner.stage(bot))
                .await?
                .ok_or("no QQ group")?;
            let mut spaces = group_recovery::spellings(&mut reader, &group).await?;
            spaces.push(group.space());
            Some(serde_json::to_string(&spaces)?)
        } else {
            None
        };
        Ok(Self {
            spaces,
            number: id.to_string(),
        })
    }
}

/// Bring one message of the platform's history in as if it had just come. Whether it was accepted; None when it is
/// here already, or would not be answered here any more: its conversation was closed or begun anew since, or it
/// turned its group on or off.
async fn take(
    inner: &Inner,
    bot: &str,
    session: u64,
    target: &Target,
    place: &Place,
    mut item: Value,
) -> Result<Option<bool>> {
    item["post_type"] = json!("message");
    item["message_type"] = json!(if target.group { "group" } else { "private" });
    item["self_id"] = json!(bot);
    if super::recovery::command(&item, bot).is_some() || forgets(&item) {
        return Ok(None);
    }
    let _route = inner.topology.read().await;
    let current = inner
        .active
        .lock()
        .unwrap()
        .get(bot)
        .is_some_and(|p| p.session == session && p.health.online && p.health.good);
    if !current {
        return Err("lost connection".into());
    }
    // A platform's ID is one of its conversation, and an echo or a recall is no message.
    // QQ tells time in seconds: a message of the very second of an `/ai new` is not lost for it.
    let eligible: bool = sqlx::query_scalar(
        "WITH here AS(SELECT d.id,d.closed_at FROM entries d LEFT JOIN assignments s ON s.id=d.actor_stage
            LEFT JOIN accounts a ON a.id=s.account_id
           WHERE d.topic IS NULL AND CASE WHEN ?5 IS NULL
             THEN d.scope='private' AND d.bot_stage=?1 AND a.platform='qq' AND a.namespace=?3 AND ltrim(a.native,'0')=?4
             ELSE d.scope='group' AND d.space IN(SELECT value FROM json_each(?5)) END)
         SELECT NOT EXISTS(SELECT 1 FROM event_locators l JOIN events e ON e.id=l.event_id
             JOIN accounts a ON a.id=e.account_id
            WHERE l.receiver=?1 AND l.native_id=?2 AND json_extract(e.envelope,'$.kind')='message'
             AND json_extract(e.envelope,'$.topic') IS NULL AND CASE WHEN ?5 IS NULL
              THEN json_extract(e.envelope,'$.space') IS NULL AND ltrim(a.native,'0')=?4
              ELSE json_extract(e.envelope,'$.space') IN(SELECT value FROM json_each(?5)) END)
          AND NOT EXISTS(SELECT 1 FROM here WHERE closed_at>=?6)
          AND NOT EXISTS(SELECT 1 FROM session_starts c JOIN events x ON x.id=c.event JOIN here ON here.id=x.entry_id
               WHERE coalesce(x.occurred_at,x.observed_at)>?6)",
    )
    .bind(inner.stage(bot))
    .bind(frame::id(&item["message_id"]))
    .bind(&inner.namespace)
    .bind(&place.number)
    .bind(&place.spaces)
    .bind(item["time"].as_i64().map(|at| at.saturating_mul(1000)))
    .fetch_one(inner.store.readers())
    .await?;
    if !eligible {
        return Ok(None);
    }
    let _handling = observe(inner, bot, session, &item);
    let receipt = frame::receive(inner, bot, &item, false).await?;
    Ok(receipt.map(|receipt| receipt["accepted"] == true))
}

/// Polled alongside both halves of this socket. Cancellation drops the pending
/// probe and never completes a later connection's catch-up.
pub(super) async fn catchup(inner: &Inner, bot: &str, session: u64, snow: bool) {
    const SETTLE: Duration = Duration::from_secs(2);
    let again = snow && inner.monitor.max_age > 0;
    let recovered = {
        let active = inner.active.lock().unwrap();
        active
            .get(bot)
            .filter(|p| p.session == session)
            .map(|p| p.health.recovered.clone())
    };
    let Some(recovered) = recovered else {
        return std::future::pending().await;
    };
    if again {
        inner.monitor.begin(bot);
    }
    let mut usual = again;
    let mut noted = inner.monitor.missed.watch();
    let mut until = now();
    if usual || !inner.monitor.missed.of(bot).is_empty() {
        tokio::time::sleep(SETTLE).await;
    }
    loop {
        noted.mark_unchanged();
        for (place, gap) in inner.monitor.missed.of(bot) {
            missed(inner, bot, session, place, gap).await;
        }
        if std::mem::take(&mut usual) {
            known(inner, bot, session, until).await;
        }
        tokio::select! {
            // Another connection of this Bot can be refused while this one serves it.
            changed = noted.changed() => if changed.is_err() {
                return std::future::pending().await;
            },
            // QQ was away behind a connection that stayed.
            () = recovered.notified(), if again => {
                inner.monitor.begin(bot);
                usual = true;
                until = now();
            }
        }
        tokio::time::sleep(SETTLE).await;
    }
}

async fn known(inner: &Inner, bot: &str, session: u64, until: i64) {
    let Ok(plan) = targets(inner, bot, until).await else {
        return;
    };
    let mut complete = true;
    for target in plan {
        if history(inner, bot, session, &target, until).await.is_err() {
            complete = false;
        }
    }
    let serves = |p: &super::Peer| p.session == session && p.health.online && p.health.good;
    if complete && inner.active.lock().unwrap().get(bot).is_some_and(serves) {
        let mut activity = inner.monitor.activity.lock().unwrap();
        activity.disconnected.remove(bot);
    }
}

/// The most of one conversation that is asked for.
const PAGE: usize = 200;
const PAGES: usize = 20;

/// Ask for the messages that came while no connection had proven its account. They were sent to this deployment, so
/// neither the catch-up setting nor an unknown conversation leaves them out; admission still decides what each is.
/// Only what the platform gives again under the same ID is taken off the list. The rest stays on it, and says so.
async fn missed(inner: &Inner, bot: &str, session: u64, place: early::Place, gap: Gap) {
    let (mut found, mut accepted, mut left_out) = (0, 0, 0);
    let result = async {
        if place.0 && switched(inner, place.1).await? {
            // As the usual catch-up: nothing says whether the group was on when they came.
            return Err::<(), crate::Error>("the group was switched".into());
        }
        let target = Target {
            count: (gap.len() + 20).min(PAGE),
            id: place.1,
            group: place.0,
            since: i64::MIN,
        };
        let here = Place::of(inner, bot, place).await?;
        let (again, mut end) = fetched(inner, bot, session, &target, &gap).await;
        found = again.len();
        for (id, item) in again {
            match take(inner, bot, session, &target, &here, item).await {
                Ok(Some(true)) => accepted += 1,
                Ok(_) => left_out += 1,
                // It stays on the list, and keeps none after it from coming in.
                Err(error) => {
                    end = end.and(Err(error));
                    continue;
                }
            }
            inner.monitor.missed.seen(bot, place, &id);
        }
        end
    }
    .await;
    let detail = result.err().map(|error: crate::Error| error.to_string());
    eprintln!(
        "{}",
        json!({"notice":"QQ messages asked for again","missed":gap.len(),"found":found,"accepted":accepted,
            "not_accepted":left_out,"still_missing":gap.len()-accepted-left_out,"detail":detail})
    );
}

/// The missed messages the platform still has, in the order they came in, and why there are no more of them.
async fn fetched(
    inner: &Inner,
    bot: &str,
    session: u64,
    target: &Target,
    gap: &Gap,
) -> (Vec<(String, Value)>, Result<()>) {
    let oldest = gap.values().map(|said| said.at).min().unwrap_or_default();
    let mut shown = HashSet::new();
    let mut again = Vec::new();
    let mut before = None;
    let mut end = Err("more pages than are asked for".into());
    for _ in 0..PAGES {
        let items = match page(inner, bot, session, target, before.as_ref()).await {
            Ok(items) => items,
            Err(error) => {
                end = Err(error);
                break;
            }
        };
        let first = items.first().cloned().unwrap_or_default();
        let known = shown.len();
        for item in items {
            let Some(id) = frame::id(&item["message_id"]) else {
                continue;
            };
            if shown.insert(id.clone())
                && gap.contains_key(&id)
                && target.accepts(&item, bot, i64::MAX)
            {
                again.push((id, item));
            }
        }
        if again.len() == gap.len() {
            end = Ok(());
            break;
        }
        // Nothing new: the history begins here, or the platform gives no earlier page.
        if shown.len() == known || first["time"].as_i64().is_some_and(|at| at < oldest) {
            end = Err("the platform does not have them".into());
            break;
        }
        // Where a platform numbers a conversation's messages, that number is the place in it.
        before = Some(match &first["message_seq"] {
            Value::Null => first["message_id"].clone(),
            seq => seq.clone(),
        });
    }
    again.sort_by_key(|(id, _)| gap[id].order);
    (again, end)
}

async fn switched(inner: &Inner, group: i64) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM recovered_groups WHERE namespace=? AND native_group=? AND switched)",
    )
    .bind(&inner.namespace)
    .bind(group.to_string())
    .fetch_one(inner.store.readers())
    .await?)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Upstream measures from the last heartbeat, or from the connection where none came, and from no message.
    #[test]
    fn a_message_is_no_heartbeat() {
        let mut health = Health::new(false);
        assert!(!health.silent(true), "a new connection is displaced");
        health.beat = Instant::now().checked_sub(Duration::from_secs(76)).unwrap();
        assert!(health.last.elapsed() < Duration::from_secs(75));
        assert!(
            health.silent(true),
            "an adopted connection without heartbeats keeps its place"
        );
        assert!(!health.silent(false));
        health.beats = true;
        assert!(health.silent(false));
    }

    #[test]
    fn age_and_destination_are_both_checked_before_replay() {
        let target = Target {
            count: 20,
            id: 200,
            group: false,
            since: 400,
        };
        let mut item = json!({"user_id":200,"message_id":500,"time":400});
        assert!(target.accepts(&item, "100", 4000));
        for time in [399, 4001] {
            item["time"] = json!(time);
            assert!(!target.accepts(&item, "100", 4000));
        }
        item["time"] = json!(4000);
        assert!(target.accepts(&item, "100", 4000));
        for (key, value) in [
            ("user_id", json!(201)),
            ("self_id", json!(101)),
            ("message_type", json!("group")),
            ("post_type", json!("message_sent")),
            ("sender", json!({"user_id":201})),
            ("font", json!("bad")),
        ] {
            let mut bad = item.clone();
            bad[key] = value;
            assert!(!target.accepts(&bad, "100", 4000));
        }
    }

    #[test]
    fn a_history_is_read_in_every_shape_and_forgetting_is_never_repeated() {
        let target = Target {
            count: 20,
            id: 700,
            group: true,
            since: 0,
        };
        let said =
            json!({"message_id":-5,"time":10.5,"sender":{"user_id":200},"raw_message":"hello"});
        for data in [
            json!([said]),
            json!({"messages":[said]}),
            json!({"data":{"list":[said]}}),
        ] {
            let item = filled(listed(&data).unwrap()[0].clone(), &target);
            assert!(target.accepts(&item, "100", 20));
            assert_eq!(
                (&item["message"], &item["time"], &item["group_id"]),
                (&json!("hello"), &json!(10), &json!(700))
            );
        }
        assert!(listed(&json!({"messages":"none"})).is_none());
        for (text, asks) in [
            ("/ai forgetme", true),
            (" /AI ForgetMe 确认 3", true),
            ("/ai forgetmenot", false),
            ("forgetme", false),
        ] {
            assert_eq!(forgets(&json!({"message":text})), asks);
            let parts = json!({"message":[{"type":"text","data":{"text":text}}]});
            assert_eq!(forgets(&parts), asks);
        }
    }

    #[test]
    fn an_interrupted_first_connection_leaves_the_window_open() {
        let monitor = Monitor::new();
        let since = |bot: &str| {
            monitor
                .activity
                .lock()
                .unwrap()
                .disconnected
                .get(bot)
                .copied()
        };
        monitor.begin("100");
        monitor.disconnected_at("100", 50);
        assert_eq!(since("100"), Some(None));
        monitor.disconnected_at("101", 50);
        monitor.begin("101");
        monitor.disconnected_at("101", 90);
        assert_eq!(since("101"), Some(Some(50)));
    }
}
