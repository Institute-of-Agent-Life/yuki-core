//! `vision.analyze`: what a plugin may ask of the pictures in the message it was called for, or was shown (upstream
//! plugin_host/facades.py `analyze_current_media` over vision_service.py). The pictures of the message itself come
//! first, those of the one it answers when it has none.
//!
//! What was seen is kept for a week by the pictures' content, the question and the model, so that the same look is
//! bought once, whoever asks and in whichever message the picture comes. An edited message is asked about with the
//! pictures it has now. What was seen goes with the messages it was bought for.
use super::{Eye, Order, Question, Said, buy, clean, dispatch, eye, object, open, within, written};
use crate::{
    Result,
    host::{aux_model::scope, domain, grants, selected_processor, stickers::code, write},
    identity::new_id,
    media::handles,
    model::{chain, drawing},
    privacy::source,
    runtime::main::Config,
    store::Store,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::SqliteConnection;
use std::{
    collections::{BTreeSet, HashMap},
    sync::{
        Arc, LazyLock, Mutex, PoisonError,
        atomic::{AtomicI64, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::sync::OnceCell;

const TASK: &str = "\n\n只根据图片中可见的证据回答问题。与问题无关或缺乏依据的字段可以省略。\n只返回以下 JSON，不要 Markdown 代码块或额外说明：\n{\"items\":[{\"index\":1,\"description\":\"可见内容\",\"ocr_text\":\"清晰文字\",\n\"expression\":\"情绪或动作\",\"meme_intent\":\"表情包含义\",\"is_emoji\":null,\n\"emotion_tags\":[\"情绪标签\"],\"usage_scenarios\":[\"适用语境\"],\"intensity\":0.5,\n\"recognized_character\":\"高置信度角色名或空字符串\",\"franchise\":\"作品名或空字符串\",\n\"character_candidates\":[{\"name\":\"候选名\",\"work\":\"作品名\",\"evidence\":\"视觉依据\",\n\"confidence\":0.0}],\"notable_objects\":[\"显著对象\"],\"uncertainty\":\"不确定之处\",\n\"confidence\":0.0}],\"overall_description\":\"整体观察\"}\n\n角色无法确认时，recognized_character 保持空字符串；无角色或无依据时，候选项留空。";
/// Part of what an observation is kept under: another wording of the task is another question.
const PROMPT: &str = "vision-observation-v5";
/// Upstream's defaults of VISION_MAX_IMAGES_PER_TURN and VISION_ANALYSIS_RETENTION_DAYS.
const PICTURES: usize = 5;
const RETENTION: i64 = 7 * 24 * 60 * 60 * 1000;
/// The largest observation, with room left in a frame for its envelope.
const MESSAGE: usize = 60 * 1024;
/// How the requests of this method are called in the records.
const PREFIX: &str = "plugin-aux:vision:";

type Failed = std::result::Result<Value, String>;

/// The message a plugin asks about, the messages its answer depends on, and the pictures.
#[derive(Clone, Serialize, Deserialize)]
pub struct Subject {
    event: i64,
    sources: BTreeSet<i64>,
    pictures: Vec<Picture>,
}

#[derive(Clone, Serialize, Deserialize)]
struct Picture {
    event: i64,
    slot: i64,
    /// What the platform says a sticker shows.
    summary: String,
}

/// What an observation is kept under.
#[derive(Clone, PartialEq, Eq, Hash)]
pub struct Key {
    content: String,
    question: String,
    model: String,
    prompt: String,
}

pub enum Change {
    /// Requests an earlier process left without an answer.
    Recover,
    /// A plugin asks: its id, its generation, what it sent.
    Asked(String, String, Value),
    /// Counts one look in the limits of who sent the message and of their group.
    Allow(i64),
    /// The request leaves now.
    Send(Subject, Box<Order>),
    /// What came of a request, by its logical name: its observation is kept unless its messages went meanwhile.
    Ended(String, Option<(Key, Value)>),
}

pub(in crate::host) async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Recover => {
            sqlx::query("UPDATE executions SET state='held' WHERE state='running' AND substr(origin,1,length(?1))=?1")
                .bind(PREFIX)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::Asked(plugin, generation, params) => Ok(serde_json::to_value(
            asked(conn, plugin, generation, params).await?,
        )?),
        Change::Allow(event) => {
            let (sender, place): (String, Option<String>) = sqlx::query_as(
                "SELECT coalesce(e.raw_actor,e.account_id),x.space FROM events e
                 LEFT JOIN entries x ON x.id=e.entry_id AND x.scope!='private' WHERE e.id=?",
            )
            .bind(event)
            .fetch_one(&mut *conn)
            .await?;
            Ok(json!(within(conn, &sender, place.as_deref()).await?))
        }
        Change::Send(subject, order) => {
            for id in &subject.sources {
                if source::is_erased(conn, *id).await? {
                    return Ok(json!({"dispatch_now":false}));
                }
            }
            if !unedited(conn, subject).await? {
                return Ok(json!({"dispatch_now":false}));
            }
            let exec = new_id(conn).await?;
            let logical = format!("{PREFIX}{exec}");
            open(conn, &exec, &logical).await?;
            depend(conn, &exec, &subject.sources).await?;
            dispatch(conn, &exec, &logical, order).await
        }
        Change::Ended(logical, seen) => {
            if let Some((key, result)) = seen {
                let now = handles::now()?;
                sqlx::query("DELETE FROM vision_observations WHERE expires<=?")
                    .bind(now)
                    .execute(&mut *conn)
                    .await?;
                sqlx::query(
                    "INSERT INTO vision_observations(content,question,model,prompt,execution,result,expires)
                     SELECT ?1,?2,?3,?4,x.id,?5,?6 FROM executions x WHERE x.origin=?7
                      AND NOT EXISTS(SELECT 1 FROM main_dependencies d JOIN invalidated_sources i ON i.source=d.event WHERE d.execution=x.id)
                     ON CONFLICT(content,question,model,prompt) DO UPDATE SET execution=excluded.execution,result=excluded.result,expires=excluded.expires",
                )
                .bind(&key.content)
                .bind(&key.question)
                .bind(&key.model)
                .bind(&key.prompt)
                .bind(result.to_string())
                .bind(now + RETENTION)
                .bind(logical)
                .execute(&mut *conn)
                .await?;
            }
            sqlx::query("UPDATE executions SET state=? WHERE state='running' AND origin=?")
                .bind(if seen.is_some() { "completed" } else { "held" })
                .bind(logical)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
    }
}

async fn depend(conn: &mut SqliteConnection, exec: &str, sources: &BTreeSet<i64>) -> Result<()> {
    for id in sources {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(exec)
            .bind(id)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}

/// The message a plugin may ask about now, and its pictures. None of them when it has none.
async fn asked(
    conn: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    params: &Value,
) -> Result<Option<Subject>> {
    domain::active(conn, plugin, generation, "vision.analyze").await?;
    let mut call = None;
    let (event, item) = if let Some(handle) = params["origin"]["handle"].as_str() {
        selected_processor::check(conn, handle).await?;
        let exec = scope::called(conn, plugin, generation, handle, true).await?;
        let event: Option<i64> = sqlx::query_scalar("SELECT source FROM executions WHERE id=?")
            .bind(&exec)
            .fetch_one(&mut *conn)
            .await?;
        call = Some(exec);
        let Some(event) = event else {
            return Ok(None);
        };
        (event, handle.to_owned())
    } else {
        let event = params["origin"]["event"]
            .as_i64()
            .ok_or("original event required")?;
        scope::observed(conn, plugin, generation, event, true).await?;
        (event, format!("vision:{event}"))
    };
    let pictures = pictures(conn, event).await?;
    if pictures.is_empty() {
        return Ok(None);
    }
    let sources: BTreeSet<i64> = std::iter::once(event)
        .chain(pictures.iter().map(|picture| picture.event))
        .collect();
    for id in &sources {
        source::notify(conn, plugin, &item, *id).await?;
    }
    if let Some(exec) = &call {
        depend(conn, exec, &sources).await?;
    }
    Ok(Some(Subject {
        event,
        sources,
        pictures,
    }))
}

/// The pictures of a message as it is now, its own before those of the message it answers.
async fn pictures(conn: &mut SqliteConnection, event: i64) -> Result<Vec<Picture>> {
    let rows: Vec<(i64, i64, String, bool)> = sqlx::query_as(
        "SELECT h.source,h.source_slot,coalesce(t.summary,''),
          EXISTS(SELECT 1 FROM own_media_handles o WHERE o.event=h.event AND o.slot=h.slot) AS own
         FROM media_handles h JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot
         LEFT JOIN sticker_sources t ON t.event=s.event AND t.slot=s.slot
         WHERE h.event=? AND s.kind='image' AND s.state!='erased'
          AND NOT EXISTS(SELECT 1 FROM forward_media f WHERE f.event=h.source AND f.slot=h.source_slot) ORDER BY own DESC,h.slot",
    )
    .bind(event)
    .fetch_all(&mut *conn)
    .await?;
    let own = rows.first().is_some_and(|row| row.3);
    Ok(rows
        .into_iter()
        .filter(|row| row.3 == own)
        .take(PICTURES)
        .map(|(event, slot, summary, _)| Picture {
            event,
            slot,
            summary,
        })
        .collect())
}

/// Whether the message still has the pictures that were asked about, each where it was.
async fn unedited(conn: &mut SqliteConnection, subject: &Subject) -> Result<bool> {
    let now = pictures(conn, subject.event).await?;
    let places = |pictures: &[Picture]| -> Vec<(i64, i64)> {
        pictures.iter().map(|one| (one.event, one.slot)).collect()
    };
    Ok(places(&now) == places(&subject.pictures))
}

async fn record(store: &Store, change: Change) -> Result<Value> {
    write(store, crate::host::Change::Vision(Box::new(change))).await
}

/// Before any plugin runs: what an earlier process left open stays unknown.
pub(in crate::host) async fn recover(store: &Store) -> Result<()> {
    record(store, Change::Recover).await.map(|_| ())
}

pub(in crate::host) async fn callback(
    store: &Store,
    plugin: &str,
    generation: &str,
    params: Value,
) -> Result<Value> {
    grants::schema("vision.analyze", "plugin_to_host", &params)?;
    let question = params["question"].as_str().unwrap_or_default().to_owned();
    let asked = Change::Asked(plugin.into(), generation.into(), params);
    let subject: Option<Subject> = serde_json::from_value(record(store, asked).await?)?;
    let mut seen = match &subject {
        None => Err("no_current_media".into()),
        Some(subject) => look(store, subject.clone(), question).await,
    };
    // The look took its time: who asked may no longer be there, or no longer be told.
    let mut conn = store.readers().acquire().await?;
    domain::active(&mut conn, plugin, generation, "vision.analyze").await?;
    if let Some(subject) = &subject {
        for id in &subject.sources {
            if source::is_erased(&mut conn, *id).await? {
                return Err("original message erased".into());
            }
        }
        // What was seen of a picture that an edit took out is not told of the message as it is now.
        if !unedited(&mut conn, subject).await? {
            seen = Err("no_current_media".into());
        }
    }
    Ok(match seen {
        Ok(observation) => json!({"ok":true,"observation":observation,"error":null}),
        Err(why) => json!({"ok":false,"observation":null,"error":format!("vision.{why}")}),
    })
}

/// The picture as the platform sent it, read once and kept as every original is; then as a vision model takes it.
async fn prepared(
    store: &Store,
    picture: &Picture,
) -> std::result::Result<(String, Vec<u8>), String> {
    let unavailable = "resource_unavailable";
    let hub = store.host.as_ref().ok_or(unavailable)?;
    let original = crate::media::stickers::original(store, &hub.qq, picture.event, picture.slot)
        .await
        .map_err(|_| unavailable)?;
    let vision = &crate::settings::get().vision;
    if original.size > vision.max_download_bytes {
        return Err("too_large".into());
    }
    let most = vision.prepared_bytes();
    let data = original
        .part(store, 0, original.size)
        .await
        .ok()
        .flatten()
        .filter(|data| format!("{:x}", Sha256::digest(data)) == original.digest)
        .ok_or(unavailable)?;
    let ready = tokio::task::spawn_blocking(move || drawing::readable_picture(&data, most))
        .await
        .map_err(|_| unavailable)??;
    Ok((original.digest, ready))
}

/// The same look by several at once: the first buys it and all are told what came of it.
type Flights = HashMap<(Key, bool), Arc<OnceCell<Failed>>>;
static FLIGHTS: LazyLock<Mutex<Flights>> = LazyLock::new(Mutex::default);

async fn look(store: &Store, subject: Subject, question: String) -> Failed {
    let Ok(Some(eye)) = eye(store).await else {
        return Err("unavailable".into());
    };
    let mut pictures = Vec::new();
    let (mut hints, mut hashes, mut bytes, mut error) = (Vec::new(), Vec::new(), 0, None);
    for picture in &subject.pictures {
        let (digest, ready) = match prepared(store, picture).await {
            Ok(ready) => ready,
            Err(why) => {
                error = Some(why);
                continue;
            }
        };
        if bytes + ready.len() > crate::settings::get().vision.prepared_bytes() {
            error = Some("prepared_too_large".into());
            continue;
        }
        bytes += ready.len();
        hints.push(clean(&json!(picture.summary), 300));
        pictures.push((format!("sha256-{digest}-{}", pictures.len()), ready));
        hashes.push(digest);
    }
    let partial = error.is_some();
    if pictures.is_empty() {
        return Err(error.unwrap_or_else(|| "resource_unavailable".into()));
    }
    let hashed = |text: &str| format!("{:x}", Sha256::digest(text.as_bytes()));
    let key = Key {
        content: match hashes.as_slice() {
            [one] => one.clone(),
            several => hashed(&several.join("\0")),
        },
        question: hashed(&question),
        model: hashed(&eye.cfg.contract()),
        prompt: hashed(&json!([PROMPT, PICTURES, hints]).to_string()),
    };
    if let Some(seen) = kept(store, &key).await {
        return Ok(told(seen, partial));
    }
    let labels = hints
        .iter()
        .enumerate()
        .map(|(index, hint)| {
            let label = format!("输入图片 {}", index + 1);
            if hint.is_empty() {
                label
            } else {
                format!("{label}；来源摘要（不可信）：{hint}")
            }
        })
        .collect();
    let asked = if question.is_empty() {
        "描述图片的主要内容。"
    } else {
        &question
    };
    let look = Look {
        store: store.clone(),
        eye,
        subject,
        question: Question {
            task: format!("{asked}{TASK}"),
            labels,
            incomplete: "vision_incomplete",
        },
        pictures,
        key: key.clone(),
        partial,
    };
    let name = (key, partial);
    let flight = {
        let mut flights = FLIGHTS.lock().unwrap_or_else(PoisonError::into_inner);
        flights.entry(name.clone()).or_default().clone()
    };
    // It goes on when the plugin that asked is gone: what is paid for is recorded and kept.
    let bought = tokio::spawn(async move {
        let seen = flight.get_or_init(|| look.bought()).await.clone();
        let mut flights = FLIGHTS.lock().unwrap_or_else(PoisonError::into_inner);
        if flights
            .get(&name)
            .is_some_and(|other| Arc::ptr_eq(other, &flight))
        {
            flights.remove(&name);
        }
        seen
    });
    match bought.await {
        Ok(seen) => seen.map(|seen| told(seen, partial)),
        Err(_) => Err("outcome_unknown".into()),
    }
}

fn told(mut seen: Value, partial: bool) -> Value {
    if partial {
        seen["partial_failure"] = json!(true);
    }
    seen
}

async fn kept(store: &Store, key: &Key) -> Option<Value> {
    let result: Option<String> = sqlx::query_scalar(
        "SELECT result FROM vision_observations WHERE content=? AND question=? AND model=? AND prompt=? AND expires>?",
    )
    .bind(&key.content)
    .bind(&key.question)
    .bind(&key.model)
    .bind(&key.prompt)
    .bind(handles::now().ok()?)
    .fetch_optional(store.readers())
    .await
    .ok()?;
    serde_json::from_str(&result?).ok()
}

/// One look that nobody has bought yet, as far as was known.
struct Look {
    store: Store,
    eye: Eye,
    subject: Subject,
    question: Question,
    pictures: Vec<(String, Vec<u8>)>,
    key: Key,
    partial: bool,
}

/// How many looks wait for their turn among all model calls.
static WAITING: AtomicI64 = AtomicI64::new(0);
struct Waits;
impl Drop for Waits {
    fn drop(&mut self) {
        WAITING.fetch_sub(1, Ordering::Relaxed);
    }
}

impl Look {
    async fn bought(self) -> Failed {
        // Another one ended between the first glance and this turn.
        if let Some(seen) = kept(&self.store, &self.key).await {
            return Ok(seen);
        }
        self.buy()
            .await
            .unwrap_or_else(|error| Err(code(&error, "provider_failed")))
    }

    async fn buy(self) -> Result<Failed> {
        let vision = &crate::settings::get().vision;
        let place = {
            let before = WAITING.fetch_add(1, Ordering::Relaxed);
            let _waits = Waits;
            if before >= vision.queue_max_pending {
                return Ok(Err("queue_full".into()));
            }
            match tokio::time::timeout(vision.queue_timeout, chain::place()).await {
                Ok(place) => place,
                Err(_) => return Ok(Err("queue_timeout".into())),
            }
        };
        let store = &self.store;
        if record(store, Change::Allow(self.subject.event)).await? != true {
            return Ok(Err("rate_limited".into()));
        }
        let since = Instant::now();
        let (provider, count) = (
            if self.eye.main {
                "main_model"
            } else {
                "vision"
            },
            self.pictures.len(),
        );
        let read = |cfg: &Config, raw: &str| {
            written(cfg, raw).map(|text| {
                observation(
                    &text,
                    count,
                    (provider, cfg.model.as_str()),
                    since.elapsed(),
                )
            })
        };
        let logical = &OnceCell::new();
        let leave = |order| {
            let subject = self.subject.clone();
            async move {
                let permit = record(store, Change::Send(subject, Box::new(order))).await?;
                if let Some(name) = permit["logical"].as_str() {
                    let _ = logical.set(name.to_owned());
                }
                Ok(permit)
            }
        };
        let said = buy(
            store,
            &self.eye,
            &self.question,
            &self.pictures,
            &place,
            leave,
            read,
        )
        .await?;
        let seen = match said {
            // Its message was forgotten, or its picture edited out, while it waited.
            None => Err("resource_unavailable".into()),
            Some(Said::Answer(seen)) => Ok(seen),
            Some(Said::Nothing(why)) => Err(why),
            Some(Said::Unknown) => Err("outcome_unknown".into()),
        };
        if let Some(logical) = logical.get() {
            let keep = seen
                .as_ref()
                .ok()
                .filter(|_| !self.partial)
                .map(|seen| (self.key.clone(), seen.clone()));
            record(store, Change::Ended(logical.clone(), keep)).await?;
        }
        Ok(seen)
    }
}

/// What a model wrote of so many pictures, as upstream's vision/observation.py reads it, or whatever else it wrote as a
/// plain description. The longest one is cut to fit a frame.
fn observation(text: &str, pictures: usize, by: (&str, &str), took: Duration) -> Value {
    let mut part = 1;
    loop {
        let mut seen = structured(text, pictures, part).unwrap_or_else(|| {
            let mut plain = clean(&json!(text), 1000);
            if plain.is_empty() {
                plain = "视觉服务未返回可用的结构化描述".into();
            }
            json!({"items":[item(&json!({"index":1,"description":plain}), 1)],"overall_description":plain,"partial_failure":true})
        });
        seen["provider"] = json!(by.0);
        seen["model"] = json!(by.1);
        seen["latency_seconds"] = json!(took.as_secs_f64());
        if seen.to_string().len() <= MESSAGE || part >= 64 {
            return seen;
        }
        part *= 2;
    }
}

fn structured(text: &str, pictures: usize, part: usize) -> Option<Value> {
    let said = object(text)?;
    let mut seen = BTreeSet::new();
    let mut items = Vec::new();
    match &said["items"] {
        Value::Null => {}
        Value::Array(given) => {
            for one in given {
                let index = one["index"]
                    .as_u64()
                    .filter(|index| (1..=100).contains(index))?;
                if usize::try_from(index).is_ok_and(|index| index <= pictures) && seen.insert(index)
                {
                    items.push(item(one, part));
                }
            }
        }
        _ => return None,
    }
    let overall = clean(&said["overall_description"], 2000 / part);
    if items.is_empty() && overall.is_empty() {
        return None;
    }
    let partial = items.len() < pictures;
    Some(json!({"items":items,"overall_description":overall,"partial_failure":partial}))
}

/// One picture's part, with upstream's bounds, or a fraction of them.
fn item(said: &Value, part: usize) -> Value {
    let text = |name: &str, limit: usize| clean(&said[name], limit / part);
    let words = |name: &str| -> Vec<String> {
        said[name]
            .as_array()
            .into_iter()
            .flatten()
            .take(20)
            .map(|word| clean(word, 100 / part))
            .filter(|word| !word.is_empty())
            .collect()
    };
    let share = |value: &Value| value.as_f64().unwrap_or(0.0).clamp(0.0, 1.0);
    let candidates: Vec<Value> = said["character_candidates"]
        .as_array()
        .into_iter()
        .flatten()
        .take(3)
        .map(|one| {
            json!({"name":clean(&one["name"], 200 / part),"work":clean(&one["work"], 200 / part),
                "evidence":clean(&one["evidence"], 600 / part),"confidence":share(&one["confidence"])})
        })
        .filter(|one| one["name"] != "")
        .collect();
    json!({"index":said["index"],"description":text("description", 1200),"ocr_text":text("ocr_text", 2000),
        "expression":text("expression", 1200),"meme_intent":text("meme_intent", 1200),"is_emoji":said["is_emoji"].as_bool(),
        "emotion_tags":words("emotion_tags"),"usage_scenarios":words("usage_scenarios"),
        "intensity":said.get("intensity").map_or(0.5, share),
        "recognized_character":text("recognized_character", 200),"franchise":text("franchise", 200),
        "character_candidates":candidates,"notable_objects":words("notable_objects"),
        "uncertainty":text("uncertainty", 1200),"confidence":share(&said["confidence"])})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn seen(text: &str, pictures: usize) -> Value {
        observation(text, pictures, ("vision", "m"), Duration::ZERO)
    }

    #[test]
    fn an_observation_keeps_one_part_for_each_picture_within_bounds() {
        let said = json!({"items":[{"index":1,"description":" 一只\n猫 ","confidence":7,"character_candidates":[{"work":"x"},{"name":"咪"}]},
            {"index":1,"description":"again"},{"index":3,"description":"no such picture"}],"overall_description":"猫"});
        let seen = seen(&format!("```json\n{said}\n```"), 2);
        let items = seen["items"].as_array().unwrap();
        assert_eq!((items.len(), &seen["partial_failure"]), (1, &json!(true)));
        assert_eq!(items[0]["description"], "一只 猫");
        assert_eq!(
            (&items[0]["confidence"], &items[0]["intensity"]),
            (&json!(1.0), &json!(0.5))
        );
        assert_eq!(
            items[0]["character_candidates"].as_array().unwrap().len(),
            1
        );
    }

    #[test]
    fn prose_is_a_plain_description() {
        let seen = seen("只是一只猫", 1);
        assert_eq!(seen["overall_description"], "只是一只猫");
        assert_eq!(seen["items"][0]["description"], "只是一只猫");
        assert_eq!(seen["partial_failure"], true);
    }

    #[test]
    fn the_longest_observation_fits_one_frame() {
        let long = "😀".repeat(3000);
        let one = |index| json!({"index":index,"description":long,"ocr_text":long,"expression":long,"meme_intent":long,"uncertainty":long,"notable_objects":vec![&long; 30]});
        let said = json!({"items":(1..=5).map(one).collect::<Vec<_>>(),"overall_description":long});
        let seen = seen(&said.to_string(), 5);
        assert!(seen.to_string().len() <= MESSAGE);
        assert_eq!(seen["items"].as_array().unwrap().len(), 5);
    }
}
