use super::{Admission, Hub, Inner, Join, credentials, early::Missed, frame};
use crate::Result;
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
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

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
            .route("/onebot/v11/snowluma/ws", get(upgrade))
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
    last: Instant,
    stale_after: Duration,
    /// Its peer sends heartbeats, so their absence says something.
    beats: bool,
}

impl Health {
    /// Nothing came for longer than its heartbeats allow. SnowLuma sends them.
    pub(super) fn silent(&self) -> bool {
        (self.snow || self.beats) && self.last.elapsed() >= self.stale_after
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
                .all(|p| p.health.good && p.health.last.elapsed() < p.health.stale_after);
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

/// Something came from this connection, whatever it is.
pub(super) fn heard(inner: &Inner, bot: &str, session: u64) {
    let mut active = inner.active.lock().unwrap();
    if let Some(peer) = active.get_mut(bot).filter(|p| p.session == session) {
        peer.health.last = Instant::now();
    }
}

/// Resolves when a connection that sent heartbeats is past the deadline of the next one. Its caller then takes
/// its place away under the topology lock.
pub(super) async fn expired(inner: &Inner, bot: &str, session: u64) {
    loop {
        let wait = {
            let active = inner.active.lock().unwrap();
            active
                .get(bot)
                .filter(|p| p.session == session && p.health.beats)
                .map(|p| p.health.stale_after.saturating_sub(p.health.last.elapsed()))
        };
        match wait {
            Some(Duration::ZERO) => return,
            // A deadline that is shortened later is seen within a second.
            wait => tokio::time::sleep(wait.map_or(MOMENT, |w| w.min(MOMENT))).await,
        }
    }
}

pub(super) fn observe(inner: &Inner, bot: &str, session: u64, packet: &Value) -> Option<Handling> {
    let mut active = inner.active.lock().unwrap();
    let peer = active.get_mut(bot).filter(|p| p.session == session)?;
    let h = &mut peer.health;
    h.last = Instant::now();
    if packet["post_type"] == "meta_event" {
        if let Some(interval) = packet["interval"].as_u64().filter(|v| *v > 0) {
            h.beats = true;
            h.stale_after =
                Duration::from_millis(interval.saturating_mul(5) / 2).max(Duration::from_secs(75));
        }
        h.online = packet["status"]["online"].as_bool().unwrap_or(h.online);
        h.good = packet["status"]["good"].as_bool().unwrap_or(h.good);
        if !h.online || !h.good {
            inner.monitor.disconnected(bot);
        }
        return None;
    }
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
           (SELECT max(x.observed_at)/1000 FROM events x JOIN main_controls c ON x.id=c.event
            WHERE x.entry_id=d.id AND c.command='/ai new') AS reset_time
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
            let switched: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM recovered_groups WHERE namespace=? AND native_group=?)",
            )
            .bind(&inner.namespace)
            .bind(&g.native)
            .fetch_one(inner.store.readers())
            .await?;
            if switched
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

async fn history(
    inner: &Inner,
    bot: &str,
    session: u64,
    target: &Target,
    until: i64,
) -> Result<()> {
    let echo = format!(
        "catchup-{}",
        inner
            .next
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    );
    let request = if target.group {
        json!({"action":"get_group_msg_history","params":{"group_id":target.id,"count":target.count},"echo":echo})
    } else {
        json!({"action":"get_friend_msg_history","params":{"user_id":target.id,"count":target.count},"echo":echo})
    };
    let (sender, rx) = tokio::sync::oneshot::channel();
    {
        let mut active = inner.active.lock().unwrap();
        let peer = active
            .get_mut(bot)
            .filter(|p| p.session == session && p.health.online && p.health.good)
            .ok_or("connection changed")?;
        peer.probes.retain(|_, tx| !tx.is_closed());
        if peer.probes.len() >= 32 {
            return Err("probe limit".into());
        }
        peer.tx.try_send(request.to_string())?;
        peer.probes.insert(echo, sender);
    }
    let reply = tokio::time::timeout(Duration::from_secs(5), rx).await??;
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
    if target.entry.is_none()
        && items.len() >= target.count
        && items[0]["time"].as_i64().is_some_and(|t| t > target.since)
    {
        eprintln!(
            "{}",
            json!({"warning":"QQ kept more messages than one catch-up asks for","asked":target.count})
        );
    }
    for mut item in items {
        if !target.accepts(&item, bot, until) {
            continue;
        }
        item["post_type"] = json!("message");
        item["message_type"] = json!(if target.group { "group" } else { "private" });
        item["self_id"] = json!(bot);
        if super::recovery::command(&item, bot).is_some() {
            continue;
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
        let eligible: bool = sqlx::query_scalar(
            "SELECT NOT EXISTS(SELECT 1 FROM event_locators WHERE receiver=?3 AND native_id=?4)
              AND (?1 IS NULL OR EXISTS(SELECT 1 FROM entries d LEFT JOIN main_windows w ON w.conversation=d.id
               WHERE d.id=?1 AND d.closed_at IS NULL AND coalesce(w.generation,1)=?2
               AND NOT EXISTS(SELECT 1 FROM recovered_groups WHERE namespace=?5 AND native_group=?6)))",
        )
        .bind(&target.entry)
        .bind(target.generation)
        .bind(&inner.bots[bot].stage)
        .bind(frame::id(&item["message_id"]))
        .bind(&inner.namespace)
        .bind(target.group.then(|| target.id.to_string()))
        .fetch_one(inner.store.readers())
        .await?;
        if eligible {
            let _handling = observe(inner, bot, session, &item);
            frame::receive(inner, bot, &item).await?;
        }
    }
    Ok(())
}

/// Polled alongside both halves of this socket. Cancellation drops the pending
/// probe and never completes a later connection's catch-up.
pub(super) async fn catchup(inner: &Inner, bot: &str, session: u64, snow: bool) {
    let usual = snow && inner.monitor.max_age > 0;
    let gap = inner.monitor.missed.of(bot);
    if usual || gap.is_some() {
        let until = now();
        tokio::time::sleep(Duration::from_secs(2)).await;
        if let Some(gap) = gap {
            missed(inner, bot, session, gap, until).await;
        }
        if usual && let Ok(plan) = targets(inner, bot, until).await {
            let mut complete = true;
            for target in plan {
                if history(inner, bot, session, &target, until).await.is_err() {
                    complete = false;
                }
            }
            if complete
                && inner
                    .active
                    .lock()
                    .unwrap()
                    .get(bot)
                    .is_some_and(|p| p.session == session && p.health.online && p.health.good)
            {
                inner
                    .monitor
                    .activity
                    .lock()
                    .unwrap()
                    .disconnected
                    .remove(bot);
            }
        }
    }
    std::future::pending().await
}

/// Ask for what came while no connection had proven its account. It was sent to this deployment, so neither the
/// catch-up setting nor an unknown conversation leaves it out; admission still decides what each one is.
async fn missed(inner: &Inner, bot: &str, session: u64, gap: super::early::Gap, until: i64) {
    for (place, count) in gap.places {
        let target = Target {
            entry: None,
            count: (count + 20).min(200),
            id: place.1,
            group: place.0,
            generation: 1,
            since: gap.since,
        };
        match history(inner, bot, session, &target, until).await {
            Ok(()) => inner.monitor.missed.fetched(bot, place),
            Err(error) => eprintln!(
                "{}",
                json!({"warning":"missed QQ messages are asked for again by the next connection","detail":error.to_string()})
            ),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
