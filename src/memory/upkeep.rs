//! Memory upkeep of a normal install, as upstream's scheduled Dream and self-reflection do it. A run is one reached
//! slot, an item one model call. The Host picks what is due, writes each call's input, reads its reply and applies it;
//! the official plugin only keeps the clock, groups similar facts from their numbers and asks the model.
mod apply;
mod facts;
mod material;
mod output;

use super::{layers, rank, scope};
use crate::{Result, identity::new_id, settings};
use chrono::{DateTime, Timelike, Utc};
use facts::Fact;
pub(crate) use material::Prepared;
use output::Invalid;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// Facts of one partition a page compares; the changed and the newest come first.
const PARTITION: usize = 1500;
/// A page ends after this many facts or pairs, which keeps it far below one frame.
const PAGE_FACTS: usize = 3000;
const PAGE_PAIRS: usize = 15_000;
/// A conversation whose batch fails this often is read past.
const FAILURES: i64 = 3;

/// One model call of a run.
pub(crate) struct Item {
    pub id: String,
    pub kind: String,
    pub run: String,
    pub state: String,
    pub reason: Option<String>,
    pub attempt: i64,
    pub execution: String,
    pub aliases: Value,
    pub dream: Option<String>,
}
impl Item {
    /// The key its paid call is kept under: one for the first call, one for the single repair.
    pub(crate) fn call(&self) -> String {
        format!("{}:{}", self.id, self.attempt)
    }
    pub(crate) fn purpose(&self) -> &'static str {
        match self.kind.as_str() {
            "reflect" => "reflect",
            "distill" => "distill",
            "cluster" => "dream",
            _ => "select",
        }
    }
}
pub(crate) enum Claim {
    /// An item whose input is written already.
    Open(Item),
    /// A new item: the caller gives it an execution, then calls `opened`.
    New(String, Box<Prepared>),
    /// Nothing to ask now; the phase says what the run waits for.
    Idle(String),
}
pub(crate) enum Reply {
    Value(Value),
    Invalid(&'static str),
    Failed(&'static str),
}

/// The latest of these hours reached by now, as a date and an hour of the zone.
fn slot(now: DateTime<Utc>, zone: &str, hours: &[u32]) -> Result<String> {
    let local = now.with_timezone(&zone.parse::<chrono_tz::Tz>()?);
    let last = hours.iter().copied().max().ok_or("an hour is required")?;
    let (day, hour) = match hours.iter().copied().filter(|h| *h <= local.hour()).max() {
        Some(hour) => (local.date_naive(), hour),
        None => (
            local
                .date_naive()
                .pred_opt()
                .ok_or("date outside calendar")?,
            last,
        ),
    };
    Ok(format!("{day}:{hour:02}"))
}

pub(crate) fn enabled(kind: &str) -> bool {
    let settings = settings::get();
    if kind == "dream" {
        settings.dream.enabled
    } else {
        settings.reflection.enabled && settings.reflection.self_memory
    }
}

/// The run of the latest reached slot: the one under way, or a new one. A slot is run once, so a night missed while
/// the Host was down is made up for once, and one missed while the switch was off is not.
pub(crate) async fn open(db: &mut SqliteConnection, plugin: &str, kind: &str) -> Result<Value> {
    let none = |reason: &str| Ok(json!({"run":null,"phase":null,"reason":reason}));
    let settings = settings::get();
    let now = DateTime::<Utc>::from(std::time::SystemTime::now());
    let slot = if kind == "dream" {
        slot(now, &settings.dream.zone, &[settings.dream.hour])?
    } else {
        slot(now, settings.reflection.zone(), &settings.reflection.hours)?
    };
    let running: Option<(String, String, String)> = sqlx::query_as(
        "SELECT id,plugin,phase FROM memory_upkeep_runs WHERE kind=? AND state='running'",
    )
    .bind(kind)
    .fetch_optional(&mut *db)
    .await?;
    if !enabled(kind) {
        if let Some((run, _, _)) = running {
            close(db, &run, "failed").await?;
        }
        // The slots of a time when it was off are not caught up on.
        sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,state,phase,completed_at) VALUES(?,?,?,?,'failed','finish',CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING")
            .bind(new_id(db).await?).bind(plugin).bind(kind).bind(slot).execute(db).await?;
        return none("disabled");
    }
    if let Some((run, owner, phase)) = running {
        if owner == plugin {
            return Ok(json!({"run":run,"phase":phase,"reason":null}));
        }
        close(db, &run, "failed").await?;
    }
    let run = new_id(db).await?;
    let phase = if kind == "dream" {
        "episodes"
    } else {
        "batches"
    };
    let new = sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,state,phase) VALUES(?,?,?,?,'running',?) ON CONFLICT(kind,slot) DO NOTHING")
        .bind(&run).bind(plugin).bind(kind).bind(slot).bind(phase).execute(&mut *db).await?;
    if new.rows_affected() == 0 {
        return none("done");
    }
    Ok(json!({"run":run,"phase":phase,"reason":null}))
}

struct Run {
    id: String,
    phase: String,
    calls: i64,
    selections: i64,
    dream: Option<String>,
}
async fn running(db: &mut SqliteConnection, plugin: &str, run: &str) -> Result<Run> {
    let (phase, calls, selections, dream): (String, i64, i64, Option<String>) = sqlx::query_as(
        "SELECT phase,calls,selections,dream FROM memory_upkeep_runs WHERE id=? AND plugin=? AND state='running'",
    )
    .bind(run)
    .bind(plugin)
    .fetch_optional(db)
    .await?
    .ok_or("no such upkeep run")?;
    Ok(Run {
        id: run.into(),
        phase,
        calls,
        selections,
        dream,
    })
}
async fn phase(db: &mut SqliteConnection, run: &mut Run, next: &str) -> Result<()> {
    sqlx::query("UPDATE memory_upkeep_runs SET phase=? WHERE id=?")
        .bind(next)
        .bind(&run.id)
        .execute(db)
        .await?;
    run.phase = next.into();
    Ok(())
}
/// Queue one item. The same work is asked about once in a run.
async fn enqueue(
    db: &mut SqliteConnection,
    run: &str,
    kind: &str,
    work: &str,
    subject: &Value,
) -> Result<bool> {
    let id = new_id(db).await?;
    let done = sqlx::query("INSERT INTO memory_upkeep_items(id,run,ordinal,kind,subject,work)
        SELECT ?1,?2,(SELECT coalesce(max(ordinal),0)+1 FROM memory_upkeep_items WHERE run=?2),?3,?4,?5 WHERE true ON CONFLICT(run,kind,work) DO NOTHING")
        .bind(id).bind(run).bind(kind).bind(subject.to_string()).bind(work).execute(db).await?;
    Ok(done.rows_affected() == 1)
}
async fn count(db: &mut SqliteConnection, run: &str, kind: &str) -> Result<usize> {
    let found: i64 =
        sqlx::query_scalar("SELECT count(*) FROM memory_upkeep_items WHERE run=? AND kind=?")
            .bind(run)
            .bind(kind)
            .fetch_one(db)
            .await?;
    Ok(usize::try_from(found)?)
}

// ------------------------------------------------------------------ what is due

/// Conversations with enough unread messages, or old enough ones, the longest waiting first.
async fn plan_batches(db: &mut SqliteConnection, run: &str) -> Result<usize> {
    let settings = &settings::get().reflection;
    let room = settings
        .batches
        .saturating_sub(count(db, run, "reflect").await?);
    let rows: Vec<(String, i64)> = sqlx::query_as(
        "SELECT e.entry_id,max(coalesce(c.through,0),f.event) AS after FROM memory_upkeep_floor f JOIN events e ON e.id>f.event
         JOIN entries n ON n.id=e.entry_id AND n.closed_at IS NULL
         JOIN persons p ON p.id=e.raw_actor AND p.enabled JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         LEFT JOIN memory_upkeep_cursors c ON c.entry=e.entry_id
         WHERE e.id>coalesce(c.through,0) AND json_extract(e.envelope,'$.kind')='message'
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
          AND NOT EXISTS(SELECT 1 FROM memory_upkeep_items i WHERE i.run=?5 AND i.kind='reflect' AND i.work=e.entry_id||':'||max(coalesce(c.through,0),f.event))
         GROUP BY e.entry_id HAVING count(*)>=?1 OR min(e.observed_at)<=unixepoch('subsec')*1000-?3
          OR sum((SELECT coalesce(sum(length(json_extract(j.value,'$.text'))),0) FROM json_each(e.envelope,'$.segments') j WHERE json_extract(j.value,'$.type')='text'))>=?2
         ORDER BY min(e.observed_at),e.entry_id LIMIT ?4",
    )
    .bind(settings.event_threshold)
    .bind(settings.character_threshold)
    .bind(settings.max_wait * 1000.0)
    .bind(i64::try_from(room)?)
    .bind(run)
    .fetch_all(&mut *db)
    .await?;
    let mut queued = 0;
    for (entry, after) in rows {
        let work = format!("{entry}:{after}");
        let subject = json!({"entry":entry,"after":after});
        queued += usize::from(enqueue(db, run, "reflect", &work, &subject).await?);
    }
    Ok(queued)
}
/// What reflection has read of a conversation.
async fn advance(db: &mut SqliteConnection, entry: &str, through: i64) -> Result<()> {
    sqlx::query("INSERT INTO memory_upkeep_cursors(entry,through) VALUES(?,?) ON CONFLICT(entry) DO UPDATE SET through=max(through,excluded.through),failures=0")
        .bind(entry).bind(through).execute(db).await?;
    Ok(())
}

/// One request for each conversation with unread episodes. One that failed this night waits for the next.
async fn plan_episodes(db: &mut SqliteConnection, run: &str) -> Result<usize> {
    if !settings::get().reflection.self_memory {
        return Ok(0);
    }
    let rows: Vec<(i64, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT u.number,n.space,CASE WHEN n.scope='private' THEN r.id END FROM memory_distill_pending u JOIN memory_facts f ON f.id=u.id
         JOIN entries n ON n.id=f.visibility_entry LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person
         LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE n.scope='group' OR (p.enabled AND r.enabled) ORDER BY u.number",
    )
    .fetch_all(&mut *db)
    .await?;
    let mut rooms: Vec<(Option<String>, Option<String>, Vec<i64>)> = vec![];
    for (number, space, root) in rows {
        match rooms.iter_mut().find(|r| r.0 == space && r.1 == root) {
            Some(room) => room.2.push(number),
            None => rooms.push((space, root, vec![number])),
        }
    }
    let mut left = settings::get()
        .dream
        .clusters
        .saturating_sub(count(db, run, "distill").await?);
    let mut queued = 0;
    for (space, root, facts) in rooms {
        if left == 0 {
            break;
        }
        let work = scope::hash(&json!(facts));
        let subject = json!({"space":space,"root":root,"facts":facts});
        if enqueue(db, run, "distill", &work, &subject).await? {
            left -= 1;
            queued += 1;
        }
    }
    Ok(queued)
}

/// Start the layers' run and queue its comparisons: group core sets, episode indexes, then profiles.
async fn plan_selections(db: &mut SqliteConnection, run: &mut Run, zone: &str) -> Result<()> {
    let busy: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM memory_dream_runs WHERE status='running')")
            .fetch_one(&mut *db)
            .await?;
    if busy {
        // An operator's own run publishes the night's changes.
        return phase(db, run, "finish").await;
    }
    let begun = layers::apply(db, &layers::Change::DreamBegin { zone: zone.into() }).await?;
    let dream = begun["run"].as_str().ok_or("Dream run required")?;
    sqlx::query("UPDATE memory_upkeep_runs SET dream=? WHERE id=?")
        .bind(dream)
        .bind(&run.id)
        .execute(&mut *db)
        .await?;
    run.dream = Some(dream.into());
    let list = |value: &Value| value.as_array().cloned().unwrap_or_default();
    for due in list(&begun["resident"]["pending"]) {
        let owner = due["owner"].as_str().unwrap_or_default();
        let Some(space) = owner.strip_prefix("space:") else {
            continue;
        };
        if list(&due["unseen"]).is_empty() {
            let kept = json!({"resident":{space:{"offered":[],"selected":due["kept"]}}});
            apply::stage(db, dream, kept).await?;
            continue;
        }
        let subject = json!({"space":space,"kept":due["kept"],"unseen":due["unseen"]});
        enqueue(db, &run.id, "resident", space, &subject).await?;
    }
    for due in list(&begun["episodes"]) {
        if due["needs_selection"] == true {
            let owner = due["owner"].as_str().ok_or("audience required")?;
            enqueue(db, &run.id, "episodes", owner, &due).await?;
        }
    }
    for due in list(&begun["profiles"]["due"]) {
        let work = format!("{}:{}", due["person_id"], due["audience"]);
        enqueue(db, &run.id, "profile", &work, &due).await?;
    }
    phase(db, run, "select").await
}

// ------------------------------------------------------------------ similar facts

pub(crate) struct Partition {
    key: String,
    rows: Vec<Compared>,
}
struct Compared {
    number: i64,
    changed: bool,
    tried: Option<String>,
    text: String,
    vector: Option<Vec<f32>>,
}
fn normalized(bytes: &[u8]) -> Option<Vec<f32>> {
    let mut values: Vec<f32> = bytes
        .chunks_exact(4)
        .map(|word| f32::from_le_bytes([word[0], word[1], word[2], word[3]]))
        .collect();
    let norm = values.iter().map(|v| v * v).sum::<f32>().sqrt();
    if values.is_empty() || !norm.is_finite() || norm == 0.0 {
        return None;
    }
    values.iter_mut().for_each(|v| *v /= norm);
    Some(values)
}
fn dot(left: &[f32], right: &[f32]) -> f64 {
    if left.len() != right.len() {
        return -1.0;
    }
    f64::from(left.iter().zip(right).map(|(a, b)| a * b).sum::<f32>())
}

/// The facts a Dream compares after partition `after`, in partition order. With a vector profile a fact waits for its
/// vector; without one the words decide.
pub(crate) async fn partitions(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
    after: &str,
    profile: Option<&str>,
) -> Result<Vec<Partition>> {
    if running(db, plugin, run).await?.phase != "organize" {
        return Err("run is not being organized".into());
    }
    let facts = facts::load(db, None).await?;
    let mut vectors = material::vectors(db, profile, None).await?;
    let seen: HashMap<String, (String, Option<String>)> =
        sqlx::query_as::<_, (String, String, Option<String>)>(
            "SELECT fact,signature,tried_at FROM memory_upkeep_checkpoints",
        )
        .fetch_all(db)
        .await?
        .into_iter()
        .map(|(fact, signature, tried)| (fact, (signature, tried)))
        .collect();
    let mut groups: BTreeMap<String, Vec<Compared>> = BTreeMap::new();
    for fact in facts.into_values() {
        if fact.partition.as_str() <= after {
            continue;
        }
        let vector = vectors.remove(&fact.number);
        if profile.is_some() && vector.is_none() {
            continue;
        }
        let mark = seen.get(&fact.id);
        groups.entry(fact.partition).or_default().push(Compared {
            number: fact.number,
            changed: mark.is_none_or(|(signature, _)| *signature != fact.signature),
            tried: mark.and_then(|(_, tried)| tried.clone()),
            text: format!("{} {}", fact.key, fact.body),
            vector,
        });
    }
    Ok(groups
        .into_iter()
        .filter(|(_, rows)| rows.iter().any(|row| row.changed))
        .map(|(key, mut rows)| {
            rows.sort_by_key(|row| (!row.changed, std::cmp::Reverse(row.number)));
            rows.truncate(PARTITION);
            rows.sort_by_key(|row| row.number);
            Partition { key, rows }
        })
        .collect())
}

fn neighbors(rows: &[Compared], threshold: f64) -> Vec<(i64, i64, f64)> {
    let mut pairs = vec![];
    if rows.iter().all(|row| row.vector.is_none()) {
        let texts: BTreeMap<i64, String> = rows
            .iter()
            .map(|row| (row.number, row.text.clone()))
            .collect();
        for (left, near) in rank::lexical::neighbors(&texts) {
            pairs.extend(
                near.into_iter()
                    .filter(|(right, _)| left < *right)
                    .map(|(right, score)| (left, right, score)),
            );
        }
        return pairs;
    }
    for (index, left) in rows.iter().enumerate() {
        for right in &rows[index + 1..] {
            if let (Some(a), Some(b)) = (&left.vector, &right.vector) {
                let score = dot(a, b);
                if score >= threshold {
                    pairs.push((left.number, right.number, score));
                }
            }
        }
    }
    pairs
}

/// One page for the planner: numbers, whether each fact is new to it, when it was last asked about, and how close
/// each pair is. No text, name or place leaves the Host.
pub(crate) fn page(partitions: &[Partition]) -> Value {
    let threshold = settings::get().dream.threshold;
    let (mut shown, mut facts, mut pairs) = (vec![], 0, 0);
    let mut next = None;
    for partition in partitions {
        if facts > PAGE_FACTS || pairs > PAGE_PAIRS {
            next = shown.last().map(|p: &Value| p["key"].clone());
            break;
        }
        let mut near = neighbors(&partition.rows, threshold);
        near.sort_by(|a, b| b.2.total_cmp(&a.2).then((a.0, a.1).cmp(&(b.0, b.1))));
        near.truncate(PAGE_PAIRS);
        facts += partition.rows.len();
        pairs += near.len();
        shown.push(json!({"key":partition.key,
            "facts":partition.rows.iter().map(|r| json!([r.number,r.changed,r.tried])).collect::<Vec<_>>(),
            "pairs":near.iter().map(|(a, b, score)| json!([a,b,(score * 1e6).round() / 1e6])).collect::<Vec<_>>()}));
    }
    json!({"partitions":shown,"next":next,"cluster":settings::get().dream.cluster})
}

/// Take the plan: groups of similar facts in the order they are asked about, and the new facts nothing resembles.
pub(crate) async fn queue(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
    clusters: &[Vec<i64>],
    reviewed: &[i64],
) -> Result<Value> {
    let mut run = running(db, plugin, run).await?;
    if run.phase == "clusters" {
        return Ok(json!({"queued":count(db, &run.id, "cluster").await?}));
    }
    if run.phase != "organize" {
        return Err("run is not being organized".into());
    }
    let dream = &settings::get().dream;
    let room = dream
        .clusters
        .saturating_sub(count(db, &run.id, "distill").await?);
    let named: Vec<i64> = clusters.iter().flatten().chain(reviewed).copied().collect();
    let mut found = facts::load(db, Some(&named)).await?;
    if found.len() != named.len() {
        let distinct: BTreeSet<&i64> = named.iter().collect();
        if distinct.len() != named.len() {
            return Err("a fact is planned twice".into());
        }
    }
    let mut queued = 0;
    for cluster in clusters {
        if cluster.len() < 2 || cluster.len() > dream.cluster {
            return Err("cluster outside its size".into());
        }
        // One that went since the page was read takes its cluster along.
        let members: Vec<Fact> = cluster.iter().filter_map(|n| found.remove(n)).collect();
        if members.len() != cluster.len() || queued >= room {
            continue;
        }
        if members.iter().any(|f| f.partition != members[0].partition) {
            return Err("cluster crosses memory partitions".into());
        }
        let fingerprint = facts::fingerprint(&members);
        let subject = json!({"facts":cluster,"fingerprint":fingerprint});
        enqueue(db, &run.id, "cluster", &fingerprint, &subject).await?;
        queued += 1;
    }
    let isolated: Vec<Fact> = reviewed.iter().filter_map(|n| found.remove(n)).collect();
    facts::checkpoint(db, &isolated).await?;
    phase(db, &mut run, "clusters").await?;
    Ok(json!({"queued":queued}))
}

// ------------------------------------------------------------------ items

pub(crate) async fn item(db: &mut SqliteConnection, plugin: &str, id: &str) -> Result<Item> {
    let row = sqlx::query(
        "SELECT i.*,r.dream FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run WHERE i.id=? AND r.plugin=?",
    )
    .bind(id)
    .bind(plugin)
    .fetch_optional(db)
    .await?
    .ok_or("no such upkeep item")?;
    Ok(Item {
        id: id.into(),
        kind: row.try_get("kind")?,
        run: row.try_get("run")?,
        state: row.try_get("state")?,
        reason: row.try_get("reason")?,
        attempt: row.try_get("attempt")?,
        execution: row
            .try_get::<Option<String>, _>("execution")?
            .unwrap_or_default(),
        aliases: row
            .try_get::<Option<&str>, _>("aliases")?
            .map(serde_json::from_str)
            .transpose()?
            .unwrap_or_default(),
        dream: row.try_get("dream")?,
    })
}
async fn end(
    db: &mut SqliteConnection,
    item: &str,
    state: &str,
    reason: Option<&str>,
) -> Result<()> {
    sqlx::query(
        "UPDATE memory_upkeep_items SET state=?,reason=?,input=NULL,aliases=NULL WHERE id=? AND state IN('queued','open')",
    )
    .bind(state)
    .bind(reason)
    .bind(item)
    .execute(&mut *db)
    .await?;
    if state == "failed" && reason.is_some_and(|reason| reason.starts_with("invalid_output")) {
        // A batch whose reply is never usable is read past in the end. An outage never skips one.
        let batch: Option<String> = sqlx::query_scalar(
            "SELECT subject FROM memory_upkeep_items WHERE id=? AND kind='reflect'",
        )
        .bind(item)
        .fetch_optional(&mut *db)
        .await?;
        if let Some(batch) = batch {
            let batch: Value = serde_json::from_str(&batch)?;
            sqlx::query("INSERT INTO memory_upkeep_cursors(entry,through,failures) VALUES(?1,?2,1) ON CONFLICT(entry) DO UPDATE SET failures=failures+1")
                .bind(batch["entry"].as_str()).bind(batch["after"].as_i64()).execute(&mut *db).await?;
            sqlx::query("UPDATE memory_upkeep_cursors SET failures=0,through=coalesce((SELECT max(id) FROM (SELECT id FROM events WHERE entry_id=?1 AND id>?2 ORDER BY id LIMIT ?4)),through)
                WHERE entry=?1 AND failures>=?3")
                .bind(batch["entry"].as_str()).bind(batch["after"].as_i64()).bind(FAILURES)
                .bind(i64::try_from(settings::get().reflection.max_events)?).execute(db).await?;
        }
    }
    Ok(())
}
fn selection(kind: &str) -> bool {
    matches!(kind, "resident" | "episodes" | "profile")
}
/// Count one model call against the run before it is made. False when the run may make no more.
async fn reserve(db: &mut SqliteConnection, run: &Run, kind: &str) -> Result<bool> {
    let (column, used, most) = if selection(kind) {
        (
            "selections",
            run.selections,
            settings::get().retrieval.selections,
        )
    } else if kind == "reflect" {
        // The daily limit counts reflection's calls when they are sent.
        return Ok(true);
    } else {
        ("calls", run.calls, settings::get().dream.calls)
    };
    if used >= most {
        return Ok(false);
    }
    sqlx::query(&format!(
        "UPDATE memory_upkeep_runs SET {column}={column}+1 WHERE id=?"
    ))
    .bind(&run.id)
    .execute(db)
    .await?;
    Ok(true)
}

/// The next model call of a run: the open item again after a crash, else the next queued one with its input written.
pub(crate) async fn claim(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
    name: &str,
    zone: &str,
    vectors: Option<&str>,
) -> Result<Claim> {
    let mut run = running(db, plugin, run).await?;
    loop {
        let row: Option<(String, String, String, String)> = sqlx::query_as(
            "SELECT id,kind,subject,state FROM memory_upkeep_items WHERE run=? AND state IN('open','queued') ORDER BY state='queued',ordinal LIMIT 1",
        )
        .bind(&run.id)
        .fetch_optional(&mut *db)
        .await?;
        let Some((id, kind, subject, state)) = row else {
            match run.phase.clone().as_str() {
                "batches" => {
                    if plan_batches(db, &run.id).await? == 0 {
                        phase(db, &mut run, "finish").await?;
                    }
                }
                "episodes" => {
                    if plan_episodes(db, &run.id).await? == 0 {
                        phase(db, &mut run, "organize").await?;
                    }
                }
                "clusters" => plan_selections(db, &mut run, zone).await?,
                "select" => phase(db, &mut run, "finish").await?,
                waiting => return Ok(Claim::Idle(waiting.into())),
            }
            continue;
        };
        if state == "open" {
            return Ok(Claim::Open(item(db, plugin, &id).await?));
        }
        let subject: Value = serde_json::from_str(&subject)?;
        if kind == "cluster" {
            // Asked about, whatever comes of it: the next night asks about others first.
            sqlx::query("INSERT INTO memory_upkeep_checkpoints(fact,signature,tried_at) SELECT id,'',strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM memory_facts
                WHERE number IN(SELECT value FROM json_each(?)) ON CONFLICT(fact) DO UPDATE SET tried_at=excluded.tried_at")
                .bind(subject["facts"].to_string()).execute(&mut *db).await?;
        }
        match material::prepare(db, &kind, &subject, name, vectors).await? {
            material::Outcome::Skip(reason) => end(db, &id, "skipped", Some(reason)).await?,
            material::Outcome::Ready(prepared) => {
                if !reserve(db, &run, &kind).await? {
                    end(db, &id, "skipped", Some("budget")).await?;
                    continue;
                }
                return Ok(Claim::New(id, prepared));
            }
        }
    }
}
/// Bind a new item to the execution its call runs under, with everything it was made from as that call's sources.
pub(crate) async fn opened(
    db: &mut SqliteConnection,
    plugin: &str,
    id: &str,
    execution: &str,
    prepared: &Prepared,
) -> Result<Item> {
    let numbers = json!(prepared.facts);
    let fingerprint = material::state(db, &numbers).await?;
    let mut aliases = prepared.aliases.clone();
    aliases["used"] = numbers;
    sqlx::query("UPDATE memory_upkeep_items SET state='open',execution=?,input=?,aliases=?,fingerprint=? WHERE id=? AND state='queued'")
        .bind(execution).bind(prepared.input.to_string()).bind(aliases.to_string()).bind(fingerprint).bind(id).execute(&mut *db).await?;
    item(db, plugin, id).await
}
/// Everything a call reads becomes its source: forgetting any of it takes the input, the reply and the result.
pub(crate) async fn bind(
    db: &mut SqliteConnection,
    execution: &str,
    prepared: &Prepared,
) -> Result<()> {
    let facts: Vec<String> = sqlx::query_scalar(
        "SELECT id FROM memory_facts WHERE number IN(SELECT value FROM json_each(?))",
    )
    .bind(serde_json::to_string(&prepared.facts)?)
    .fetch_all(&mut *db)
    .await?;
    for fact in facts {
        super::tools::bind_sources(db, execution, &fact).await?;
    }
    for event in &prepared.events {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(execution)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}
/// An item no call can be made for in this install now.
pub(crate) async fn unavailable(db: &mut SqliteConnection, id: &str) -> Result<()> {
    end(db, id, "failed", Some("unavailable")).await
}

/// Whether the item behind an execution may still be asked about: open, unchanged, and its kind switched on.
pub(crate) async fn current(db: &mut SqliteConnection, execution: &str) -> Result<()> {
    let row: Option<(String, String, String)> = sqlx::query_as(
        "SELECT i.aliases,i.fingerprint,r.kind FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run
         WHERE i.execution=? AND i.state='open' AND r.state='running'",
    )
    .bind(execution)
    .fetch_optional(&mut *db)
    .await?;
    let Some((aliases, fingerprint, kind)) = row else {
        return Err("upkeep item is settled".into());
    };
    let aliases: Value = serde_json::from_str(&aliases)?;
    if !enabled(&kind) || material::state(db, &aliases["used"]).await? != fingerprint {
        return Err("upkeep item changed".into());
    }
    Ok(())
}
/// What the one call of an open item reads.
pub(crate) async fn input(db: &mut SqliteConnection, execution: &str) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT input FROM memory_upkeep_items WHERE execution=? AND state='open'",
    )
    .bind(execution)
    .fetch_optional(db)
    .await?)
}

/// What a prompt says of an item: whether it is about Yuki's own memory, and a profile's audience.
pub(crate) fn audience(item: &Item) -> (bool, Option<&str>) {
    (
        item.aliases["own"] == true,
        item.aliases["audience"].as_str(),
    )
}

/// Settle an open item with its paid reply. Applied whole or not at all, and once: a second call answers what became
/// of it.
pub(crate) async fn settle(
    db: &mut SqliteConnection,
    plugin: &str,
    id: &str,
    reply: Reply,
) -> Result<(Item, bool)> {
    let open = item(db, plugin, id).await?;
    if open.state != "open" {
        return Ok((open, false));
    }
    let outcome: Result<apply::Done> = match reply {
        Reply::Failed(reason) => Ok(("failed", Some(reason.to_owned()))),
        Reply::Invalid(reason) => Err(Invalid(reason).into()),
        Reply::Value(value) => {
            sqlx::query("SAVEPOINT upkeep_item")
                .execute(&mut *db)
                .await?;
            let done = apply::settle(db, &open, &value).await;
            if done.is_err() {
                sqlx::query("ROLLBACK TO upkeep_item")
                    .execute(&mut *db)
                    .await?;
            }
            sqlx::query("RELEASE upkeep_item").execute(&mut *db).await?;
            if done
                .as_ref()
                .is_err_and(|e| e.downcast_ref::<Invalid>().is_some())
                && open.kind == "profile"
            {
                // The core reads the broken reply again beside its repair.
                sqlx::query("UPDATE memory_upkeep_items SET aliases=json_set(aliases,'$.first',json(?)) WHERE id=?")
                    .bind(value.to_string()).bind(id).execute(&mut *db).await?;
            }
            done
        }
    };
    let (state, reason) = match outcome {
        Ok(done) => done,
        Err(error) => match error.downcast_ref::<Invalid>() {
            Some(invalid) => {
                let run = running(db, plugin, &open.run).await?;
                if open.attempt == 1 && reserve(db, &run, &open.kind).await? {
                    sqlx::query("UPDATE memory_upkeep_items SET attempt=2 WHERE id=?")
                        .bind(id)
                        .execute(&mut *db)
                        .await?;
                    return Ok((item(db, plugin, id).await?, true));
                }
                ("failed", Some(format!("invalid_output:{invalid}")))
            }
            // The reasons are this module's own words; a database error names no text of a memory.
            None if error.is::<sqlx::Error>() => ("failed", Some("not_written".into())),
            None => ("failed", Some(error.to_string())),
        },
    };
    end(db, id, state, reason.as_deref()).await?;
    Ok((item(db, plugin, id).await?, false))
}

// ------------------------------------------------------------------ end and undo

async fn close(db: &mut SqliteConnection, run: &str, state: &str) -> Result<()> {
    sqlx::query("UPDATE memory_upkeep_items SET state='skipped',reason='run_closed',input=NULL,aliases=NULL WHERE run=? AND state IN('queued','open')")
        .bind(run).execute(&mut *db).await?;
    let dream: Option<String> = sqlx::query_scalar(
        "SELECT d.id FROM memory_upkeep_runs r JOIN memory_dream_runs d ON d.id=r.dream AND d.status='running' WHERE r.id=?",
    )
    .bind(run)
    .fetch_optional(&mut *db)
    .await?;
    if let Some(dream) = dream {
        let change = layers::Change::DreamFinish {
            run: dream,
            outcome: Box::new(serde_json::from_value(json!({"status":state}))?),
            zone: settings::get().dream.zone.clone(),
        };
        layers::apply(db, &change).await?;
    }
    sqlx::query("UPDATE memory_upkeep_runs SET state=?,phase='finish',completed_at=CURRENT_TIMESTAMP WHERE id=?")
        .bind(state).bind(run).execute(db).await?;
    Ok(())
}
/// End a run whose calls are settled: publish the resident set, the episode indexes and the profiles together.
pub(crate) async fn finish(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
) -> Result<(Value, bool)> {
    let read = "SELECT state,count(*) FROM memory_upkeep_items WHERE run=? GROUP BY state";
    let ended: Option<String> = sqlx::query_scalar(
        "SELECT state FROM memory_upkeep_runs WHERE id=? AND plugin=? AND state<>'running'",
    )
    .bind(run)
    .bind(plugin)
    .fetch_optional(&mut *db)
    .await?;
    let new = ended.is_none();
    if new {
        if running(db, plugin, run).await?.phase != "finish" {
            return Err("run is not done".into());
        }
        let failed: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM memory_upkeep_items WHERE run=? AND state='failed')",
        )
        .bind(run)
        .fetch_one(&mut *db)
        .await?;
        let state = if failed {
            "partial_failed"
        } else {
            "completed"
        };
        close(db, run, state).await?;
    }
    let state: String = sqlx::query_scalar("SELECT state FROM memory_upkeep_runs WHERE id=?")
        .bind(run)
        .fetch_one(&mut *db)
        .await?;
    let items: BTreeMap<String, i64> = sqlx::query_as::<_, (String, i64)>(read)
        .bind(run)
        .fetch_all(db)
        .await?
        .into_iter()
        .collect();
    Ok((json!({"run":run,"state":state,"items":items}), new))
}

/// Undo one operation, or a run's newest first. It stops at the first that a later change rests on.
pub(crate) async fn rollback(
    db: &mut SqliteConnection,
    run: Option<&str>,
    operation: Option<i64>,
) -> Result<Value> {
    let operations: Vec<i64> = match (run, operation) {
        (None, Some(operation)) => vec![operation],
        (Some(run), None) => sqlx::query_scalar(
            "SELECT o.id FROM memory_upkeep_operations o JOIN memory_upkeep_items i ON i.id=o.item WHERE i.run=? AND o.rolled_back_at IS NULL ORDER BY o.id DESC",
        )
        .bind(run)
        .fetch_all(&mut *db)
        .await?,
        _ => return Err("name one run or one operation".into()),
    };
    let mut done = vec![];
    for operation in operations {
        let result = apply::rollback(db, operation).await?;
        let stop = result["rolled_back"] != true;
        done.push(result);
        if stop {
            break;
        }
    }
    Ok(json!({"operations":done}))
}

#[cfg(test)]
mod tests;
