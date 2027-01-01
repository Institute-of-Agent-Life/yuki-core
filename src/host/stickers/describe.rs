//! What a newly collected picture shows, read once by a model so that a search can find it (upstream emoji/library.py
//! `describe`). The look itself is bought in `vision`.
//!
//! It is one purchase for each picture, whatever platforms and messages it comes from, and a paid model request like
//! any other: on record before it leaves, counted in the usage reports, and never sent twice. Not after a restart, not
//! after an answer that never came. Without a model that sees nothing is bought, and a sticker that was not described
//! stays in the collection as it is. Once it is over, nothing in its records says whose message the picture came in.
use super::{Away, ENVIRONMENT, absent, code, owner};
use crate::{
    Result,
    host::{
        Hub,
        vision::{self, Order, Question, Said, clean},
        write,
    },
    identity::new_id,
    media::{blob::Snapshot, handles, mime, previews},
    model::{chain, drawing},
    runtime::main::Config,
    store::Store,
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::{
    collections::HashMap,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::watch;

const TASK: &str = "为共享表情图片建立检索资料：描述图片本身、图片文字、动作和表达含义，区分大笑、反讽、幸灾乐祸等。emotion_tags和usage_scenarios填写简短语义标签。不要加入聊天人物或原消息语境。\n\n只根据图片中可见的证据回答问题。与问题无关或缺乏依据的字段可以省略。\n只返回以下 JSON，不要 Markdown 代码块或额外说明：\n{\"items\":[{\"index\":1,\"ocr_text\":\"清晰文字\",\"emotion_tags\":[\"情绪标签\"],\"usage_scenarios\":[\"适用语境\"]}],\"overall_description\":\"整体观察\"}";
const STILL: &str = "本次输入为动画贴纸的静态平台预览，只描述可见画面，不推断未展示的动画。\n\n";
/// Upstream's bounds of an observation. All of it together stays well within one frame to the plugin.
const DESCRIPTION: usize = 1200;
const WRITTEN: usize = 2000;
const TAGS: usize = 40;

/// One picture the one time it waits. Its message may be forgotten and the picture come again meanwhile.
#[derive(Clone)]
pub struct Entry {
    digest: String,
    round: i64,
}

pub enum Change {
    /// Requests an earlier process left without an answer.
    Recover,
    /// Its turn has come: it counts in its sender's and its group's limits, or is over.
    Allow(Entry),
    /// The request leaves now.
    Send(Box<Purchase>),
    /// What came of a picture's request: state, error, description.
    Ended(Entry, &'static str, Option<String>, Option<Value>),
    /// The plugin wrote a description down for a platform, or an error says why it will not: digest, platform, error.
    Noted(String, String, Option<String>),
}

/// One picture's purchase, and when it is too late for it, in milliseconds.
pub struct Purchase {
    entry: Entry,
    until: i64,
    order: Order,
}

/// A sticker the collection did not have before.
#[derive(Clone)]
pub struct New {
    pub digest: String,
    pub mime: &'static str,
    pub size: usize,
    /// Whether some model could describe it.
    pub seen: bool,
}

pub(super) async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Recover => {
            unlink(conn, None).await?;
            sqlx::query("UPDATE executions SET state='held' WHERE state='running' AND origin IN(SELECT logical FROM sticker_descriptions WHERE state='sent')")
                .execute(&mut *conn)
                .await?;
            sqlx::query("UPDATE sticker_descriptions SET state='unknown' WHERE state='sent'")
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::Allow(entry) => allow(conn, entry).await,
        Change::Send(purchase) => send(conn, purchase).await,
        Change::Ended(entry, state, error, result) => {
            sqlx::query("UPDATE executions SET state=? WHERE state='running' AND origin=(SELECT logical FROM sticker_descriptions WHERE digest=? AND round=?)")
                .bind(if *state == "answered" { "completed" } else { "held" })
                .bind(&entry.digest)
                .bind(entry.round)
                .execute(&mut *conn)
                .await?;
            unlink(conn, Some(entry)).await?;
            // An error while it is out says that the last message that had the picture was forgotten since: its answer
            // is for nobody, whoever sent the picture again. The row stays, so that it is not bought again.
            sqlx::query(
                "UPDATE sticker_descriptions SET state=CASE WHEN error IS NOT NULL AND ?1='answered' THEN 'skipped' ELSE ?1 END,
                 result=CASE WHEN error IS NULL THEN ?3 END,error=coalesce(error,?2) WHERE digest=?4 AND round=?5 AND state IN('queued','sent')",
            )
            .bind(*state)
            .bind(error)
            .bind(result.as_ref().map(Value::to_string))
            .bind(&entry.digest)
            .bind(entry.round)
            .execute(conn)
            .await?;
            Ok(Value::Null)
        }
        Change::Noted(digest, platform, error) => {
            sqlx::query("UPDATE sticker_sources SET described=1 WHERE digest=? AND platform=?")
                .bind(digest)
                .bind(platform)
                .execute(&mut *conn)
                .await?;
            sqlx::query("UPDATE sticker_descriptions SET state=?,error=? WHERE digest=? AND state='answered'")
                .bind(if error.is_some() { "failed" } else { "described" })
                .bind(error)
                .bind(digest)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
    }
}

/// While a request is out, its execution depends on the messages that have the picture, so that forgetting reaches what
/// is recorded of it. After that the record is of a payment only. Without an entry, every request that is still open.
async fn unlink(conn: &mut SqliteConnection, entry: Option<&Entry>) -> Result<()> {
    sqlx::query(
        "DELETE FROM main_dependencies WHERE execution IN(SELECT x.id FROM sticker_descriptions d
         JOIN executions x ON x.origin=d.logical WHERE d.state='sent' AND (?1 IS NULL OR d.digest=?1 AND d.round=?2))",
    )
    .bind(entry.map(|entry| &entry.digest))
    .bind(entry.map(|entry| entry.round))
    .execute(conn)
    .await?;
    Ok(())
}

/// Records the purchase and its one physical request together. Nothing leaves for a picture no message has any more, or
/// that waited too long.
async fn send(conn: &mut SqliteConnection, order: &Purchase) -> Result<Value> {
    if handles::now()? > order.until {
        sqlx::query("UPDATE sticker_descriptions SET state='skipped',error='queue_timeout' WHERE digest=? AND round=? AND state='queued'")
            .bind(&order.entry.digest)
            .bind(order.entry.round)
            .execute(conn)
            .await?;
        return Ok(json!({"dispatch_now":false}));
    }
    let exec = new_id(conn).await?;
    let logical = format!("plugin-aux:sticker-description:{exec}");
    let taken = sqlx::query(
        "UPDATE sticker_descriptions SET state='sent',model=?1,logical=?2 WHERE digest=?3 AND round=?4 AND state='queued'
         AND EXISTS(SELECT 1 FROM sticker_sources WHERE digest=?3 AND state='collected')",
    )
    .bind(order.order.model())
    .bind(&logical)
    .bind(&order.entry.digest)
    .bind(order.entry.round)
    .execute(&mut *conn)
    .await?;
    if taken.rows_affected() != 1 {
        return Ok(json!({"dispatch_now":false}));
    }
    vision::open(conn, &exec, &logical).await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?,event FROM sticker_sources WHERE digest=? AND state='collected'")
        .bind(&exec)
        .bind(&order.entry.digest)
        .execute(&mut *conn)
        .await?;
    vision::dispatch(conn, &exec, &logical, &order.order).await
}

/// Counts a picture whose turn has come in the limits of who sent it and of the group, whatever the topic, or ends it
/// (`vision::within`, once for each request).
async fn allow(conn: &mut SqliteConnection, entry: &Entry) -> Result<Value> {
    let row: Option<(bool, String, Option<String>)> = sqlx::query_as(
        "SELECT d.allowed,coalesce(e.raw_actor,e.account_id),x.space FROM sticker_descriptions d
         JOIN events e ON e.id=coalesce(d.event,(SELECT min(event) FROM sticker_sources WHERE digest=d.digest AND state='collected'))
         LEFT JOIN entries x ON x.id=e.entry_id AND x.scope!='private'
         WHERE d.digest=? AND d.round=? AND d.state='queued'",
    )
    .bind(&entry.digest)
    .bind(entry.round)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((allowed, sender, place)) = row else {
        return Ok(json!({"allowed":false}));
    };
    if allowed {
        return Ok(json!({"allowed":true}));
    }
    let counted = vision::within(conn, &sender, place.as_deref()).await?;
    sqlx::query(if counted {
        "UPDATE sticker_descriptions SET allowed=1 WHERE digest=? AND round=?"
    } else {
        "UPDATE sticker_descriptions SET state='skipped',error='rate_limited' WHERE digest=? AND round=?"
    })
    .bind(&entry.digest)
    .bind(entry.round)
    .execute(conn)
    .await?;
    Ok(json!({"allowed":counted}))
}

/// Decides, once and for all, whether a new picture waits to be described. A refusal is not made up for later. One that
/// is known already, from another platform, keeps what was decided then.
pub(super) async fn admit(
    conn: &mut SqliteConnection,
    (event, slot): (i64, i64),
    new: &New,
) -> Result<()> {
    if !new.seen {
        return Ok(());
    }
    // An animated one is described by the still picture the platform gives with it, or not at all.
    let still: bool = !new.mime.starts_with("image/");
    if still {
        let given: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM sticker_previews WHERE event=? AND slot=? AND origin IS NOT NULL)",
        )
        .bind(event)
        .bind(slot)
        .fetch_one(&mut *conn)
        .await?;
        if !given {
            return Ok(());
        }
    }
    let vision = &crate::settings::get().vision;
    // The one whose turn has come waits no more.
    let waiting: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM sticker_descriptions WHERE state='queued' AND NOT allowed",
    )
    .fetch_one(&mut *conn)
    .await?;
    let error = if !still && new.size > vision.max_download_bytes {
        Some("sticker_too_large")
    } else if waiting >= vision.queue_max_pending {
        Some("queue_full")
    } else {
        None
    };
    // One whose messages all went before it was looked at was never bought: it is as new.
    sqlx::query(
        "INSERT INTO sticker_descriptions(digest,event,at,state,error) VALUES(?,?,?,?,?)
         ON CONFLICT(digest) DO UPDATE SET event=excluded.event,at=excluded.at,state=excluded.state,error=excluded.error,
          round=sticker_descriptions.round+1,allowed=0
         WHERE state='skipped' AND error='sticker_source_removed' AND logical IS NULL",
    )
    .bind(&new.digest)
    .bind(event)
    .bind(handles::now()?)
    .bind(if error.is_some() { "skipped" } else { "queued" })
    .bind(error)
    .execute(conn)
    .await?;
    Ok(())
}

pub(super) async fn seen(store: &Store) -> bool {
    matches!(vision::eye(store).await, Ok(Some(_)))
}

async fn record(store: &Store, change: Change) -> Result<Value> {
    write(
        store,
        crate::host::Change::Sticker(super::Change::Description(change)),
    )
    .await
}

/// One sticker at a time, so at most one request is ever open.
pub(super) async fn serve(hub: Arc<Hub>, store: Store, mut end: watch::Receiver<bool>) {
    let mut interval = tokio::time::interval(Duration::from_millis(500));
    let mut recovered = false;
    // Those whose picture could not be reached just now.
    let mut resting = HashMap::new();
    loop {
        tokio::select! {_=end.changed()=>break,_=interval.tick()=>{}}
        if !recovered {
            recovered = record(&store, Change::Recover).await.is_ok();
            continue;
        }
        if let Err(error) = hub.describe_next(&store, &mut resting).await
            && !error.is::<Away>()
            && error.to_string() != ENVIRONMENT
        {
            eprintln!("Sticker description pending: {error}");
        }
    }
}

impl Hub {
    async fn describe_next(
        &self,
        store: &Store,
        resting: &mut HashMap<String, Instant>,
    ) -> Result<()> {
        // What is paid for is written down before anything else is bought.
        let known: Option<(String, String, String)> = sqlx::query_as(
            "SELECT d.digest,d.result,s.platform FROM sticker_descriptions d JOIN sticker_sources s ON s.digest=d.digest
             WHERE d.result IS NOT NULL AND s.state='collected' AND NOT s.described ORDER BY d.at,d.digest,s.platform LIMIT 1",
        )
        .fetch_optional(store.readers())
        .await?;
        if let Some((digest, result, platform)) = known {
            let answer: Value = serde_json::from_str(&result)?;
            let error = match self.write_down(store, &platform, &digest, answer).await {
                Ok(()) => None,
                Err(error) if error.is::<Away>() || error.to_string() == ENVIRONMENT => {
                    return Err(error);
                }
                Err(error) => Some(code(&error, "sticker_index_failed")),
            };
            record(store, Change::Noted(digest, platform, error)).await?;
            return Ok(());
        }
        resting.retain(|_, since| since.elapsed() < Duration::from_secs(3));
        let wait = json!(resting.keys().collect::<Vec<_>>()).to_string();
        let next: Option<(String, i64, i64, i64, i64)> = sqlx::query_as(
            "SELECT d.digest,d.round,d.at,s.event,s.slot FROM sticker_descriptions d JOIN sticker_sources s ON s.digest=d.digest
             WHERE d.state='queued' AND s.state='collected' AND d.digest NOT IN(SELECT value FROM json_each(?))
             ORDER BY d.at,d.digest,s.event LIMIT 1",
        )
        .bind(wait)
        .fetch_optional(store.readers())
        .await?;
        let Some((digest, round, at, event, slot)) = next else {
            return Ok(());
        };
        let entry = Entry { digest, round };
        let ended = |state, error: Option<&str>, result| {
            Change::Ended(entry.clone(), state, error.map(str::to_owned), result)
        };
        // The wait for the picture and for a turn among all model calls counts too, and it is looked at again where the
        // payment is recorded (`send`).
        let patience = crate::settings::get().vision.queue_timeout;
        let until = at.saturating_add(i64::try_from(patience.as_millis())?);
        let Ok(left) = u64::try_from(until - handles::now()?) else {
            record(store, ended("skipped", Some("queue_timeout"), None)).await?;
            return Ok(());
        };
        let late = tokio::time::Instant::now() + Duration::from_millis(left);
        let Some(eye) = vision::eye(store).await? else {
            record(store, ended("skipped", Some("vision_not_configured"), None)).await?;
            return Ok(());
        };
        if record(store, Change::Allow(entry.clone())).await?["allowed"] != true {
            return Ok(());
        }
        let found = tokio::time::timeout_at(late, shown(store, &entry.digest, (event, slot))).await;
        let (picture, still) = match found {
            Ok(Ok(shown)) => shown,
            // Whoever holds the picture is away or busy. Nothing is paid: it waits as long as any other.
            Ok(Err(Unseen::Later)) => {
                resting.insert(entry.digest.clone(), Instant::now());
                return Ok(());
            }
            Ok(Err(Unseen::Never(why))) => {
                record(store, ended("failed", Some(why), None)).await?;
                return Ok(());
            }
            Err(_) => {
                record(store, ended("skipped", Some("queue_timeout"), None)).await?;
                return Ok(());
            }
        };
        let Ok(place) = tokio::time::timeout_at(late, chain::place()).await else {
            record(store, ended("skipped", Some("queue_timeout"), None)).await?;
            return Ok(());
        };
        let question = Question {
            task: if still {
                TASK.replacen("\n\n", STILL, 1)
            } else {
                TASK.to_owned()
            },
            labels: Vec::new(),
            incomplete: "sticker_description_incomplete",
        };
        let pictures = [(format!("sha256-{}", entry.digest), picture)];
        let leave = |order| {
            let entry = entry.clone();
            let purchase = Purchase {
                entry,
                until,
                order,
            };
            record(store, Change::Send(Box::new(purchase)))
        };
        let bought = vision::buy(store, &eye, &question, &pictures, &place, leave, read).await?;
        let done = match bought {
            None => return Ok(()),
            Some(Said::Answer(answer)) => ended("answered", None, Some(answer)),
            Some(Said::Nothing(why)) => ended("failed", Some(&why), None),
            Some(Said::Unknown) => ended("unknown", None, None),
        };
        record(store, done).await?;
        Ok(())
    }

    async fn write_down(
        &self,
        store: &Store,
        platform: &str,
        digest: &str,
        answer: Value,
    ) -> Result<()> {
        let (plugin, _) = owner(&mut *store.readers().acquire().await?)
            .await?
            .ok_or(Away)?;
        let args = json!({"action":"annotate","platform":platform,"sha256":digest,"description":answer["description"],
            "tags":answer["tags"],"ocr_text":answer["ocr_text"]});
        let done = self
            .ask_stickers(&plugin, store, &format!("describe:{digest}"), args)
            .await?;
        // The sticker's entry was deleted since. It stays deleted, and nothing was written down.
        if done["annotated"] != true {
            return Err("sticker_metadata_missing".into());
        }
        Ok(())
    }
}

/// Why there is no picture to show.
enum Unseen {
    /// Whoever holds it is not there or has no room now.
    Later,
    Never(&'static str),
}
impl From<&'static str> for Unseen {
    fn from(why: &'static str) -> Self {
        Self::Never(why)
    }
}

/// The picture as a vision model takes it, read from the kept original and checked against its digest, or the
/// platform's still picture of an animation. True for the latter.
async fn shown(
    store: &Store,
    digest: &str,
    source: (i64, i64),
) -> std::result::Result<(Vec<u8>, bool), Unseen> {
    let bytes: Option<Vec<u8>> =
        sqlx::query_scalar("SELECT bytes FROM media_objects WHERE digest=?")
            .bind(digest)
            .fetch_optional(store.readers())
            .await
            .map_err(|_| "sticker_original_unavailable")?;
    let kept = Snapshot::new(bytes.ok_or("sticker_original_unavailable")?)
        .map_err(|_| "sticker_original_unavailable")?;
    if kept.digest != digest {
        return Err("sticker_original_changed".into());
    }
    let vision = &crate::settings::get().vision;
    let still = !mime(&kept).starts_with("image/");
    let picture = if still {
        let found = match previews::of(store, None, source, source).await {
            Err(error) if absent(&error) => return Err(Unseen::Later),
            found => found.ok().flatten().ok_or("sticker_preview_unavailable")?,
        };
        if found.data.len() > vision.max_download_bytes {
            return Err("sticker_too_large".into());
        }
        found
    } else {
        kept
    };
    let most = vision.prepared_bytes();
    let ready = tokio::task::spawn_blocking(move || drawing::readable_picture(&picture.data, most))
        .await
        .map_err(|_| "sticker_original_unavailable")??;
    Ok((ready, still))
}

fn read(cfg: &Config, raw: &str) -> std::result::Result<Value, &'static str> {
    let text = vision::written(cfg, raw)?;
    let seen = vision::object(&text).ok_or("invalid_response")?;
    let items = seen["items"].as_array().map_or(&[][..], Vec::as_slice);
    let mut tags: Vec<String> = Vec::new();
    for field in items
        .iter()
        .flat_map(|item| [&item["emotion_tags"], &item["usage_scenarios"]])
    {
        for tag in field.as_array().into_iter().flatten().take(20) {
            let tag = clean(tag, 100);
            if !tag.is_empty() && !tags.contains(&tag) && tags.len() < TAGS {
                tags.push(tag);
            }
        }
    }
    let written: Vec<_> = items
        .iter()
        .map(|item| clean(&item["ocr_text"], WRITTEN))
        .filter(|text| !text.is_empty())
        .collect();
    let written: String = written.join("\n").chars().take(WRITTEN).collect();
    let description = clean(&seen["overall_description"], DESCRIPTION);
    if description.is_empty() && tags.is_empty() && written.is_empty() {
        return Err("invalid_response");
    }
    Ok(json!({"description":description,"tags":tags,"ocr_text":written}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::Connection;

    /// Messages 1 and 2 of two people in two topics of the group `g`, each with the picture `d`.
    async fn collected(name: &str) -> SqliteConnection {
        let data = std::env::temp_dir().join(format!("yuki-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let options = sqlx::sqlite::SqliteConnectOptions::new()
            .filename(data.join("core.sqlite"))
            .foreign_keys(false);
        let mut conn = SqliteConnection::connect_with(&options).await.unwrap();
        sqlx::raw_sql(
            "INSERT INTO entries(id,scope,space,topic) VALUES('t1','group','g','1'),('t2','group','g','2');
             INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,bot_stage,observed_at,envelope,mentions)
              VALUES(1,'s','1','t1','a','p','b',0,'{}','[]'),(2,'s','2','t2','a','q','b',0,'{}','[]');
             INSERT INTO sticker_sources(event,slot,platform,summary,state,digest) VALUES(1,0,'qq','','collected','d');",
        )
        .execute(&mut conn)
        .await
        .unwrap();
        conn
    }

    fn new() -> New {
        New {
            digest: "d".into(),
            mime: "image/png",
            size: 1,
            seen: true,
        }
    }

    async fn standing(conn: &mut SqliteConnection) -> (String, Option<String>, i64) {
        sqlx::query_as("SELECT state,error,(SELECT count(*) FROM sticker_description_limits) FROM sticker_descriptions")
            .fetch_one(conn)
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn a_group_is_limited_over_all_its_topics_and_a_request_counts_once_when_its_turn_comes()
    {
        let mut conn = collected("sticker-limits").await;
        let turn = Change::Allow(Entry {
            digest: "d".into(),
            round: 1,
        });
        admit(&mut conn, (1, 0), &new()).await.unwrap();
        assert_eq!(standing(&mut conn).await, ("queued".into(), None, 0));
        for _ in 0..2 {
            assert_eq!(apply(&mut conn, &turn).await.unwrap()["allowed"], true);
        }
        assert_eq!(standing(&mut conn).await, ("queued".into(), None, 1));
        // The other topic has used up what the group may ask for.
        sqlx::raw_sql("DELETE FROM sticker_descriptions; DELETE FROM sticker_description_limits; UPDATE sticker_sources SET event=2")
            .execute(&mut conn)
            .await
            .unwrap();
        for _ in 0..crate::settings::get().vision.per_group {
            sqlx::query("INSERT INTO sticker_description_limits VALUES(?,'another',?)")
                .bind(handles::now().unwrap())
                .bind(vision::bucket("g").unwrap())
                .execute(&mut conn)
                .await
                .unwrap();
        }
        admit(&mut conn, (2, 0), &new()).await.unwrap();
        assert_eq!(apply(&mut conn, &turn).await.unwrap()["allowed"], false);
        let (state, error, _) = standing(&mut conn).await;
        assert_eq!(
            (state.as_str(), error.as_deref()),
            ("skipped", Some("rate_limited"))
        );
    }

    #[tokio::test]
    async fn the_late_end_of_an_earlier_wait_settles_nothing_of_the_next() {
        let mut conn = collected("sticker-rounds").await;
        admit(&mut conn, (1, 0), &new()).await.unwrap();
        // The message goes and the picture comes in another while the first is still looked at.
        sqlx::raw_sql(
            "UPDATE sticker_sources SET digest=NULL;
             INSERT INTO sticker_sources(event,slot,platform,summary,state,digest) VALUES(2,0,'qq','','collected','d');",
        )
        .execute(&mut conn)
        .await
        .unwrap();
        admit(&mut conn, (2, 0), &new()).await.unwrap();
        let end = |round| {
            let entry = Entry {
                digest: "d".into(),
                round,
            };
            Change::Ended(entry, "failed", Some("sticker_too_large".into()), None)
        };
        apply(&mut conn, &end(1)).await.unwrap();
        assert_eq!(standing(&mut conn).await.0, "queued");
        apply(&mut conn, &end(2)).await.unwrap();
        assert_eq!(standing(&mut conn).await.0, "failed");
    }

    fn said(content: &str) -> Value {
        json!({"choices":[{"finish_reason":"stop","message":{"content":content}}]})
    }

    fn read(answer: &Value) -> std::result::Result<Value, &'static str> {
        let chat = json!({"endpoint":"http://127.0.0.1:1/v1/chat/completions","model":"m","name":"Yuki","merge_ms":0,
            "root_slots":1,"max_input_units":1,"max_output":1,"key_env":null,"binding_endpoint":null});
        super::read(&serde_json::from_value(chat).unwrap(), &answer.to_string())
    }

    #[test]
    fn an_answer_becomes_tags_without_repeats_and_its_text() {
        let answer = said(
            "```json\n{\"items\":[{\"ocr_text\":\"加油\",\"emotion_tags\":[\"开心\",\"开心\",\" \"],\"usage_scenarios\":[\"庆祝\"]}],\"overall_description\":\"一只猫\\n在笑\"}\n```",
        );
        assert_eq!(
            read(&answer).unwrap(),
            json!({"description":"一只猫 在笑","tags":["开心","庆祝"],"ocr_text":"加油"})
        );
    }

    #[test]
    fn a_refusal_or_prose_is_no_description() {
        assert_eq!(read(&said("一只猫")).unwrap_err(), "invalid_response");
        assert_eq!(read(&said("{}")).unwrap_err(), "invalid_response");
        let mut refused = said("{\"overall_description\":\"x\"}");
        refused["choices"][0]["finish_reason"] = json!("content_filter");
        assert_eq!(read(&refused).unwrap_err(), "content_refused");
    }

    #[test]
    fn the_longest_answer_fits_one_frame() {
        let long = "😀".repeat(5000);
        let tags: Vec<_> = (0..20).map(|n| format!("{n}{long}")).collect();
        let item = json!({"ocr_text":long,"emotion_tags":tags,"usage_scenarios":tags});
        let seen = json!({"items":vec![item; 9],"overall_description":long}).to_string();
        assert!(read(&said(&seen)).unwrap().to_string().len() < super::super::MESSAGE);
    }
}
