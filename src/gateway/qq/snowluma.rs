use super::{
    Admission, Hub, Inner, Join, credentials,
    early::{self, Gap, Missed},
    frame,
};
use crate::{Result, ingress::group_recovery};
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
    collections::{HashMap, HashSet},
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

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
        }
    }
}

#[derive(Default)]
struct Activity {
    in_flight: usize,
    last: Option<Instant>,
    disconnected: HashMap<String, i64>,
}

pub(super) struct Monitor {
    activity: Arc<Mutex<Activity>>,
    pub(super) missed: Arc<Missed>,
    max_age: i64,
    started: i64,
}

impl Monitor {
    pub(super) fn new() -> Self {
        Self {
            activity: Arc::default(),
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
        let quiet = i64::try_from(health.last.elapsed().as_secs()).unwrap_or(i64::MAX);
        self.disconnected_at(bot, now().saturating_sub(quiet));
    }

    fn disconnected_at(&self, bot: &str, at: i64) {
        self.activity
            .lock()
            .unwrap()
            .disconnected
            .entry(bot.to_owned())
            .or_insert(at);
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
        h.beat = Instant::now();
        h.online = status["online"].as_bool().unwrap_or(h.online);
        h.good = status["good"].as_bool().unwrap_or(h.good);
        if !h.online || !h.good {
            inner.monitor.disconnected(bot);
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
    /// None for a conversation that is only known from what an unproven connection missed.
    entry: Option<String>,
    /// How many of its last messages are asked for.
    count: usize,
    id: i64,
    group: bool,
    generation: i64,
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

async fn targets(inner: &Inner, bot: &str, until: i64) -> Result<Vec<Target>> {
    use crate::ingress::group_recovery::Group;
    use sqlx::Row;
    let stage = &inner.bots[bot].stage;
    let lost = inner
        .monitor
        .activity
        .lock()
        .unwrap()
        .disconnected
        .get(bot)
        .copied();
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
    let rows = sqlx::query(
        "SELECT d.id,d.space,a.native,coalesce(w.generation,1) AS generation,
           (SELECT max(x.observed_at)/1000 FROM events x JOIN session_starts c ON x.id=c.event
            WHERE x.entry_id=d.id) AS reset_time
         FROM entries d JOIN events e ON e.entry_id=d.id AND e.bot_stage=?1
         JOIN accepted_sources ok ON ok.event_id=e.id
         LEFT JOIN assignments s ON s.id=d.actor_stage AND s.status='active'
         LEFT JOIN accounts a ON a.id=s.account_id
         LEFT JOIN main_windows w ON w.conversation=d.id
         WHERE d.closed_at IS NULL AND d.topic IS NULL AND (d.scope='group' OR
             (d.bot_stage=?1 AND a.platform='qq' AND a.namespace=?2))
         AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
         GROUP BY d.id ORDER BY max(e.id) DESC",
    )
    .bind(stage)
    .bind(&inner.namespace)
    .fetch_all(inner.store.readers())
    .await?;
    let mut result = Vec::new();
    let mut private = 0;
    for row in rows {
        let space: Option<String> = row.try_get("space")?;
        let group = space.is_some();
        let native = if let Some(space) = space {
            let Ok(Some(g)) = Group::parse(&space, "qq", &inner.namespace) else {
                continue;
            };
            if g.namespace != inner.namespace || !inner.groups.contains_key(&g.native) {
                continue;
            }
            // Without an activation timestamp for a switched group we cannot
            // prove which historical messages arrived while it was paused.
            if switched(inner, g.native.parse()?).await?
                || bot != inner.designated
                || matches!(inner.groups[&g.native], super::GroupPolicy::Paused)
            {
                continue;
            }
            g.native
        } else {
            if private >= 50 {
                continue;
            }
            private += 1;
            row.try_get("native")?
        };
        let Ok(id) = native.parse::<i64>() else {
            continue;
        };
        if id <= 0 || native != id.to_string() {
            continue;
        }
        let reset: Option<i64> = row.try_get("reset_time")?;
        result.push(Target {
            entry: Some(row.try_get("id")?),
            count: 20,
            generation: row.try_get("generation")?,
            id,
            group,
            since: reset.map_or(since, |t| since.max(t + 1)),
        });
    }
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
    let mut items = reply["data"]
        .get("messages")
        .and_then(Value::as_array)
        .or_else(|| reply["data"].as_array())
        .ok_or("invalid history")?
        .clone();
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
    for item in page(inner, bot, session, target, None).await? {
        if target.accepts(&item, bot, until) {
            take(inner, bot, session, target, &place, item).await?;
        }
    }
    Ok(())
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
            let group = group_recovery::group(&mut reader, &named, &inner.bots[bot].stage)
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
    if super::recovery::command(&item, bot).is_some() {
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
           WHERE d.topic IS NULL AND CASE WHEN ?7 IS NULL
             THEN d.scope='private' AND d.bot_stage=?3 AND a.platform='qq' AND a.namespace=?5 AND ltrim(a.native,'0')=?6
             ELSE d.scope='group' AND d.space IN(SELECT value FROM json_each(?7)) END)
         SELECT NOT EXISTS(SELECT 1 FROM event_locators l JOIN events e ON e.id=l.event_id
             JOIN accounts a ON a.id=e.account_id
            WHERE l.receiver=?3 AND l.native_id=?4 AND json_extract(e.envelope,'$.kind')='message'
             AND json_extract(e.envelope,'$.topic') IS NULL AND CASE WHEN ?7 IS NULL
              THEN json_extract(e.envelope,'$.space') IS NULL AND ltrim(a.native,'0')=?6
              ELSE json_extract(e.envelope,'$.space') IN(SELECT value FROM json_each(?7)) END)
          AND CASE WHEN ?1 IS NOT NULL THEN EXISTS(SELECT 1 FROM entries d LEFT JOIN main_windows w ON w.conversation=d.id
               WHERE d.id=?1 AND d.closed_at IS NULL AND coalesce(w.generation,1)=?2
               AND NOT EXISTS(SELECT 1 FROM recovered_groups WHERE ?7 IS NOT NULL AND namespace=?5 AND native_group=?6 AND switched))
            ELSE NOT EXISTS(SELECT 1 FROM here WHERE closed_at>=?8)
             AND NOT EXISTS(SELECT 1 FROM main_controls c JOIN events x ON x.id=c.event JOIN here ON here.id=x.entry_id
               WHERE c.command='/ai new' AND coalesce(x.occurred_at,x.observed_at)>?8) END",
    )
    .bind(&target.entry)
    .bind(target.generation)
    .bind(&inner.bots[bot].stage)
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
    let receipt = frame::receive(inner, bot, &item).await?;
    Ok(receipt.map(|receipt| receipt["accepted"] == true))
}

/// Polled alongside both halves of this socket. Cancellation drops the pending
/// probe and never completes a later connection's catch-up.
pub(super) async fn catchup(inner: &Inner, bot: &str, session: u64, snow: bool) {
    const SETTLE: Duration = Duration::from_secs(2);
    let mut usual = snow && inner.monitor.max_age > 0;
    let mut noted = inner.monitor.missed.watch();
    let until = now();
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
        // Another connection of this Bot can be refused while this one serves it.
        if noted.changed().await.is_err() {
            return std::future::pending().await;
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
            entry: None,
            count: (gap.len() + 20).min(PAGE),
            id: place.1,
            group: place.0,
            generation: 1,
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
            entry: Some("conversation".into()),
            count: 20,
            id: 200,
            group: false,
            generation: 1,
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
        ] {
            let mut bad = item.clone();
            bad[key] = value;
            assert!(!target.accepts(&bad, "100", 4000));
        }
    }
}
