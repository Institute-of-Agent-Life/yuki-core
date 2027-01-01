//! Stickers on the Host's side. The plugin keeps the collection and picks from it. The Host keeps
//! what a plugin may not: the original somebody sent, the version of a chosen picture, and its one
//! delivery. No model is asked here but for `describe`, once for each new picture.
//!
//! A collected sticker is Yuki's own file and outlives the messages it came in. What a message said of it, and
//! whatever was still to come of it, go with the message.
//!
//! A picture a send asked for goes pending, chosen, sending, then to its outcome. The choice is
//! frozen before a send exists for it, that send is one operation of its own, and `social::deliver`
//! never hands an operation's part to a platform twice. So however often this is resumed, one
//! request gives at most one picture, and one whose receipt was lost stays unknown.
mod describe;

use super::{Hub, write};
use crate::{
    Result,
    gateway::qq,
    runtime::effects,
    social::{
        content::Emoji,
        destination::Refused,
        send::{Place, picture_elsewhere},
    },
    store::Store,
    tools::contract::{Refusal, STICKER_CATALOG},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{sync::watch, task::JoinSet};

type Failure = Box<dyn std::error::Error + Send + Sync>;
/// A sticker waiting to be collected: event, slot, platform, summary.
type Waiting = (i64, i64, String, String);

/// Raw bytes of an original in one call: base64 and its envelope stay within a frame.
const PART: usize = 32 * 1024;
/// A picture the collection has, and what a description of it needs when it did not have it before.
pub struct Kept {
    digest: String,
    new: Option<describe::New>,
}

/// The largest question to the plugin, with room left in a frame for its envelope.
const MESSAGE: usize = 60 * 1024;
/// How long a picture waits for a plugin or a receiver that is not connected.
const PATIENCE: Duration = Duration::from_secs(120);
const TRIES: u8 = 3;
/// How often one original is handed over from its beginning again, and what the plugin calls a part it cannot place.
const RESTARTS: u8 = 3;
const TRANSFER: &str = "sticker_transfer_failed";
/// What the plugin and the Host both call an environment whose Manager does not answer.
const ENVIRONMENT: &str = "sandbox_unavailable";

pub enum Change {
    /// The picture a send through an installed gateway asks for: execution, operation, actor, where
    /// it goes, what it asks, whether it says anything else.
    Asked(String, String, String, Place, Emoji, bool),
    /// The plugin's one choice for a picture: execution, picture, choice.
    Chosen(String, String, Value),
    /// Creates the one send that carries a chosen picture: execution, picture.
    Open(String, String),
    /// A picture's outcome: execution, picture, state, error.
    Settled(String, String, &'static str, Option<String>),
    /// A sticker reached the collection, or an error says why it never will: event, slot, outcome.
    Collected(i64, i64, std::result::Result<Kept, String>),
    Description(describe::Change),
}

/// The plugin has no running session. Nothing says it saw the call; both calls it is asked here are
/// safe to repeat, as neither has an effect outside the collection.
#[derive(Debug)]
struct Away;
impl std::fmt::Display for Away {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("sticker plugin unavailable")
    }
}
impl std::error::Error for Away {}

/// The installed plugin that keeps the stickers, and its revision.
pub(crate) async fn owner(conn: &mut SqliteConnection) -> Result<Option<(String, String)>> {
    Ok(sqlx::query_as(
        "SELECT i.plugin,i.revision FROM host_installations i JOIN source_owners o ON o.id=i.plugin AND o.enabled
         WHERE i.enabled AND EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value='tool.call')
           AND EXISTS(SELECT 1 FROM json_each(i.tools) t WHERE json_extract(t.value,'$.name')=?)
         ORDER BY i.plugin LIMIT 1",
    )
    .bind(STICKER_CATALOG)
    .fetch_optional(conn)
    .await?)
}

struct Picture {
    exec: String,
    child: String,
    goal: String,
    emotion: String,
    actor: String,
    entry: String,
    window: i64,
    state: String,
    delivery: Option<String>,
    chosen: Option<String>,
    owner: String,
    platform: String,
    spoken: String,
}

enum Standing {
    Live,
    /// Its Work is suspended: the picture waits as the Work does.
    Held,
    Gone(&'static str),
}

/// Whether the picture may still go out: under the authority of the call that asked for it, in the
/// conversation it was asked in. An execution that has ended still counts; a revoked one does not.
async fn standing(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    entry: &str,
    window: i64,
) -> Result<Standing> {
    let row = sqlx::query(
        "SELECT x.cancelled,coalesce((SELECT generation FROM main_windows WHERE conversation=?2),1) AS window,
                EXISTS(SELECT 1 FROM work_suspensions WHERE work=x.work_id) AS held,
                EXISTS(SELECT 1 FROM main_origins o WHERE o.ref=x.origin AND o.kind='child')
                  AND (x.state='held' OR EXISTS(SELECT 1 FROM work_runs r JOIN work_nodes w ON w.id=r.work
                    WHERE r.execution=x.id AND w.status='failed')) AS subtask_failed
         FROM executions x WHERE x.id=?1",
    )
    .bind(exec)
    .bind(entry)
    .fetch_one(&mut *conn)
    .await?;
    if crate::privacy::source::execution_erased(conn, exec, None).await? {
        return Ok(Standing::Gone("emoji_source_removed"));
    }
    if row.try_get::<i64, _>("window")? != window {
        return Ok(Standing::Gone("emoji_source_obsolete"));
    }
    if row.try_get::<bool, _>("cancelled")? {
        return Ok(Standing::Gone("emoji_source_cancelled"));
    }
    if row.try_get::<bool, _>("held")? {
        return Ok(Standing::Held);
    }
    // A subtask that failed takes back what it had not sent; a failed turn of Main's does not.
    if row.try_get::<bool, _>("subtask_failed")? {
        return Ok(Standing::Gone("emoji_source_cancelled"));
    }
    match effects::authorize(conn, exec, actor, true).await {
        Ok(_) => Ok(Standing::Live),
        Err(error) if storage(&error) => Err(error),
        Err(_) => Ok(Standing::Gone("permission_denied")),
    }
}

/// A failure of the store itself, which says nothing about the picture.
fn storage(error: &Failure) -> bool {
    error
        .downcast_ref::<sqlx::Error>()
        .is_some_and(|e| !matches!(e, sqlx::Error::RowNotFound))
}

/// What a failure is called in the picture's own record.
pub(super) fn code(error: &Failure, otherwise: &str) -> String {
    let said = error.to_string();
    if !said.is_empty()
        && said.len() <= 64
        && said
            .bytes()
            .all(|b| b == b'_' || b.is_ascii_lowercase() || b.is_ascii_digit())
    {
        said
    } else {
        otherwise.into()
    }
}

pub(super) async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Asked(exec, op, actor, place, img, spoken) => {
            picture_elsewhere(conn, (exec, op, actor), place, img, *spoken).await?;
            Ok(Value::Null)
        }
        Change::Chosen(exec, child, chosen) => {
            sqlx::query("UPDATE social_images SET chosen=?,state='chosen' WHERE namespace=? AND child=? AND state='pending'")
                .bind(chosen.to_string())
                .bind(exec)
                .bind(child)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::Open(exec, child) => open(conn, exec, child).await,
        Change::Settled(exec, child, state, error) => {
            // Its own send may have ended since this was decided. That is the outcome then.
            let told: Option<String> = sqlx::query_scalar(
                "SELECT o.state FROM social_images i JOIN operations o ON o.namespace=i.namespace AND o.operation_id=i.delivery
                 WHERE i.namespace=? AND i.child=?",
            )
            .bind(exec)
            .bind(child)
            .fetch_optional(&mut *conn)
            .await?;
            let (state, error) = match told.as_deref().and_then(finished) {
                Some(told) if told != *state => (told, None),
                _ => (*state, error.as_deref()),
            };
            let row: Option<(Option<String>,)> = sqlx::query_as(
                "UPDATE social_images SET state=?,error=? WHERE namespace=? AND child=?
                 AND state IN('pending','chosen','sending') RETURNING delivery",
            )
            .bind(state)
            .bind(error)
            .bind(exec)
            .bind(child)
            .fetch_optional(&mut *conn)
            .await?;
            let Some((delivery,)) = row else {
                return Ok(Value::Null);
            };
            let receipt = json!({"error":error,"operation_id":delivery}).to_string();
            // A send given up before any of it left has no receipt of its own.
            sqlx::query(
                "UPDATE operations SET state='failed',result=?1 WHERE namespace=?2 AND operation_id=?3
                 AND state IN('intent','dispatched') AND NOT EXISTS(SELECT 1 FROM social_parts
                     WHERE namespace=?2 AND operation_id=?3 AND state!='prepared')
                 AND NOT EXISTS(SELECT 1 FROM operations part JOIN host_calls c ON c.execution=part.namespace AND c.operation=part.operation_id
                     WHERE part.namespace=?2 AND part.parent=?3 AND c.method='gateway.dispatch_part' AND c.state NOT IN('queued','not_dispatched'))",
            )
            .bind(&receipt)
            .bind(exec)
            .bind(&delivery)
            .execute(&mut *conn)
            .await?;
            sqlx::query(
                "UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=? AND state='intent'",
            )
            .bind(state)
            .bind(receipt)
            .bind(exec)
            .bind(child)
            .execute(conn)
            .await?;
            Ok(Value::Null)
        }
        Change::Description(change) => describe::apply(conn, change).await,
        Change::Collected(event, slot, outcome) => {
            let taken = sqlx::query("UPDATE sticker_sources SET state=?,error=?,digest=? WHERE event=? AND slot=? AND state='queued'")
                .bind(if outcome.is_ok() { "collected" } else { "failed" })
                .bind(outcome.as_ref().err())
                .bind(outcome.as_ref().ok().map(|kept| &kept.digest))
                .bind(event)
                .bind(slot)
                .execute(&mut *conn)
                .await?;
            if taken.rows_affected() == 1
                && let Ok(Kept { new, .. }) = outcome
            {
                // What the collection had is described or never will be, unless another message still waits for it.
                sqlx::query(
                    "UPDATE sticker_sources SET described=NOT ?3 AND NOT EXISTS(SELECT 1 FROM sticker_sources o
                       WHERE o.digest=sticker_sources.digest AND o.platform=sticker_sources.platform AND o.state='collected'
                         AND NOT o.described AND (o.event!=?1 OR o.slot!=?2)) WHERE event=?1 AND slot=?2",
                )
                .bind(event)
                .bind(slot)
                .bind(new.is_some())
                .execute(&mut *conn)
                .await?;
                if let Some(new) = new {
                    describe::admit(conn, (*event, *slot), new).await?;
                }
            }
            Ok(Value::Null)
        }
    }
}

async fn open(conn: &mut SqliteConnection, exec: &str, child: &str) -> Result<Value> {
    let row = sqlx::query(
        "SELECT i.operation_id,i.actor,i.stage,i.entry,i.window,i.chosen,o.payload,a.platform,
                (coalesce(json_extract(o.payload,'$.text'),'')!='' OR EXISTS(SELECT 1 FROM social_parts p
                  WHERE p.namespace=i.namespace AND p.operation_id=i.operation_id)) AS text
         FROM social_images i JOIN operations o ON o.namespace=i.namespace AND o.operation_id=i.operation_id
         JOIN assignments b ON b.id=i.stage JOIN accounts a ON a.id=b.account_id
         WHERE i.namespace=? AND i.child=? AND i.state='chosen'",
    )
    .bind(exec)
    .bind(child)
    .fetch_one(&mut *conn)
    .await?;
    let chosen: Value = serde_json::from_str(row.try_get("chosen")?)?;
    let asked: Value = serde_json::from_str(row.try_get("payload")?)?;
    let mut payload = json!({"file":{"path":chosen["path"]},"is_sticker":true});
    if !asked["target"].is_null() {
        payload["target"] = asked["target"].clone();
    }
    // The text carried the quote. A picture asked for alone carries it itself.
    let reply = asked.get("reply_to").or(asked.get("reply_to_event_id"));
    if !row.try_get::<bool, _>("text")?
        && let Some(reply) = reply.filter(|v| !v.is_null())
    {
        payload["reply_to"] = reply.clone();
    }
    let delivery = format!("{child}:send");
    sqlx::query("INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state) VALUES(?,?,'external','send',?,?,0,'intent')")
        .bind(exec)
        .bind(&delivery)
        .bind(payload.to_string())
        .bind(child)
        .execute(&mut *conn)
        .await?;
    // The Work may have moved since. Its text went where it stood then, and the picture follows it.
    sqlx::query("DELETE FROM personal_send_moves WHERE execution=? AND operation=?")
        .bind(exec)
        .bind(&delivery)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO personal_send_moves SELECT execution,?,location FROM personal_send_moves WHERE execution=? AND operation=?")
        .bind(&delivery)
        .bind(exec)
        .bind(row.try_get::<&str, _>("operation_id")?)
        .execute(&mut *conn)
        .await?;
    // The same receiver and conversation as the send it belongs to, found afresh. A gateway's own
    // route comes from the turn's message when it is sent.
    let actor: &str = row.try_get("actor")?;
    let found = if row.try_get::<&str, _>("platform")? == "qq" {
        let route = crate::social::destination::select(conn, exec, actor, &delivery)
            .await?
            .0;
        Some((route.stage, route.entry, route.window))
    } else {
        super::personal::delivery::route(conn, exec, &delivery)
            .await?
            .map(|route| (route.stage, route.entry, route.generation))
    };
    if let Some((stage, entry, window)) = found
        && (stage != row.try_get::<&str, _>("stage")?
            || entry != row.try_get::<&str, _>("entry")?
            || window != row.try_get::<i64, _>("window")?)
    {
        return Err("emoji_route_changed".into());
    }
    sqlx::query(
        "UPDATE social_images SET delivery=?,state='sending' WHERE namespace=? AND child=?",
    )
    .bind(delivery)
    .bind(exec)
    .bind(child)
    .execute(conn)
    .await?;
    Ok(Value::Null)
}

/// A send as Yuki's history keeps it: a sticker by its tags, since the platform is told none.
pub(crate) async fn labelled(
    conn: &mut SqliteConnection,
    exec: &str,
    delivery: &str,
    params: &str,
) -> Result<Value> {
    let mut body: Value = serde_json::from_str(params)?;
    let chosen: Option<Option<String>> =
        sqlx::query_scalar("SELECT chosen FROM social_images WHERE namespace=? AND delivery=?")
            .bind(exec)
            .bind(delivery)
            .fetch_optional(conn)
            .await?;
    let Some(chosen) = chosen.flatten() else {
        return Ok(body);
    };
    let tags = serde_json::from_str::<Value>(&chosen)?["tags"].take();
    if !body["message"].is_array() {
        body["sticker"] = json!({"tags":tags});
        return Ok(body);
    }
    for segment in body["message"].as_array_mut().into_iter().flatten() {
        if segment["type"] == "image" {
            segment["data"]["tags"] = tags.clone();
        }
    }
    Ok(body)
}

/// The type of a chosen sticker, for a platform that has a message of its own for each: Telegram
/// sends an animated or video sticker as what it is. None for a send that carries no sticker.
pub(super) async fn format(
    conn: &mut SqliteConnection,
    exec: &str,
    delivery: &str,
) -> Result<Option<String>> {
    Ok(sqlx::query_scalar::<_, Option<String>>(
        "SELECT json_extract(chosen,'$.mime') FROM social_images WHERE namespace=? AND delivery=? AND chosen IS NOT NULL",
    )
    .bind(exec)
    .bind(delivery)
    .fetch_optional(conn)
    .await?
    .flatten())
}

/// Telegram's stickers that are no pictures.
fn animated(mime: &str) -> bool {
    matches!(mime, "application/x-tgsticker" | "video/webm")
}

pub(super) fn serve(hub: &Arc<Hub>, store: &Store, qq: &qq::Hub, end: &watch::Receiver<bool>) {
    tokio::spawn(illustrate(
        hub.clone(),
        store.clone(),
        qq.clone(),
        end.clone(),
    ));
    tokio::spawn(collect(hub.clone(), store.clone(), qq.clone(), end.clone()));
    tokio::spawn(describe::serve(hub.clone(), store.clone(), end.clone()));
}

async fn illustrate(hub: Arc<Hub>, store: Store, qq: qq::Hub, mut end: watch::Receiver<bool>) {
    let mut interval = tokio::time::interval(Duration::from_millis(250));
    // Pictures being worked on, each on its own: a slow choice or receiver holds up no other.
    let mut busy: HashSet<String> = HashSet::new();
    let mut steps: JoinSet<(String, bool)> = JoinSet::new();
    let mut missed: HashMap<String, Instant> = HashMap::new();
    loop {
        tokio::select! {_=end.changed()=>break,_=interval.tick()=>{}}
        while let Some(step) = steps.try_join_next() {
            let Ok((child, waits)) = step else {
                // A step that ended without saying which picture was its own frees them all; a
                // picture's own operation still stops a second send.
                busy.clear();
                continue;
            };
            if waits {
                missed.entry(child.clone()).or_insert_with(Instant::now);
            } else {
                missed.remove(&child);
            }
            busy.remove(&child);
        }
        let Ok(pictures) = open_pictures(&store).await else {
            continue;
        };
        missed.retain(|child, _| pictures.iter().any(|p| p.child == *child));
        for picture in pictures {
            if !busy.insert(picture.child.clone()) {
                continue;
            }
            let (hub, store, qq) = (hub.clone(), store.clone(), qq.clone());
            let since = missed.get(&picture.child).copied();
            steps.spawn(async move {
                let child = picture.child.clone();
                let waits = hub.step(&store, &qq, picture, since).await;
                (child, waits)
            });
        }
    }
}

async fn open_pictures(store: &Store) -> Result<Vec<Picture>> {
    sqlx::query(
        "SELECT i.*,a.platform,o.state AS spoken FROM social_images i
         JOIN host_installations h ON h.plugin=i.owner
         JOIN operations o ON o.namespace=i.namespace AND o.operation_id=i.operation_id
         JOIN assignments b ON b.id=i.stage JOIN accounts a ON a.id=b.account_id
         WHERE i.state IN('pending','chosen','sending') ORDER BY i.rowid",
    )
    .fetch_all(store.readers())
    .await?
    .iter()
    .map(|r| {
        Ok(Picture {
            exec: r.try_get("namespace")?,
            child: r.try_get("child")?,
            goal: r.try_get("goal")?,
            emotion: r.try_get("emotion")?,
            actor: r.try_get("actor")?,
            entry: r.try_get("entry")?,
            window: r.try_get("window")?,
            state: r.try_get("state")?,
            delivery: r.try_get("delivery")?,
            chosen: r.try_get("chosen")?,
            owner: r.try_get("owner")?,
            platform: r.try_get("platform")?,
            spoken: r.try_get("spoken")?,
        })
    })
    .collect()
}

type Outcome = Option<(&'static str, Option<String>)>;
fn refused(error: impl Into<String>) -> Outcome {
    Some(("failed", Some(error.into())))
}

impl Hub {
    /// Moves one picture on and records an outcome. True while it waits for something absent, since
    /// `since` at the earliest.
    async fn step(
        &self,
        store: &Store,
        qq: &qq::Hub,
        picture: Picture,
        since: Option<Instant>,
    ) -> bool {
        let (outcome, waits) = match self.advance(store, qq, &picture).await {
            Ok(outcome) => (outcome, false),
            Err(error) if storage(&error) => {
                eprintln!("Sticker delivery pending: {error}");
                (None, since.is_some())
            }
            Err(error) => {
                let otherwise = if error.is::<Away>() {
                    "sticker_library_unavailable".into()
                } else {
                    code(&error, "bot_unavailable")
                };
                let over = since.is_some_and(|at| at.elapsed() >= PATIENCE);
                (over.then_some(("failed", Some(otherwise))), true)
            }
        };
        if let Some((state, error)) = outcome {
            let change = Change::Settled(picture.exec, picture.child, state, error);
            let _ = write(store, super::Change::Sticker(change)).await;
        }
        waits
    }

    /// One step for one picture. An error means it waits: the plugin, the receiver or the store is
    /// not there now.
    async fn advance(&self, store: &Store, qq: &qq::Hub, p: &Picture) -> Result<Outcome> {
        if let Some(delivery) = &p.delivery {
            let state: String = sqlx::query_scalar(
                "SELECT state FROM operations WHERE namespace=? AND operation_id=?",
            )
            .bind(&p.exec)
            .bind(delivery)
            .fetch_one(store.readers())
            .await?;
            if let Some(done) = finished(&state) {
                return Ok(Some((done, None)));
            }
        }
        let standing = {
            let mut tx = store.readers().begin().await?;
            standing(&mut tx, &p.exec, &p.actor, &p.entry, p.window).await?
        };
        match standing {
            Standing::Live => {}
            Standing::Held => return Ok(None),
            Standing::Gone(why) => return Ok(refused(why)),
        }
        match p.state.as_str() {
            "pending" => self.choose(store, p).await,
            // The text goes first, whatever became of it.
            "chosen" if finished(&p.spoken).is_some() => {
                let opened = write(
                    store,
                    super::Change::Sticker(Change::Open(p.exec.clone(), p.child.clone())),
                )
                .await;
                match opened {
                    Ok(_) => Ok(None),
                    Err(error) if storage(&error) => Err(error),
                    Err(error) => Ok(refused(code(&error, "emoji_route_changed"))),
                }
            }
            "sending" => self.hand_over(store, qq, p).await,
            _ => Ok(None),
        }
    }

    async fn choose(&self, store: &Store, p: &Picture) -> Result<Outcome> {
        let answer = self
            .ask_stickers(
                &p.owner,
                store,
                &p.child,
                // The App has no stickers of its own: it shows a picture of any collection.
                json!({"action":"select","platform":p.platform,"shared":p.platform == "app","goal":p.goal,"emotion":p.emotion}),
            )
            .await;
        let found = match answer {
            Ok(found) => found["sticker"].clone(),
            Err(error) if error.is::<Away>() || error.to_string() == ENVIRONMENT => {
                return Err(error);
            }
            Err(error) => return Ok(refused(code(&error, "sticker_index_failed"))),
        };
        if found.is_null() {
            return Ok(refused("emoji_no_candidate"));
        }
        if found["path"].as_str().is_none_or(str::is_empty)
            || found["sha256"].as_str().is_none_or(|s| s.len() != 64)
        {
            return Ok(refused("sticker_index_failed"));
        }
        let chosen = json!({"id":found["id"],"path":found["path"],"sha256":found["sha256"],"mime":found["mime"],"tags":found["tags"]});
        write(
            store,
            super::Change::Sticker(Change::Chosen(p.exec.clone(), p.child.clone(), chosen)),
        )
        .await?;
        Ok(None)
    }

    /// Freezes the chosen file as this send's version, then delivers the send as any other.
    async fn hand_over(&self, store: &Store, qq: &qq::Hub, p: &Picture) -> Result<Outcome> {
        let delivery = p.delivery.as_deref().ok_or("sticker send missing")?;
        let chosen: Value =
            serde_json::from_str(p.chosen.as_deref().ok_or("sticker choice missing")?)?;
        let payload: String = sqlx::query_scalar(
            "SELECT payload FROM operations WHERE namespace=? AND operation_id=?",
        )
        .bind(&p.exec)
        .bind(delivery)
        .fetch_one(store.readers())
        .await?;
        if let Err(error) =
            crate::media::freeze_send_path(store, &p.exec, &p.actor, delivery, &payload).await
        {
            if storage(&error) {
                return Err(error);
            }
            if !super::personal::devices_api::environment_reachable().await {
                return Err(ENVIRONMENT.into());
            }
            return Ok(refused(code(&error, "sticker_file_missing")));
        }
        let (digest, kind): (Option<String>, String) = sqlx::query_as(
            "SELECT digest,kind FROM media_versions WHERE execution=? AND operation=?",
        )
        .bind(&p.exec)
        .bind(delivery)
        .fetch_one(store.readers())
        .await?;
        if digest.as_deref() != chosen["sha256"].as_str() {
            return Ok(refused("sticker_file_changed"));
        }
        let native = p.platform == "telegram" && chosen["mime"].as_str().is_some_and(animated);
        if kind != "image" && !native {
            return Ok(refused("sticker_not_an_image"));
        }
        let handed = match p.platform.as_str() {
            "qq" => crate::social::deliver(store, qq, &p.exec, delivery, &p.actor).await,
            "app" | "acp" => {
                use super::personal::{Request, write};
                let send = Request::PublishWork(p.exec.clone(), p.actor.clone(), delivery.into());
                write(store, send).await
            }
            _ => self
                .deliver(store, &p.exec, &p.actor, delivery)
                .await
                .and_then(|sent| sent.ok_or_else(|| "gateway_disconnected".into())),
        };
        match handed {
            Ok(receipt) => Ok(receipt["state"]
                .as_str()
                .and_then(finished)
                .map(|state| (state, None))),
            // Nothing of it left: it waits for its receiver under its own key.
            Err(error)
                if storage(&error)
                    || error.is::<crate::social::Offline>()
                    || error.is::<qq::NotEnqueued>() =>
            {
                Err(error)
            }
            // A gateway that is away is waited for too. One that was handed the picture still owes
            // its receipt, and the send stays its own until then.
            Err(error)
                if !matches!(p.platform.as_str(), "qq" | "app" | "acp")
                    && !error.is::<Refused>()
                    && !error.is::<Refusal>() =>
            {
                let left: bool = sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM operations part JOIN host_calls c ON c.execution=part.namespace AND c.operation=part.operation_id
                     WHERE part.namespace=? AND part.parent=? AND c.method='gateway.dispatch_part' AND c.state NOT IN('queued','not_dispatched'))",
                )
                .bind(&p.exec)
                .bind(delivery)
                .fetch_one(store.readers())
                .await?;
                if left { Ok(None) } else { Err(error) }
            }
            Err(error) => {
                let said = error
                    .downcast_ref::<Refusal>()
                    .map_or_else(|| code(&error, "emoji_route_changed"), |r| r.error.clone());
                Ok(refused(said))
            }
        }
    }

    /// One question to the plugin's private tool. It never waits for a plugin to come back.
    async fn ask_stickers(
        &self,
        plugin: &str,
        store: &Store,
        key: &str,
        args: Value,
    ) -> Result<Value> {
        if args.to_string().len() > MESSAGE {
            return Err("sticker_message_too_large".into());
        }
        let slot = self.slot(plugin).map_err(|_| Away)?;
        let revision = slot.spec.revision()?;
        let session = slot
            .session
            .lock()
            .await
            .clone()
            .filter(|s| !s.stopped())
            .ok_or(Away)?;
        let params = json!({"handle":format!("sticker:{key}"),"operation":format!("sticker:{key}"),"parent":null,
            "ordinal":null,"revision":revision,"name":STICKER_CATALOG,"arguments":args});
        let mut answer = session
            .call(store, "tool.call", params, None)
            .await
            .map_err(|_| Away)?;
        if answer["ok"] == true && answer["data"].is_object() {
            return Ok(answer["data"].take());
        }
        Err(answer["error"]
            .as_str()
            .unwrap_or("sticker_index_failed")
            .to_owned()
            .into())
    }

    /// What `/ai admin sticker` answers: the catalogs with no words, or `rebuild` and a platform.
    /// The caller has checked that an administrator asked. None is a line the command does not have.
    pub(crate) async fn sticker_command(
        &self,
        store: &Store,
        words: &[&str],
    ) -> Result<Option<String>> {
        let args = match words {
            [] => json!({"action":"status"}),
            ["rebuild"] => json!({"action":"rebuild"}),
            ["rebuild", platform] => json!({"action":"rebuild","platform":platform}),
            _ => return Ok(None),
        };
        let rebuild = !words.is_empty();
        let answer = async {
            let (plugin, _) = owner(&mut *store.readers().acquire().await?)
                .await?
                .ok_or(Away)?;
            self.ask_stickers(&plugin, store, "command", args).await
        }
        .await;
        let Ok(answer) = answer else {
            return Ok(Some(
                if rebuild {
                    "表情索引重建失败，请检查运行环境。"
                } else {
                    "表情库暂时不可用，请检查运行环境。"
                }
                .into(),
            ));
        };
        if rebuild {
            return Ok(Some(format!(
                "表情索引重建：{} 个文件，{} 个表情，{} 个错误。",
                answer["files"], answer["assets"], answer["errors"]
            )));
        }
        let lines: Vec<String> = answer["platforms"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|p| {
                format!(
                    "{} · {} 个表情 · 索引{}",
                    p["platform"].as_str().unwrap_or("未知"),
                    p["count"],
                    if p["ready"] == true {
                        "已建立"
                    } else {
                        "未建立"
                    }
                )
            })
            .collect();
        Ok(Some(if lines.is_empty() {
            "没有表情。".into()
        } else {
            lines.join("\n")
        }))
    }

    /// Hands one original to the plugin, unless the collection already has it. Says what was new. `unheard` are those
    /// whose last part left and whose answer never came.
    async fn hand_in(
        &self,
        store: &Store,
        qq: &qq::Hub,
        plugin: &str,
        (event, slot, platform, summary): &Waiting,
        unheard: &mut HashSet<(i64, i64)>,
    ) -> Result<Kept> {
        let data = crate::media::stickers::original(store, qq, *event, *slot)
            .await
            .map_err(|error| -> Failure {
                if absent(&error) {
                    Later.into()
                } else {
                    Unread(code(&error, "sticker_original_unavailable")).into()
                }
            })?;
        let key = format!("{event}:{slot}");
        let known = self
            .ask_stickers(
                plugin,
                store,
                &key,
                json!({"action":"lookup","platform":platform,"sha256":data.digest}),
            )
            .await?;
        let digest = data.digest.clone();
        let new = describe::New {
            digest: digest.clone(),
            mime: data.mime,
            size: data.size,
            seen: describe::seen(store).await,
        };
        let unheard_of = unheard.remove(&(*event, *slot));
        if known["known"] == true {
            return Ok(Kept {
                digest,
                new: unheard_of.then_some(new),
            });
        }
        if !data.whole(store).await? {
            return Err(Unread("sticker_original_changed".into()).into());
        }
        let (mut offset, mut restarts) = (0, 0);
        while offset < data.size {
            // The message may be forgotten or edited while its picture is on the way.
            let wanted: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM sticker_sources WHERE event=? AND slot=? AND state='queued')",
            )
            .bind(event)
            .bind(slot)
            .fetch_one(store.readers())
            .await?;
            if !wanted {
                // What the collection has already stays. If this is not heard, the next picture takes its place.
                let _ = self
                    .ask_stickers(plugin, store, &key, json!({"action":"abandon"}))
                    .await;
                return Ok(Kept { digest, new: None });
            }
            // Only this part of it is read, and only for a picture the collection does not have.
            let part = data
                .part(store, offset, PART)
                .await?
                .filter(|part| !part.is_empty())
                .ok_or_else(|| Unread("sticker_original_unavailable".into()))?;
            let answer = self
                .ask_stickers(
                    plugin,
                    store,
                    &key,
                    json!({"action":"collect","platform":platform,"sha256":data.digest,"size":data.size,
                        "offset":offset,"bytes":STANDARD.encode(&part),"summary":summary}),
                )
                .await;
            let answer = match answer {
                Ok(answer) => answer,
                // A plugin that was started anew, or let everything on its way go with a forgotten message, has no
                // beginning of this one.
                Err(error)
                    if error.to_string() == TRANSFER && offset > 0 && restarts < RESTARTS =>
                {
                    (offset, restarts) = (0, restarts + 1);
                    continue;
                }
                Err(error) => {
                    if error.is::<Away>() && offset + part.len() == data.size {
                        unheard.insert((*event, *slot));
                    }
                    return Err(error);
                }
            };
            offset += part.len();
            if answer["received"] != offset {
                return Err(TRANSFER.into());
            }
        }
        Ok(Kept {
            digest,
            new: Some(new),
        })
    }
}

/// The original could not be read now; another try may.
#[derive(Debug)]
struct Unread(String);
impl std::fmt::Display for Unread {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for Unread {}

/// What holds the original is not connected yet, which is no try.
#[derive(Debug)]
struct Later;
impl std::fmt::Display for Later {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("sticker original not reachable yet")
    }
}
impl std::error::Error for Later {}

/// Whether reading an original failed because its receiver is away or has no room, which says nothing about the
/// original.
fn absent(error: &Failure) -> bool {
    error.is::<qq::NotEnqueued>()
        || error.is::<super::gateway_media::Away>()
        || error.is::<super::process::Unanswered>()
}

fn finished(state: &str) -> Option<&'static str> {
    match state {
        "confirmed" => Some("confirmed"),
        "failed" => Some("failed"),
        "unknown" => Some("unknown"),
        _ => None,
    }
}

async fn collect(hub: Arc<Hub>, store: Store, qq: qq::Hub, mut end: watch::Receiver<bool>) {
    let mut interval = tokio::time::interval(Duration::from_millis(500));
    let mut tried: HashMap<(i64, i64), (u8, Instant)> = HashMap::new();
    let mut unheard = HashSet::new();
    // The last one that had its turn: the round goes on after it, so that however many wait for their receiver, each
    // of the others is reached.
    let mut last = (0, 0);
    loop {
        tokio::select! {_=end.changed()=>break,_=interval.tick()=>{}}
        tried.retain(|_, (_, at)| at.elapsed() < Duration::from_secs(600));
        // One that was just tried makes room: what waits for its receiver holds up no other.
        let resting: Vec<String> = tried
            .iter()
            .filter(|(_, (_, at))| at.elapsed() < Duration::from_secs(5))
            .map(|((event, slot), _)| format!("{event}:{slot}"))
            .collect();
        let Ok(rows) = sqlx::query_as::<_, Waiting>(
            "SELECT event,slot,platform,summary FROM sticker_sources WHERE state='queued'
             AND event||':'||slot NOT IN(SELECT value FROM json_each(?1))
             ORDER BY (event,slot)<=(?2,?3),event,slot LIMIT 32",
        )
        .bind(json!(resting).to_string())
        .bind(last.0)
        .bind(last.1)
        .fetch_all(store.readers())
        .await
        else {
            continue;
        };
        if rows.is_empty() {
            continue;
        }
        let plugin = async { owner(&mut *store.readers().acquire().await?).await }.await;
        let Ok(Some((plugin, _))) = plugin else {
            continue;
        };
        for row in rows {
            let (event, slot, ..) = row;
            last = (event, slot);
            let before = tried.get(&(event, slot)).copied();
            let outcome = match hub.hand_in(&store, &qq, &plugin, &row, &mut unheard).await {
                Ok(kept) => Ok(kept),
                // The plugin or the environment behind it is not up: all of them wait.
                Err(error) if error.is::<Away>() || error.to_string() == ENVIRONMENT => {
                    break;
                }
                Err(error) if error.is::<Later>() => {
                    let tries = before.map_or(0, |(tries, _)| tries);
                    tried.insert((event, slot), (tries, Instant::now()));
                    continue;
                }
                Err(error) if error.is::<Unread>() || storage(&error) => {
                    let tries = before.map_or(0, |(tries, _)| tries) + 1;
                    let gone = matches!(
                        error.to_string().as_str(),
                        "sticker_source_removed"
                            | "sticker_original_expired"
                            | "sticker_not_an_image"
                            | "sticker_original_unbound"
                            | "sticker_original_changed"
                    );
                    if tries < TRIES && !gone {
                        tried.insert((event, slot), (tries, Instant::now()));
                        continue;
                    }
                    Err(code(&error, "sticker_original_unavailable"))
                }
                Err(error) => Err(code(&error, "sticker_index_failed")),
            };
            tried.remove(&(event, slot));
            let change = Change::Collected(event, slot, outcome);
            let _ = write(&store, super::Change::Sticker(change)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;

    /// A send `send` with its picture `pic`, whose own send `pic:send` has this state.
    async fn asked(name: &str, sent: &str) -> SqliteConnection {
        let data = std::env::temp_dir().join(format!("yuki-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let options = sqlx::sqlite::SqliteConnectOptions::new()
            .filename(data.join("core.sqlite"))
            .foreign_keys(false);
        let mut conn = SqliteConnection::connect_with(&options).await.unwrap();
        sqlx::raw_sql(
            "INSERT INTO executions(id,source,original_actor,state) VALUES('x',1,'p','completed');
             INSERT INTO operations(namespace,operation_id,action,target,payload,state,result) VALUES('x','send','external','send','{}','confirmed','{}');
             INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state,result) VALUES
              ('x','pic','external','sticker','{}','send',1,'intent',NULL),('x','pic:send','external','send','{}','pic',0,'dispatched','{}');
             INSERT INTO social_plans VALUES('x','send','p','entry','stage',NULL,'820','group',1,7);
             INSERT INTO social_images(namespace,operation_id,child,goal,emotion,actor,stage,entry,window,owner,digest,state,delivery)
              VALUES('x','send','pic','g','','p','stage','entry',1,'stickers','d','sending','pic:send');",
        )
        .execute(&mut conn)
        .await
        .unwrap();
        sqlx::query("UPDATE operations SET state=? WHERE operation_id='pic:send'")
            .bind(sent)
            .execute(&mut conn)
            .await
            .unwrap();
        conn
    }

    #[tokio::test]
    async fn a_receipt_that_came_meanwhile_is_the_outcome() {
        for (sent, outcome) in [("confirmed", "confirmed"), ("unknown", "unknown")] {
            let mut conn = asked(&format!("sticker-settled-{sent}"), sent).await;
            let read_before = Change::Settled("x".into(), "pic".into(), "unknown", None);
            apply(&mut conn, &read_before).await.unwrap();
            let settled: (String, String) = sqlx::query_as(
                "SELECT i.state,o.state FROM social_images i JOIN operations o ON o.operation_id=i.child",
            )
            .fetch_one(&mut conn)
            .await
            .unwrap();
            assert_eq!(settled, (outcome.to_owned(), outcome.to_owned()));
        }
    }

    #[tokio::test]
    async fn a_sticker_follows_only_the_same_revision_of_its_route() {
        let mut conn = asked("sticker-route", "dispatched").await;
        for (revision, same) in [(Some(7), true), (Some(8), false), (None, false)] {
            let at = ("stage", "entry", 1);
            let follows =
                crate::social::send::follows(&mut conn, "x", "pic:send", at, None, "820", revision);
            assert_eq!(follows.await.is_ok(), same, "{revision:?}");
        }
    }

    #[test]
    fn one_that_is_away_or_has_no_room_uses_up_no_try() {
        use crate::host::process::Unanswered;
        for error in [Unanswered::Busy, Unanswered::Unsent, Unanswered::Lost] {
            assert!(absent(&error.into()));
        }
        assert!(!absent(&"sticker_original_expired".into()));
    }
}
